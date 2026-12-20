from test_cli import OrganizationCase

from agokit import usage
from agokit.deployment import Deployment
from agokit.execution import Access, OnHold, VersionRef
from agokit.ledger import connect
from agokit.mediation import CommunicationManager, Denied, SessionManager, WorkflowManager
from agokit.organization import Organization
from examples.add_echo import add_echo


def allow(*args):
    return Access.ALLOW


class MediationTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.org = Organization.load(self.root)
        self.refs = (VersionRef("input", "test", "1"),)
        with connect(self.org) as db:
            db.create_project("test")
            db.open_session("test")
            db.create_job("test", 1, refs=self.refs)

    def test_route(self):
        with connect(self.org) as db:
            c = CommunicationManager(db, allow)
            for request in ("a", "b"):
                c.send(
                    request, 1, 1, self.org.secretary, "checker", "review", ["shared", "private"]
                )
                c.receive(request, "checker")
                c.check = lambda a, o, s: (
                    Access.DENY if a == "checker" and "private" in s else Access.ALLOW
                )
                with self.assertRaises(Denied):
                    c.receive(request, "checker", open_refs=True)
                c.check = allow
                self.assertEqual(
                    c.receive(request, "checker", open_refs=True), ("shared", "private")
                )
                c.receive(request, "checker", answer="answer")
                self.assertEqual(c.read_answer(request, self.org.secretary), "answer")
                c.instruct(request, " X " if request == "a" else "ｘ")
            self.assertEqual(db.rows("SELECT DISTINCT state FROM directives"), [{"state": "held"}])
            with self.assertRaises(OnHold):
                c.active_instruction("test", "x", "checker")
            c.arbitrate("b", "x", "judge")
            self.assertEqual(c.active_instruction("test", "x", "checker"), "b")
            self.assertEqual(
                db.rows("SELECT source FROM directives WHERE state='active'"), [{"source": "b"}]
            )

    def test_protected_resume(self):
        dep = Deployment.load(self.org, "checker-local")
        with connect(self.org) as db:
            args = (db, dep, "test", "private text", None)
            sid, job, *_ = usage.begin(*args, None, None, check=allow, refs=("public", "private"))
            self.assertEqual(db._job(job)["title"], "ACP")
            with self.assertRaises(Denied):
                usage.verify_turn(db, sid, dep, lambda *args: Access.DENY)
            db.bind_acp(sid, "external")
            db.end_acp(job, sid, "end_turn", "completed")

            def restricted(a, o, s):
                return Access.DENY if "private" in s else Access.ALLOW

            with self.assertRaises(Denied):
                usage.begin(*args, sid, None, check=restricted)
            new, _, external, mode = usage.begin(
                *args, sid, "summary", check=restricted, refs=("public",)
            )
            self.assertEqual((external, mode), (None, "handoff"))
            self.assertEqual(SessionManager(db, restricted).sources(new), ("public",))

    def test_cycle_and_checkpoint(self):
        with connect(self.org) as db:
            c = WorkflowManager(db)
            db.create_job("other", 1, refs=self.refs)
            for job, target in ((1, 2), (2, 1)):

                def wait(job=job, target=target):
                    c.transition(
                        job,
                        attempt=1,
                        revision=db._job(job)["revision"],
                        command_id="wait",
                        actor="a",
                        action="wait",
                        reason="response",
                        target=f"job:{target}",
                    )

                if job == 2:
                    with self.assertRaises(OnHold):
                        wait()
                else:
                    wait()
            c.step(2, 1, "first", self.refs, allow, lambda: "out")
        with connect(self.org) as db:
            c = WorkflowManager(db)
            self.assertEqual(c.step(2, 1, "first", self.refs, allow, self.fail), "out")
            with self.assertRaises(OnHold):
                c.step(2, 1, "first", (), allow, self.fail)

    def test_subtask(self):
        with connect(self.org) as db:
            w = WorkflowManager(db)
            w.register_subtask("test", "root", "leaf")
            with self.assertRaises(ValueError):
                w.register_subtask("test", "leaf", "root")
        (self.root / "workflows/recur.dependencies.yaml").write_text(
            "children: [{name: recur, from_scope: root, subtask: leaf}]"
        )
        (self.root / "workflows/recur.py").write_text(
            """async def run(ctx,task):
    if task=="leaf": return "yes"
    return (await ctx.run("recur","leaf",subtask=task))["response"]
""",
            encoding="utf8",
        )
        args = (
            "workflow",
            "run",
            "recur",
            "leaf-task",
            "--team",
            "demo",
            "--project",
            "test",
            "--by",
            "secretary",
        )
        self.assertIn("未登録", self.run_cli(*args, error=True))
        script = self.root / "workflows/recur.py"
        script.write_text(script.read_text().replace("subtask=task", "subtask='leaf'"))
        self.assertEqual(self.run_cli(*args)["response"], "yes")
