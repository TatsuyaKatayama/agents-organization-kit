import sys
from pathlib import Path

import yaml
from test_cli import OrganizationCase

from examples.add_echo import add_echo


class ContinuityTests(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.run_cli("project", "create", "demo")
        self.runtime("resume")

    def runtime(self, mode):
        cmd = [sys.executable, str(Path(__file__).with_name("session_agent.py").resolve()), mode]
        Path("runtimes/echo.yaml").write_text(
            yaml.safe_dump({"protocol": "acp", "transport": "stdio", "command": cmd}),
            encoding="utf8",
        )

    def flow(self, body, *options, error=False):
        Path("workflows/dialog.py").write_text(
            "async def run(ctx,task):\n    " + body.replace("\n", "\n    "), encoding="utf8"
        )
        return self.run_cli(
            "workflow",
            "run",
            "dialog",
            "ask",
            "--team",
            "demo",
            "--project",
            "demo",
            *options,
            error=error,
        )

    def test_default_and_inherit(self):
        body = """a=await ctx.instruct('reviewer',task)
ctx.review(a['job'],True,'ok')
b=await ctx.consult('reviewer','next')
ctx.review(b['job'],True,'ok')
return b['mode']"""
        first = self.flow(body)
        self.assertEqual(first["response"], "resume")
        second = self.flow(body, "--inherit", str(first["job"]))
        turns = self.run_cli("usage", "--session", str(second["sessions"]["reviewer"]))["turns"]
        self.assertEqual([r["mode"] for r in turns], ["new", "resume", "resume", "resume"])
        self.assertEqual(turns[0]["context_remaining"], 400)
        self.assertEqual(self.flow(body)["response"], "resume")
        self.assertEqual(self.run_cli("usage")["session_count"], 2)

    def test_explicit_and_fresh(self):
        old = self.run_cli("ask", "checker-local", "start", "--project", "demo")
        body = """a=await ctx.instruct('reviewer',task,source={})
ctx.review(a['job'],True,'ok')
b=await ctx.instruct('reviewer','next',source='new')
ctx.review(b['job'],True,'ok')
return a['mode']+b['mode']""".format(old["session"])
        self.assertEqual(self.flow(body)["response"], "resumenew")
        self.assertIn("継続先", self.flow(body, error=True))

    def test_per_role_override_and_errors(self):
        old = self.run_cli("ask", "checker-local", "start", "--project", "demo")
        body = """r=await ctx.instruct("reviewer",task)
ctx.review(r["job"],True,"received")
return r["mode"]"""
        first = self.flow(body, "--source", f"reviewer={old['session']}")
        self.assertEqual(first["response"], "resume")
        fresh = self.flow(body, "--inherit", str(first["job"]), "--source", "reviewer=new")
        self.assertEqual(fresh["response"], "new")
        self.assertIn(
            "stale_source", self.flow(body, "--source", f"reviewer={old['session']}", error=True)
        )
        self.assertIn("invalid_run", self.flow(body, "--inherit", "999999", error=True))
        self.assertEqual(self.run_cli("usage")["session_count"], 2)

    def test_review(self):
        body = """a=await ctx.audit('secretary','reviewer','first',['test'])
b=await ctx.audit('secretary','reviewer','diff',['test'])
return a['branch']+b['branch']+str(b['review']['session'])"""
        result = self.flow(body)
        latest = str(result["sessions"]["reviewer"])
        self.assertEqual(result["response"], "revisepass" + latest)
        usage = self.run_cli("usage", "--session", latest)["turns"][-1]["tokens"]
        self.assertEqual((usage["cached_read_tokens"], usage["cached_write_tokens"]), (3, 1))

    def test_meeting(self):
        body = """r=await ctx.meeting('reviewer',['reviewer'],'topic',recorder='reviewer',source='new')
return r['state']"""
        result = self.flow(body)
        latest = str(result["sessions"]["reviewer"])
        turns = self.run_cli("usage", "--session", latest)["turns"]
        self.assertEqual([r["mode"] for r in turns], ["new", "resume", "resume", "resume"])

    def test_child(self):
        Path("workflows/dialog.dependencies.yaml").write_text("children: [{name: review}]")
        body = """child=await ctx.run('review',task)
ctx.review(child['job'],True,'ok')
reply=await ctx.instruct('reviewer','next')
ctx.review(reply['job'],True,'ok')
return reply['mode']"""
        self.assertEqual(self.flow(body)["response"], "resume")

    def test_schedule(self):
        import asyncio

        from agokit.ledger import connect
        from agokit.operations import OperationService
        from agokit.organization import Organization
        from agokit.service_queue import Queue
        from agokit.service_runtime import execute

        Path("workflows/dialog.py").write_text(
            """async def run(ctx, task):
    reply=await ctx.instruct("reviewer",task)
    ctx.review(reply["job"],True,"received")
    return reply["mode"]
""",
            encoding="utf8",
        )
        self.run_cli("update")
        org = Organization.load(self.root)
        with connect(org) as db:
            OperationService(db).start()
        spec = {
            "schema": 1,
            "id": "dialog",
            "project": "demo",
            "procedure": "workflow/dialog",
            "inputs": {"team": "demo", "task": "draft"},
            "inherit": "previous",
        }
        for i, expected in enumerate(("new", "resume")):
            key = "slot:" + str(i)
            with connect(org) as db:
                queue = Queue(db)
                queue.enqueue(spec, schedule="daily", internal=key)
                queue.move(key, "running", {})
                row = queue.get(key)
            result = asyncio.run(execute(org, row))
            self.assertEqual(result["response"], expected)
            self.assertIn("reviewer", result["sessions"])
            with connect(org) as db:
                Queue(db).move(key, "completed", result)
        body = """reply=await ctx.instruct("reviewer",task)
ctx.review(reply["job"],True,"received")
return reply["mode"]"""
        self.assertEqual(self.flow(body, "--inherit", str(result["job"]))["response"], "resume")

    def test_unsupported(self):
        self.runtime("none")
        body = """a=await ctx.consult('reviewer',task)
ctx.review(a['job'],True,'ok')
await ctx.instruct('reviewer','next')
return 'wrong'"""
        self.assertIn("復元", self.flow(body, error=True))
