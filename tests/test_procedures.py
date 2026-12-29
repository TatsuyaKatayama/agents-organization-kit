import asyncio
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import yaml
from test_cli import OrganizationCase

from agokit.configuration import snapshot
from agokit.execution import ExecutionContext, OnHold
from agokit.ledger import connect
from agokit.operations import OperationService
from agokit.organization import Organization
from agokit.procedures import PUBLIC
from agokit.service_cli import service_tools
from agokit.service_queue import Queue
from agokit.service_runtime import execute, inventory
from agokit.workflows import Team


class ProcedureTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        self.run_cli("project", "create", "demo")
        self.run_cli("runtime", "add", "engine", "--command", "python")
        roles = ["caller", "host", "chair", "alpha", "beta", "recorder", "boss"]
        for name in roles:
            self.run_cli("agent", "add", name, "--instructions", "ok")
            self.run_cli("deployment", "add", name, "--agent", name, "--runtime", "engine")
        rules = {n: {"proposers": ["caller"]} for n in PUBLIC}
        rules["meeting"].update(
            approval_required=True,
            defaults={
                "chair": "chair",
                "members": ["alpha", "beta"],
                "organizer": "host",
                "recorder": "recorder",
            },
        )
        rules["user_workflow"]["workflows"] = ["sample"]
        rules["funded"]["operations"] = {
            "advice": {"name": "consult", "inputs": {"role": "alpha", "question": "help"}}
        }
        Path("teams/team.yaml").write_text(
            yaml.safe_dump(
                {
                    "members": {r: r for r in roles},
                    "approver": "boss",
                    "proposers": ["caller"],
                    "requests": rules,
                }
            )
        )
        Path("workflows/sample.py").write_text("async def run(ctx,task): return ctx.role")
        Path("workflows/service_bindings.py").write_text("""
def bindings(org, project):
    async def op(p,key):
        return {"target":"doc","sha256":"a"*64,"ref":"sample","actual":{},"source":"test","job":"42","status":"finished"}
    return {"operations":{k:op for k in "create forecast reserve usage settle actuals draft change measure submit status stop".split()}}
""")
        self.org = snapshot(Organization.load(self.root))[0]
        with connect(self.org) as db:
            op = OperationService(db)
            op.configure(self.org.root.name)
            op.start()
        self.team = Team.load(self.org, "team")
        self.tools = service_tools(self.org, self.org.root.name, lambda *_: True).tools
        self.ctx = self.context("caller")
        self.enterContext(patch("agokit.procedures.alive", return_value=True))
        self.enterContext(patch("agokit.procedures.status", return_value={"state": "ready"}))
        self.enterContext(patch("agokit.runtime.DeploymentManager.current", return_value=0))
        self.calls = []
        self.decision = "approve"
        self.lose = False

        async def ask(org, target, project, task, **kw):
            data = json.loads(task)
            stage = data["operation"]
            self.calls.append((target, stage, data["data"]))
            if self.lose:
                raise TimeoutError("response lost")
            text = {
                "chair_decision": '{"conclusion":"yes","reason":"adequate"}',
                "select": "report",
                "decision": '{"choice":"approve","reason":"ok"}',
                "review": '{"checks":{"ok":"pass"}}',
            }.get(stage, "answer " + target)
            if self._testMethodName == "test_minutes_outputs":
                self.assertEqual("資料.md" in data["response"], stage not in ("select", "decision"))
            if "提出:" in data["response"]:
                self.assertEqual(stage, "minutes")
                self.assertIn("会議録.md", data["response"])
                (org.workspace(project) / "会議録.md").write_text("minutes", encoding="utf8")
                text += "\n提出: 会議録.md"
            if stage == "decision":
                text = json.dumps({"choice": self.decision, "reason": "reason"})
            return {"state": "completed", "response": text, "job": len(self.calls)}

        self.enterContext(patch("agokit.dispatch.ask", side_effect=ask))

    def context(self, role):
        from agokit.deployment import Deployment
        from agokit.execution import VersionRef

        return ExecutionContext(
            organization_id=self.org.name,
            config_version=self.org.root.name,
            executor_id=role,
            requester_id=role,
            project_id="demo",
            role_id=role,
            deployment_ref=VersionRef(
                "deployment", role, Deployment.load(self.org, role).summary()["revision"]
            ),
            deadline=datetime.now(UTC) + timedelta(hours=1),
            call_path=("tool",),
        )

    def submit(self, name, inputs, key="one"):
        response = asyncio.run(
            self.tools["request_procedure"].binding.function(
                self.ctx,
                json.dumps({"id": key, "team": "team", "procedure": name, "inputs": inputs}),
            )
        )
        if "id" not in response:
            raise ValueError(response)
        return response["id"]

    def execute(self, key):
        with connect(self.org) as db:
            row = dict(Queue(db).get(key))
        return asyncio.run(execute(self.org, row))

    def test_minutes_outputs(self):
        key = self.submit(
            "meeting", {"topic": "test", "inputs": ["資料.md"], "outputs": ["会議録.md"]}
        )
        result = self.execute(key)
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(result["minutes"]["outputs"], ["会議録.md"])
        self.assertEqual(result["minutes"]["unreported_outputs"], [])

    def test_meeting(self):
        key = self.submit("meeting", {"topic": "test"})
        result = self.execute(key)
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(result["branch"], "approve")
        self.assertEqual(self.execute(key), result)
        history = self.run_cli("session", "history", "--project", "demo")
        self.assertEqual(history[-1]["branch"], "approve")
        self.assertEqual(
            [e["workflow"] for e in history if e["kind"] == "start"], ["meeting", "approval"]
        )
        self.assertEqual(
            [v[1] for v in self.calls],
            [
                "opinions",
                "opinions",
                "proposals",
                "proposals",
                "chair_decision",
                "minutes",
                "select",
                "decision",
            ],
        )
        for _, _, params in self.calls[2:4]:
            self.assertEqual(set(params["opinions"]), {"alpha", "beta"})
        self.assertEqual(self.calls[0][2], {"topic": "test"})
        self.assertEqual(set(self.calls[4][2]), {"topic", "opinions", "proposals"})
        self.assertEqual(set(self.calls[4][2]["proposals"]), {"alpha", "beta"})
        self.assertIn("judgment", self.calls[5][2])
        self.assertEqual(set(self.calls[6][2]), {"topic", "options", "minutes"})
        self.assertEqual(self.calls[-1][0], "boss")
        with connect(self.org) as db:
            self.assertEqual(db.db.execute("SELECT count(*) FROM approvals").fetchone()[0], 1)

    def test_meeting_policy(self):
        from agokit.procedures import resolve, routes

        rule = self.team.requests["meeting"]
        rule["approval_required"] = False
        data = resolve(self.org, self.team, "meeting", "caller", {"topic": "test"})
        self.assertNotIn("decision", routes("meeting", data))
        explicit = resolve(
            self.org, self.team, "meeting", "caller", {"topic": "test", "decision_maker": "boss"}
        )
        self.assertEqual(routes("meeting", explicit)["decision"], ["boss"])
        rule["approval_required"] = "false"
        with self.assertRaisesRegex(OnHold, "invalid_approval_policy"):
            resolve(self.org, self.team, "meeting", "caller", {"topic": "test"})

    def test_access(self):
        key = self.submit("consult", {"role": "alpha", "question": "why"})
        self.assertEqual(self.submit("consult", {"role": "alpha", "question": "why"}), key)
        for name, data in [
            ("consult", {"role": "beta", "question": "why"}),
            ("consult", {"actor": "secretary"}),
            ("meeting", {"topic": "test", "decision_maker": "host"}),
            ("deploy", {}),
            ("sequence", {}),
            ("funded", {"work": {}}),
            ("user_workflow", {"name": "service_bindings", "task": "run"}),
        ]:
            with self.assertRaises(ValueError):
                self.submit(name, data)
        self.assertEqual(self.execute(key)["state"], "completed")
        with self.assertRaises(ValueError):
            asyncio.run(self.tools["request_result"].binding.function(self.context("beta"), key))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(
            Counter(
                r["category"]
                for r in inventory(self.org)["items"]
                if r["procedure"].startswith("standard/")
            ),
            {"entry": 14, "internal": 7, "management": 4, "organization_review": 1},
        )

    def test_all_entries(self):
        artifact = {"target": "doc", "sha256": "a" * 64}
        retro = {"period": "case", "meeting": {"topic": "retro"}}
        cases = {
            "consult": {"role": "alpha", "question": "why"},
            "meeting": {"topic": "test"},
            "approval": artifact,
            "acceptance": artifact,
            "instruction": {"recipient": "alpha", "instruction": "do"},
            "report": {"recipient": "beta", "instruction": "it", "result": "done"},
            "review": {
                "author": "alpha",
                "reviewer": "beta",
                "artifact": artifact,
                "conditions": ["ok"],
            },
            "quality": {
                "author": "alpha",
                "reviewer": "beta",
                "inspector": "boss",
                "task": "do",
                "conditions": ["ok"],
            },
            "budget": {"needs": {"credit": 1}},
            "funded": {"operation": "advice", "needs": {"credit": 1}},
            "external_job": {"job": "42", "task": "solve"},
            "retrospective": retro,
            "improve": {"retrospective": retro},
            "user_workflow": {"name": "sample", "task": "go"},
        }
        self.assertEqual(set(cases), PUBLIC)
        for name, inputs in cases.items():
            with self.subTest(name=name):
                r = self.execute(self.submit(name, inputs, key=name))
                if name == "user_workflow":
                    self.assertEqual(r["state"], "held", r)
                    with connect(self.org) as db:
                        self.assertEqual(db._job(r["job"])["state"], "approval")
                else:
                    self.assertEqual(r["state"], "completed", r)

    def test_bridge(self):
        import agokit.workflows
        from agokit.service_worker import iteration, work

        ask = agokit.workflows.ask
        from agokit.procedures import procedure_bridge

        bridge = procedure_bridge(self.org, "demo", "team", "caller")

        async def call(op, args):
            async def turn(client, dep, cwd, task):
                client.external_id = "session-" + str(client.session)
                with connect(self.org) as db:
                    db.bind_acp(client.session, client.external_id)
                client.chunks.append(
                    json.dumps(
                        {
                            "agokit_request": {
                                "request_id": client.request,
                                "operation": op,
                                "target": "team",
                                "args": args,
                            }
                        }
                    )
                )
                return "end_turn"

            with patch("agokit.dispatch.turn", turn):
                reply = await ask(self.org, "caller", "demo", "test", bridge=bridge)
            self.assertEqual(reply["management"].status, "success", reply)
            return reply["management"].value

        doc = json.dumps(
            {"id": "m", "team": "team", "procedure": "meeting", "inputs": {"topic": "test"}}
        )
        key = asyncio.run(call("request_procedure", {"document": doc}))["id"]
        self.assertEqual(iteration(self.org, 1, "test", True, 1), [key])
        work(self.org, 1, key)
        result = asyncio.run(call("request_result", {"run_id": key}))
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(result["result"]["branch"], "approve")

    def test_failures(self):
        key = self.submit("consult", {"role": "alpha", "question": "why"})
        with patch("agokit.procedure_operations.dispatch.ask", side_effect=TimeoutError) as lost:
            for _ in range(2):
                self.assertEqual(self.execute(key)["state"], "unknown")
            self.assertEqual(lost.await_count, 1)
        key = self.submit("meeting", {"topic": "test"}, "expired")
        with patch("agokit.workflow_gate.expired", side_effect=[False, True]):
            result = self.execute(key)
        self.assertEqual(result.get("reason"), "attendance_pending", result)
        self.assertFalse(self.calls)
        with (
            patch("agokit.runtime.DeploymentManager.current", side_effect=ValueError("revoked")),
            self.assertRaisesRegex(ValueError, "revoked"),
        ):
            self.execute(key)
        self.assertFalse(self.calls)
        denied = self.submit("consult", {"role": "alpha", "question": "why"}, "denied")
        with patch(
            "agokit.service_runtime.runpy.run_path",
            return_value={"bindings": lambda *_: {"authorize": lambda *_: False}},
        ):
            result = self.execute(denied)
        self.assertEqual(result["state"], "held")
        self.assertEqual(result["reason"], "revoked")
        self.assertFalse(self.calls)

    def test_no_change(self):
        from unittest.mock import AsyncMock

        for choice in ("reject", "revise"):
            self.decision = choice
            key = self.submit(
                "improve",
                {"retrospective": {"period": "case", "meeting": {"topic": "retro"}}},
                choice,
            )
            mutate = AsyncMock()
            with patch(
                "agokit.service_runtime.runpy.run_path",
                return_value={
                    "bindings": lambda *_, mutate=mutate: {
                        "operations": {
                            "change": mutate,
                            "draft": mutate,
                            "measure": mutate,
                            "actuals": AsyncMock(return_value={"ref": "daily"}),
                        }
                    }
                },
            ):
                result = self.execute(key)
            self.assertEqual(result["branch"], choice, result)
            mutate.assert_not_awaited()

    def test_real_dispatch_receipt(self):
        from agokit.workflows import ask

        async def turn(client, dep, cwd, task):
            client.external_id = "turn-" + str(client.job)
            with connect(self.org) as db:
                db.bind_acp(client.session, client.external_id)
            client.chunks.append("response")
            return "end_turn"

        key = self.submit("consult", {"role": "alpha", "question": "why"})
        with patch("agokit.dispatch.ask", ask), patch("agokit.dispatch.turn", turn):
            result = self.execute(key)
        self.assertEqual(result["state"], "completed", result)
        with connect(self.org) as db:
            self.assertEqual(db._job(result["answer"]["job"])["state"], "completed")
            self.assertEqual(db.db.execute("SELECT count(*) FROM approvals").fetchone()[0], 0)

        async def pending(*args, **kwargs):
            response = await ask(*args, **kwargs)
            with connect(self.org) as db:
                db.db.execute(
                    "INSERT INTO approvals(job,operation,target,state,requested_at,attempt) VALUES(?,'test','v1','pending','now',1)",
                    (response["job"],),
                )
            return response

        key = self.submit("consult", {"role": "beta", "question": "pending"}, "pending")
        with patch("agokit.dispatch.ask", pending), patch("agokit.dispatch.turn", turn):
            self.assertEqual(self.execute(key)["state"], "unknown")
        with connect(self.org) as db:
            job, state = db.db.execute("SELECT job,state FROM approvals").fetchone()
            self.assertEqual(state, "pending")
            self.assertEqual(db._job(job)["state"], "approval")

    def test_recipient_and_delegation(self):
        from dataclasses import replace

        from agokit.deployment import Deployment

        original = Deployment.summary
        key = self.submit("meeting", {"topic": "test"})

        def revision(dep):
            value = original(dep)
            if dep.name == "recorder":
                value["revision"] = "changed"
            return value

        with (
            patch.object(Deployment, "summary", revision),
            self.assertRaisesRegex(ValueError, "revoked"),
        ):
            self.execute(key)
        self.ctx = replace(self.ctx, delegation_refs=("approval-only",))
        with self.assertRaises(ValueError):
            self.submit("consult", {"role": "alpha", "question": "x"}, "other")
        self.assertFalse(self.calls)
