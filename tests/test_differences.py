from datetime import UTC, datetime, timedelta

from test_cli import OrganizationCase

from agokit.deployment import Deployment
from agokit.execution import Access, OnHold, TaskRef, VersionRef
from agokit.goals import GoalManager
from agokit.jobs import JobManager
from agokit.ledger import connect
from agokit.mediation import Denied
from agokit.organization import Organization
from agokit.planning import OrganizationManager
from agokit.resources import ResourceManager
from agokit.runtime import RuntimeManager
from examples.add_echo import add_echo


def allow(*args):
    return Access.ALLOW


class DifferenceCase(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.org = Organization.load(self.root)
        self.ledger = self.enterContext(connect(self.org))
        self.db = self.ledger.db
        self.ledger.create_project("test")
        self.actor = self.org.secretary
        self.sid = self.ledger.open_session("test", "checker")["id"]
        self.task = TaskRef("analysis", "1", "C1")
        self.orgm = OrganizationManager(self.ledger, allow)
        self.orgm.analyze(self.task, "test", "basis", [])
        self.orgm.confirm(self.task, "user", "ok")
        self.job = self.ledger.create_job("work", self.sid, tasks=(self.task,))["id"]
        self.jobs = JobManager(self.ledger)
        self.now = datetime.now(UTC)

    def change(self, action, job=1, **kwargs):
        row = self.ledger._job(job)
        return self.jobs.transition(
            job,
            attempt=row["current_attempt"],
            revision=row["revision"],
            command_id=str(row["revision"]),
            actor="checker",
            action=action,
            **kwargs,
        )

    def external(self):
        name = "checker-local"
        m = RuntimeManager(self.ledger, allow)
        m.activate(name, Deployment.load(self.org, name).summary()["revision"], 0, "admin", "qa")
        r = ResourceManager(self.ledger)
        r.set_resource_policy("core", 1)
        slot = r.reserve_resources(1, 1, "req", {"core": 1})
        m.reserve("request", 1, 1, name, 1, slot["id"], ["observe"], "manual")
        m.observe("request", "checker", "running", "sent")
        return m

    def test_old_transfer(self):
        m = self.external()
        m.observe("request", "checker", "finished", "done", manifest="v1")
        self.change("cancel")
        self.change("retry", agent=self.actor)
        before = self.change("suspend")
        self.assertFalse(m.transfer("request", "checker", "v1", "v1"))
        self.assertEqual(before, self.ledger._job(1))

    def test_current_transfer_preserves_pause(self):
        m = self.external()
        m.observe("request", "checker", "finished", "done", manifest="v1")
        self.change("suspend")
        self.assertTrue(m.transfer("request", "checker", "v1", "v1"))
        self.assertEqual(self.ledger._job(1)["state"], "suspended")

    def test_task_retry(self):
        self.change("suspend")
        self.change("retry")
        for i in ("1", "2"):
            self.assertTrue(self.orgm.get_dependencies(VersionRef("job", "1", i)))
        self.orgm.confirm(self.task, "user", "withdraw", accepted=False)
        self.change("suspend")
        with self.assertRaises(OnHold):
            self.change("retry")
        self.assertEqual(self.ledger._job(1)["current_attempt"], 2)

    def test_cancel_tree(self):
        self.ledger.create_job("child", self.sid, 1)
        self.ledger.create_job("grandchild", self.sid, 2)
        self.change("cancel")
        for i in (1, 2, 3):
            self.assertEqual(self.ledger._job(i)["state"], "cancelled")

    def test_cancel_running(self):
        self.ledger.create_job("child", self.sid, 1)
        self.ledger.update_job(2, self.sid, "running")
        self.assertEqual(self.change("cancel")["state"], "unknown")
        self.assertTrue(self.jobs.attempt(2, 1)["stop_requested"])
        row = self.ledger.end_acp(2, self.sid, "end_turn", "approval")
        self.assertEqual(row["state"], "unknown")

    def test_constraints_only(self):
        m = GoalManager(self.ledger, allow)
        goal = m.plan("test", "a", "b", "year", {"a": ("min", 1)}, [])
        res = m.evaluate(goal, "a", "forecast", {str(i): {"a": i} for i in range(3)}, "forecast")
        self.assertEqual(res["eligible"], ["1", "2"])
        self.assertIsNone(res["winner"])

    def test_paths_and_diagrams(self):
        base = self.root / "skills/base"
        base.mkdir()
        (base / "SKILL.md").write_text("---\nname: base\ntools: [cpu]\n---\nBASIC", encoding="utf8")
        (self.root / "skills/review/SKILL.md").write_text(
            "---\nname: review\nrequires: [base]\n---\nCHECK", encoding="utf8"
        )
        self.orgm.department("top")
        self.orgm.department("sub", "top")
        before = self.orgm.views()
        self.orgm.report_to("checker", self.actor)
        v = self.orgm.views()
        self.assertEqual(v["department_mermaid"], before["department_mermaid"])
        self.assertNotEqual(v["reporting_mermaid"], before["reporting_mermaid"])
        self.assertEqual(v["direct_skills"]["checker"], ["review"])
        self.assertIn(["review", "base"], v["skill_paths"]["checker"])
        self.assertIn(["review", "base", "cpu"], v["tool_paths"]["review"])

    def test_deny_is_final(self):
        for access, error in [(Access.DENY, Denied), (Access.HOLD, OnHold)]:
            with self.assertRaises(error):
                OrganizationManager(self.ledger, lambda *_, verdict=access: verdict).confirm(
                    self.task, "checker", "ok"
                )

    def design(self, name="base", **overrides):
        from agokit.designs import PARAMETERS

        data = {
            "situation": "single team",
            "parameters": {p: {"choice": name, "reason": "review"} for p in PARAMETERS},
            "roles": {
                "reviewer": {
                    "agent": "checker",
                    "tasks": ["C1"],
                    "deployment": "checker-local",
                    "features": ["review"],
                    "series": "series",
                },
                "secretary": {"agent": self.actor, "tasks": ["C1"], "approver": True},
            },
            "independent": [["reviewer", "secretary"]],
        }
        return self.orgm.save_organization_design(name, "1", "analysis", "1", **(data | overrides))

    def test_comparison_and_adoption(self):
        self.design()
        self.design("other")
        keys = self.orgm.list_organization_designs("analysis", "1")
        self.assertEqual(len(keys), 2)
        result = self.orgm.compare_designs(("base", "1"), ("other", "1"))
        self.assertEqual(len(result["differences"]), 9)
        self.orgm.adopt("test", "base", "1", "user", "choose")
        self.assertEqual(self.orgm.adoption_history("test")[0]["name"], "base")
        issues = self.design(
            "incomplete",
            parameters={},
            roles={"a": {"agent": "checker", "tasks": []}, "b": {"agent": "checker", "tasks": []}},
            independent=[["a", "b"]],
        )
        self.assertEqual(issues["missing_approver"], ["C1"])
        self.assertEqual(issues["unassigned"], ["C1"])
        self.assertTrue(issues["conflicts"])
        with self.assertRaises(OnHold):
            self.orgm.adopt("test", "incomplete", "1", "user", "invalid")

    def test_project_override_and_expiration(self):
        from agokit.designs import ProjectRoute

        self.design()
        self.orgm.adopt("test", "base", "1", "user", "choose")
        self.orgm.assign(
            "test", self.task, "reviewer", "checker", self.now, self.now + timedelta(days=1)
        )
        self.external()
        route = ProjectRoute.current(self.ledger, "test", "C1", allow)
        with self.assertRaises(OnHold):
            route.resolve(self.ledger, "reviewer", "stale")
        m = RuntimeManager(self.ledger, allow)
        m.attest("checker-local", 1, "review", None, "series", True, "evidence")
        target = route.resolve(self.ledger, "reviewer", "stale")
        self.assertEqual(target.name, "checker-local")
        m.attest("checker-local", 1, "review", None, "series", False, "revoked")
        with self.assertRaises(OnHold):
            route.verify(self.ledger, "reviewer", target)

    def test_layered_requirements(self):
        from agokit.requirements import RequirementManager

        m = RequirementManager(self.ledger, allow)
        m.publish(
            "organization",
            self.org.name,
            "1",
            {"check": True},
            "user",
            "required",
            exceptions={"check": "director"},
        )
        m.publish("project", "test", "1", {"check": False}, "user", "different")
        with self.assertRaises(OnHold):
            m.resolve("test", self.task, "work")
        v = VersionRef("organization", self.org.name, "1")
        args = (v, "check", "test", self.task, "work")
        with self.assertRaises(ValueError):
            m.grant_exception(*args, "checker", "why", self.now + timedelta(days=1))
        m.grant_exception(*args, "director", "why", self.now + timedelta(days=1))
        with self.assertRaises(OnHold):
            m.resolve("test", self.task, "other")
        rules, pinned = m.resolve("test", self.task, "work")
        self.assertFalse(rules["check"])
        m.publish(
            "project",
            "test",
            "2",
            {"check": True},
            "user",
            "change",
            previous="1",
            action="reevaluate",
            affected={"artifact": "A"},
        )
        self.assertEqual(m.history("project", "test")[-1]["affected"], {"artifact": "A"})
        self.assertTrue(m.resolve("test", self.task, "work")[0]["check"])
        self.assertFalse(m.resolve("test", self.task, "work", pinned=pinned)[0]["check"])
        m.publish(
            "organization",
            self.org.name,
            "2",
            {"check": True},
            "user",
            "ban",
            previous="1",
            action="invalidate",
            affected={"project": "test"},
        )
        with self.assertRaises(OnHold):
            m.resolve("test", self.task, "work", pinned=pinned)

    def test_result_and_evaluation(self):
        m = GoalManager(self.ledger, allow)
        goal = m.plan("test", "a", "b", "period", {"score": ("min", 90)}, [])
        obs = m.record_result(
            goal, "a", {"x": {"score": 70}}, {"unit": "pct"}, VersionRef("artifact", "test/a", "1")
        )
        with self.assertRaises(ValueError):
            m.record_evaluation(obs, "a", "self")
        result = m.record_evaluation(obs, "b", "score below 90")
        self.assertEqual(result["state"], "infeasible")
        self.assertEqual(result["observation"], obs)

    def test_instruction_changes(self):
        from agokit.mediation import CommunicationManager

        manager = CommunicationManager(self.ledger, allow)
        for request in ("first", "next"):
            manager.send(request, 1, 1, "checker", self.actor, "review", ["shared"])
            manager.receive(request, self.actor)
            manager.receive(request, self.actor, open_refs=True)
        manager.instruct("first", "X", expires=self.now + timedelta(days=1))
        with self.assertRaises(Denied):
            manager.revise_instruction("test", "x", "first", self.actor, "first")
        manager.revise_instruction("test", "x", "first", "checker", "first", replacement="next")
        self.assertEqual(manager.active_instruction("test", "x", self.actor), "next")
        with self.assertRaises(OnHold):
            manager.revise_instruction("test", "x", "first", "checker", "first")
        manager.revise_instruction("test", "x", "first", "checker", "next")
        with self.assertRaises(OnHold):
            manager.active_instruction("test", "x", self.actor)
        self.assertEqual(
            [e["action"] for e in manager.instruction_history("test", "x", "first", "checker")],
            ["issue", "replace", "revise", "withdraw"],
        )

    def test_wait_owners(self):
        for i in range(3):
            self.ledger.create_job("participant", self.sid)
        self.change("wait", reason="response", target="ask", resolvers=[2])
        self.change("wait", 2, reason="approval", target="approval-1", resolvers=[3])
        args = {"reason": "conflict", "target": "scope-1"}
        with self.assertRaises(OnHold):
            self.change("wait", 3, **args, resolvers=[1])
        self.assertEqual(self.ledger.reasons(3, 1), [])
        self.change("wait", 3, **args, resolvers=[1, 4])
        with self.assertRaises(OnHold):
            self.change("reassign_wait", 3, **args, resolvers=[1])
        self.change("wait", 4, reason="user_input", target="human")
        self.change("suspend", 3)
        self.assertEqual(self.change("resume", 3)["state"], "waiting")

    def test_external_handoff(self):
        from agokit.operations import OperationService

        manager = self.external()
        ops = OperationService(self.ledger)
        ops.configure("test")
        ops._move(ops.row(), "closing")
        ops.finish_stop()
        self.assertEqual(ops.status()["state"], "closing")
        with self.assertRaises(ValueError):
            manager.handoff("request", "missing", self.actor, "assigned")
        manager.handoff("request", self.actor, "checker", "follow up")
        ops.finish_stop()
        info = ops.status()
        self.assertEqual(info["state"], "closed")
        self.assertEqual(info["pending"]["external"][0]["owner"], self.actor)
        self.assertEqual(info["pending"]["held"][0]["id"], 1)

    def test_approver_and_independence(self):
        from dataclasses import replace

        from agokit.designs import ProjectRoute
        from agokit.requirements import RequirementManager
        from agokit.workflows import Team

        self.design()
        self.orgm.adopt("test", "base", "1", "user", "choose")
        self.orgm.assign(
            "test", self.task, "reviewer", "checker", self.now, self.now + timedelta(days=1)
        )
        RequirementManager(self.ledger, allow).publish(
            "organization", self.org.name, "1", {"independent": True}, "user", "review"
        )
        route = ProjectRoute.current(self.ledger, "test", "C1", allow)
        team = Team.load(self.org, "demo")
        route.verify_approver(self.ledger, team)
        with self.assertRaises(OnHold):
            route.verify_approver(self.ledger, replace(team, approver="reviewer"))
        self.db.execute(
            "INSERT INTO artifacts(id,project,job,attempt,author) VALUES(1,'test',1,1,'checker')"
        )
        for ids in [(), (1,)]:
            with self.assertRaisesRegex(OnHold, "独立性"):
                replace(route, artifacts=ids).resolve(self.ledger, "reviewer", "checker-local")


class DesignWorkflowTest(OrganizationCase):
    def test_designed_consult(self):
        import asyncio

        from agokit.designs import PARAMETERS
        from agokit.workflows import run_workflow

        add_echo(self.root)
        org = Organization.load(self.root)
        now = datetime.now(UTC)
        with connect(org) as db:
            db.create_project("test")
            p = OrganizationManager(db, allow)
            from agokit.budgets import BudgetManager

            policy = BudgetManager(db, allow).define(
                "default",
                "characters",
                now - timedelta(hours=1),
                now + timedelta(hours=1),
                "owner",
                "consult",
                hard=50000,
            )
            task = TaskRef("a", "1", "check")
            p.analyze(task, "verify", "interview", [])
            p.confirm(task, "user", "yes")
            p.save_organization_design(
                "single",
                "1",
                "a",
                "1",
                situation="test",
                resources={
                    "reason": "consult",
                    "contracts": {
                        "default": {
                            "allocation": {"characters": 40000},
                            "requests": {"reviewer": {"characters": 20000}},
                        }
                    },
                },
                parameters={k: {"choice": "a", "reason": "b"} for k in PARAMETERS},
                roles={
                    "reviewer": {
                        "tasks": ["check"],
                        "agent": "checker",
                        "deployment": "checker-local",
                    },
                    "secretary": {"tasks": ["check"], "agent": org.secretary, "approver": True},
                },
            )
            p.adopt("test", "single", "1", "user", "ok")
            p.assign("test", task, "reviewer", "checker", now, now + timedelta(days=1))
            name = "checker-local"
            RuntimeManager(db, allow).activate(
                name, Deployment.load(org, name).summary()["revision"], 0, "admin", "qa"
            )
        with self.assertRaises(OnHold):
            asyncio.run(run_workflow(org, "review", "test", "demo", "hello"))
        result = asyncio.run(
            run_workflow(org, "review", "test", "demo", "hello", task_id="check", check=allow)
        )
        self.assertEqual(result["state"], "approval")

        with connect(org) as db:
            report = BudgetManager(db).balance(policy)
            self.assertGreater(int(report["used"]), 0)
            self.assertEqual(int(report["free"]), 10000)

    def test_structured_requests(self):
        import asyncio
        import json
        from unittest.mock import patch

        from agokit.bridge import RequestBridge
        from agokit.dispatch import ask
        from agokit.execution import ExecutionContext, ToolExecutor
        from agokit.registry import Binding, ToolRegistry

        add_echo(self.root)
        org = Organization.load(self.root)
        with connect(org) as ledger:
            ledger.create_project("test")
        calls = []

        async def measure(ctx: ExecutionContext, n: int) -> int:
            calls.append((ctx.executor_id, ctx.target_refs, n))
            return n

        reg = ToolRegistry.build(
            "v1",
            "name: measure\ntype: basic\nhandler: trusted\npermissions: [read]\n",
            {"trusted": Binding(measure, ("read",))},
        )
        target = VersionRef("artifact", "A", "v1")
        bridge = RequestBridge(
            reg,
            ToolExecutor(lambda ctx, op: Access.ALLOW),
            {"checker-local": {"measure": {"A": target}}},
        )

        async def turn(client, dep, cwd, task):
            client.external_id = "external-1"
            with connect(org) as ledger:
                ledger.bind_acp(client.session, client.external_id)
            request = f"job-{client.job}-1"
            self.assertIn(request, task)

            def reply(key):
                return json.dumps(
                    {
                        "agokit_request": {
                            "request_id": key,
                            "operation": "measure",
                            "target": "A",
                            "args": {"n": 3},
                        }
                    }
                )

            deadline = datetime.now(UTC) + timedelta(seconds=15)
            self.assertIsNone(await bridge.handle(org, client, dep, "requested measure", deadline))
            self.assertEqual(
                (await bridge.handle(org, client, dep, reply("foreign"), deadline)).status, "denied"
            )
            msg = reply(request)
            self.assertEqual(
                (await bridge.handle(org, client, dep, msg, deadline)).status, "success"
            )
            client.chunks.append(msg)
            return "end_turn"

        with patch("agokit.dispatch.turn", turn):
            result = asyncio.run(ask(org, "checker-local", "test", "ask", bridge=bridge))
        self.assertEqual(result["management"].status, "duplicate")
        self.assertEqual(calls, [("checker", (target,), 3)])

    def test_instruction_migration(self):
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch

        from agokit import migration
        from agokit.ledger import SCHEMA

        with closing(sqlite3.connect(":memory:")) as db:
            with patch.object(migration, "VERSION", 10):
                migration.initialize(db, SCHEMA)
            db.execute("INSERT INTO projects VALUES('test','time')")
            db.execute("INSERT INTO messages(id,sender,sent) VALUES('old','checker','time')")
            db.execute("INSERT INTO directives VALUES('test','scope','old','active',NULL)")
            migration.initialize(db, SCHEMA)
            migration.initialize(db, SCHEMA)
            self.assertEqual(
                db.execute("SELECT identity,state FROM directives").fetchall(), [("old", "active")]
            )
            self.assertEqual(
                db.execute("SELECT identity,action,state,actor FROM instruction_events").fetchall(),
                [("old", "migration", "active", "checker")],
            )
