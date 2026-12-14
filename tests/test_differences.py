from datetime import UTC, datetime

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
