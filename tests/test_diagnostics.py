import json
from pathlib import Path

from test_cli import OrganizationCase

from agokit.ledger import connect
from agokit.operations import OperationService
from agokit.organization import Organization
from agokit.service_queue import Queue
from agokit.service_worker import work
from examples.add_echo import add_echo


class DiagnosticTests(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.run_cli("project", "create", "demo")

    def launch(self, code):
        Path("workflows/check.py").write_text(code, encoding="utf8")
        self.run_cli("update")
        self.org = Organization.load(self.root)
        with connect(self.org) as db:
            ops = OperationService(db)
            ops.start()
            generation = ops.require_open()
            q = Queue(db)
            q.enqueue(
                {
                    "schema": 1,
                    "id": "case",
                    "procedure": "workflow/check",
                    "project": "demo",
                    "inputs": {"team": "demo", "task": "input"},
                }
            )
            q.move("case", "running", {})
        work(self.org, generation, "case")
        return self.run_cli("service", "show", "case")

    def test_user_failure(self):
        result = self.launch("""def verify():
    token="never-save-me"
    raise ValueError("担当範囲外 " + token)
async def run(ctx,task):
    reply=await ctx.instruct("reviewer",task,key="design")
    with ctx.stage("設計検収",job=reply["job"]):
        verify()
    return task
""")
        self.assertEqual(result["state"], "waiting")
        self.assertIsNone(result["due"])
        self.run_cli("service", "cancel", "case", error=True)
        summary = result["last_fault"]
        self.assertNotIn("trace", summary)
        self.assertNotIn("message", summary)
        job = self.run_cli("job", "show", "1")
        self.assertEqual(job["state"], "waiting")
        self.assertEqual(job["reasons"], ["child"])
        self.assertEqual(job["decision_guidance"]["next_jobs"], [2])
        self.assertEqual(job["execution_result"], "failed")
        self.assertEqual(job["last_fault"], summary)
        self.assertEqual(self.run_cli("job", "show", "2")["state"], "approval")
        detail = self.run_cli("job", "show", "1", "--detail")["last_fault"]
        self.assertEqual(detail, self.run_cli("service", "show", "case", "--detail")["last_fault"])
        self.assertEqual((detail["job"], detail["workflow"]), (1, "check"))
        self.assertEqual(detail["stage"], "設計検収")
        self.assertEqual(detail["related_job"], 2)
        self.assertEqual(detail["last_standard"]["run"], "1:design")
        self.assertEqual(detail["exception"], "ValueError")
        self.assertEqual(detail["location"], {"function": "verify", "file": "check.py", "line": 3})
        self.assertEqual(detail["message"], "担当範囲外 [redacted]")
        self.assertEqual([x["function"] for x in detail["trace"][-2:]], ["run", "verify"])
        self.assertNotIn("never-save-me", json.dumps(detail))
        with connect(self.org) as db:
            self.assertEqual(db.db.execute("select count(*) from workflow_faults").fetchone()[0], 1)

    def test_last_child_closes_failed_parent(self):
        self.launch("""async def run(ctx,task):
    await ctx.instruct("reviewer",task)
    await ctx.instruct("reviewer",task,source="new")
    raise ValueError("検収失敗")
""")
        for child, choice, expected in [(2, "reject", "waiting"), (3, "accept", "failed")]:
            self.run_cli(
                "workflow", "decide", str(child), choice, "--by", "secretary", "--reason", "checked"
            )
            job = self.run_cli("job", "show", "1")
            self.assertEqual(job["state"], expected)
            self.assertEqual(self.run_cli("service", "show", "case")["state"], expected)
            self.assertEqual(job["execution_result"], "failed")
        self.assertEqual(job["reasons"], [])
        self.assertEqual(job["events"][-1]["kind"], "children_closed")

    def test_retry_same_plan(self):
        self.launch("""from pathlib import Path
async def run(ctx,task):
    reply=await ctx.instruct("reviewer",task,key="design")
    if not Path("ready").exists():
        raise ValueError("not ready")
    return str(reply["job"])
""")
        args = ["--team", "demo", "--project", "demo", "--retry", "1"]
        self.run_cli("workflow", "run", "check", "input", *args, error=True)
        self.run_cli(
            "workflow", "decide", "2", "accept", "--by", "secretary", "--reason", "verified"
        )
        Path("ready").touch()
        self.run_cli("workflow", "run", "check", "changed", *args, error=True)
        r = self.run_cli("workflow", "run", "check", "input", *args)
        self.assertEqual((r["response"], r["state"]), ("2", "approval"))
        job = self.run_cli("job", "show", "1")
        self.assertEqual(job["current_attempt"], 2)
        self.assertEqual(job["children"], [2])
        self.run_cli("workflow", "decide", "1", "reject", "--by", "secretary", "--reason", "no")
        self.run_cli("workflow", "run", "check", "input", *args, error=True)
        self.assertEqual(self.run_cli("service", "show", "case")["state"], "failed")

    def test_changed_plan_requires_new_workflow(self):
        self.launch("""async def run(ctx,task):
    raise ValueError("failed")
""")
        self.run_cli("stop")
        Path("workflows/check.py").write_text(
            "async def run(ctx,task): return task", encoding="utf8"
        )
        self.run_cli("update")
        self.run_cli("start")
        self.run_cli(
            "workflow",
            "run",
            "check",
            "input",
            "--team",
            "demo",
            "--project",
            "demo",
            "--retry",
            "1",
            error=True,
        )
        self.assertEqual(self.run_cli("job", "show", "1")["current_attempt"], 1)

    def test_no_stage(self):
        r = self.launch("""async def run(ctx,task):
    raise KeyError("secret document text")
""")
        self.assertEqual(r["state"], "failed")
        self.assertEqual(r["last_fault"]["exception"], "KeyError")
        self.assertNotIn("stage", r["last_fault"])
        job = self.run_cli("job", "show", "1", "--detail")
        self.assertEqual(job["state"], "failed")
        self.assertNotIn("secret document", str(job))

    def test_standard(self):
        result = self.launch("""async def run(ctx,task):
    await ctx.audit("reviewer","reviewer","test",["ok"])
    return task
""")
        self.assertEqual(result["last_fault"]["source"], "standard")
        self.assertEqual(result["last_fault"]["last_standard"]["workflow"], "review")
        with connect(self.org) as db:
            self.assertEqual(db.db.execute("select count(*) from workflow_faults").fetchone()[0], 1)
