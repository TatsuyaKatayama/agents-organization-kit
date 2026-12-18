import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from test_cli import OrganizationCase

from agokit.checkpoints import control
from agokit.compiler import generate, publish
from agokit.organization import Organization
from agokit.workflow_gate import consensus, interact
from agokit.workflows import run_workflow

SOURCE = """name: verify
version: "1"
start: discuss
steps:
  discuss:
    role: alpha
    kind: meeting
    choices: {send: sign, escalate: sign}
    policy:
      members: [alpha, beta, gamma]
      initiator: beta
      chair: secretary
      topic: review
      materials: [public]
      seconds: 300
      mode: consensus
      approval_required: true
      allow_combined: true
      quorum: 2
      routes: {concluded: [send, escalate], failed: [escalate], expired: [escalate]}
  sign:
    role: secretary
    kind: approval
    policy: {owner_reserved: true, seconds: 300}
    choices: {approved: $end, rejected: $end, returned: $end, expired: $end}
"""


class GateTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        self.run_cli("project", "create", "test")
        self.run_cli("runtime", "add", "engine", "--command", "python")
        members = []
        self.roles = ["alpha", "beta", "gamma"]
        for name in self.roles:
            self.run_cli("agent", "add", name, "--instructions", "ok")
            self.run_cli("deployment", "add", name, "--agent", name, "--runtime", "engine")
            members.extend(["--member", name + "=" + name])
        self.run_cli("team", "add", "team", *members)
        self.org = Organization.load(self.root)

    def start_gate(self, source=SOURCE):
        path = Path("route.yaml")
        path.write_text(source, encoding="utf8")
        args = (self.org, "verify", path, "team")
        m = generate(*args)
        publish(*args, "secretary", m["candidate"], "approval", "tests")
        result = self.run_flow()
        self.job = result["job"]
        self.event = result["event"]

    def run_flow(self, task="test"):
        return asyncio.run(
            run_workflow(
                self.org, "verify", "test", "team", task, resume=getattr(self, "job", None)
            )
        )

    def act(self, role, action="actions", choice=""):
        return interact(self.org, self.job, role, action, self.event, role + " reason", choice)

    def test_rounds(self):
        self.start_gate()
        with self.assertRaises(ValueError):
            self.act("stranger")
        self.act("alpha", "open")

        def opinion(i):
            try:
                self.act("alpha", "opinions")
                return 1
            except ValueError:
                return 0

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(opinion, range(2))), 1)
        self.act("beta", "opinions")
        self.assertNotIn("opinions", self.act("gamma"))
        self.act("gamma", "opinions")
        for role in self.roles:
            self.assertEqual(len(self.act(role)["opinions"]), 3)
            self.act(role, "proposals", "send")
        with self.assertRaises(ValueError):
            self.act("secretary", "minutes", "escalate")
        self.act("secretary", "minutes", "send")
        self.act("alpha", "select", "send")
        with self.assertRaises(ValueError):
            self.run_flow("wrong")
        result = self.run_flow()
        self.assertEqual(result["response"], "approval")
        with self.assertRaises(ValueError):
            self.act("secretary", "request")
        self.event = result["event"]
        self.act("secretary", "request")
        with self.assertRaises(ValueError):
            self.act("beta", "approved")
        self.act("secretary", "approved")
        self.assertEqual(self.run_flow()["state"], "approval")
        with self.assertRaises(ValueError):
            self.run_flow()

    def test_cancel(self):
        self.start_gate()
        control(self.org, self.job, "secretary", "pause")
        with self.assertRaises(ValueError):
            self.act("alpha", "open")
        control(self.org, self.job, "secretary", "cancel")
        with self.assertRaises(ValueError):
            self.run_flow()

    def test_quorum(self):
        for q in range(1, 4):
            with self.assertRaises(ValueError):
                consensus(self.roles, {"alpha": "a", "beta": "a"}, q)
            self.assertIsNone(consensus(self.roles, {"alpha": "a", "beta": "a", "gamma": "b"}, q))

    def test_return_after_suspend(self):
        self.start_gate(
            SOURCE.split("start:")[0] + "start: sign\nsteps:\n  sign:" + SOURCE.split("  sign:")[1]
        )
        self.act("secretary", "request")
        self.act("secretary", "returned")
        control(self.org, self.job, "secretary", "pause")
        self.assertEqual(self.run_flow()["response"], "returned")
        from agokit.ledger import connect

        with connect(self.org) as db:
            row = db.db.execute(
                "SELECT a.state,d.kind FROM approvals a JOIN decisions d ON d.approval=a.id WHERE a.job=?",
                (self.job,),
            ).fetchone()
            self.assertEqual(tuple(row), ("rejected", "reject"))

    def test_direct_child(self):
        import yaml

        from agokit.ledger import connect

        contract = yaml.safe_load(SOURCE)["steps"]["sign"]
        Path("workflows/child.py").write_text(
            f'async def run(ctx, task):\n    ctx.gate(\'sign\',{contract!r},task)\n    return \'{{"choice":"done","value":"ok","reason":"child"}}\'',
            encoding="utf8",
        )
        self.start_gate(
            'name: verify\nversion: "1"\nstart: child\nsteps:\n  child: {role: alpha, kind: order, choices: {done: $end}}'
        )
        with connect(self.org) as db:
            child = db.rows("SELECT id FROM jobs WHERE parent=?", self.job)[0]["id"]
        control(self.org, self.job, "secretary", "pause")
        control(self.org, self.job, "secretary", "unpause")
        event = interact(self.org, child, "alpha")["event"]
        interact(self.org, child, "alpha", "request", event, "please")
        interact(self.org, child, "secretary", "approved", event, "agree")
        self.assertEqual(self.run_flow()["response"], "ok")
        with connect(self.org) as db:
            self.assertEqual(len(db.rows("SELECT id FROM jobs WHERE parent=?", self.job)), 1)

    def test_limit_and_lookup(self):
        from unittest.mock import patch

        from agokit.workflows import Context

        seen = []

        async def reply(ctx, role, task):
            view = interact(ctx.org, ctx.job, role)
            seen.append(view["step"])
            choice = "again" if len(seen) == 1 else "stop"
            return {
                "state": "approval",
                "response": '{"choice":"' + choice + '","reason":"ok","value":"v"}',
            }

        with patch.object(Context, "consult", reply):
            self.start_gate(
                'name: verify\nversion: "1"\nstart: x\nsteps:\n  x: {role: alpha, kind: work, limit: 1, choices: {again: x, stop: $end}}'
            )
            with self.assertRaises(ValueError):
                self.run_flow()
            result = asyncio.run(
                run_workflow(
                    self.org,
                    "verify",
                    "test",
                    "team",
                    "test",
                    resume=self.job,
                    release="one more review",
                )
            )
            self.assertEqual(result["response"], "v")
            self.assertEqual(seen, ["x", "x"])

    def test_bridge_grant(self):
        from types import SimpleNamespace

        from agokit.execution import VersionRef
        from agokit.gate_tools import registry

        self.start_gate()
        tools = registry(self.org).tools
        self.assertEqual(set(tools), {"route_actions", "meeting", "request_approval"})
        ctx = SimpleNamespace(
            executor_id="alpha",
            role_id="alpha",
            project_id="test",
            target_refs=(VersionRef("workflow_gate", str(self.job), self.event),),
        )
        lookup = tools["route_actions"].binding.function
        self.assertEqual(asyncio.run(lookup(ctx))["actions"], ["open"])
        ctx.executor_id = "beta"
        with self.assertRaises(ValueError):
            asyncio.run(lookup(ctx))

    def test_guidance_tracks_meeting(self):
        from datetime import UTC, datetime, timedelta
        from types import SimpleNamespace

        from agokit.bridge import GuidanceHold, RequestBridge
        from agokit.deployment import Deployment
        from agokit.discovery import DiscoveryService
        from agokit.execution import Access, VersionRef
        from agokit.gate_tools import registry

        self.start_gate()
        service = DiscoveryService(
            self.org, registry(self.org), lambda ctx, p: Access.ALLOW, "team"
        )
        ref = VersionRef("workflow_gate", str(self.job), self.event)
        grants = {"alpha": {"meeting": {"case": ref}, "request_approval": {"hidden": ref}}}
        bridge = RequestBridge(service.tools(), None, grants, service, (("meeting", "case"),))
        client = SimpleNamespace(
            org=self.org,
            job=self.job,
            session=1,
            request="r",
            route_role="alpha",
            route=None,
            deadline=datetime.now(UTC) + timedelta(minutes=1),
        )
        dep = Deployment.load(self.org, "alpha")
        hint = bridge.present(client, dep, "task")
        self.assertIn("open", hint)
        self.assertNotIn("hidden", hint)
        self.act("alpha", "open")
        self.assertIn("opinions", bridge.present(client, dep, "task"))
        self.act("alpha", "opinions")
        with self.assertRaises(GuidanceHold):
            bridge.present(client, dep, "task")

    def test_reserved_when_delegated(self):
        import yaml

        from agokit.coordination import delegate, revoke

        p = Path("teams/team.yaml")
        team = yaml.safe_load(p.read_text(encoding="utf8"))
        team["coordination"] = {"decision": {"delegates": ["beta"]}}
        p.write_text(yaml.safe_dump(team), encoding="utf8")
        self.start_gate(
            SOURCE.split("start:")[0] + "start: sign\nsteps:\n  sign:" + SOURCE.split("  sign:")[1]
        )
        self.act("secretary", "request")
        delegate(self.org, self.job, "secretary", "beta", "test")
        with self.assertRaises(ValueError):
            self.act("beta", "approved")
        revoke(self.org, self.job, "secretary", "return")
        self.act("secretary", "approved")
        self.assertEqual(self.run_flow()["response"], "test")

    def test_expired_meeting(self):
        from unittest.mock import patch

        self.start_gate()
        with patch("agokit.workflow_gate.expired", return_value=True):
            with self.assertRaises(ValueError):
                self.act("alpha", "open")
            self.assertEqual(self.act("alpha")["options"], ["escalate"])
            self.act("alpha", "select", "escalate")
        self.assertEqual(self.run_flow()["response"], "approval")

    def test_invalid_target_after_approval(self):
        from agokit.ledger import connect

        self.start_gate(
            SOURCE.split("start:")[0] + "start: sign\nsteps:\n  sign:" + SOURCE.split("  sign:")[1]
        )
        self.act("secretary", "request")
        self.act("secretary", "approved")
        with connect(self.org) as db:
            db.db.execute("UPDATE approvals SET target='other' WHERE job=?", (self.job,))
        with self.assertRaises(ValueError):
            self.run_flow()
        with connect(self.org) as db:
            self.assertEqual(db._job(self.job)["state"], "approval")
            self.assertEqual(db.rows("SELECT id FROM approval_uses"), [])
