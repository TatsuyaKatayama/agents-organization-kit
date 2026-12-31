from pathlib import Path

from test_cli import OrganizationCase

from examples.add_echo import add_echo


class WorkflowTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.run_cli("project", "create", "demo")

    def execute(self, name="request", role="secretary", error=False):
        return self.run_cli(
            "workflow",
            "run",
            name,
            "照合",
            "--team",
            "demo",
            "--project",
            "demo",
            "--by",
            role,
            error=error,
        )

    def decide(self, job, role="secretary", error=False):
        return self.run_cli(
            "workflow",
            "decide",
            str(job),
            "accept",
            "--by",
            role,
            "--reason",
            "照合済み",
            error=error,
        )

    def test_nested_runs(self):
        self.assertEqual(self.run_cli("team", "list")[0]["approver"], "secretary")
        self.assertEqual(len(self.run_cli("workflow", "list")), 4)
        result = self.execute()
        self.assertIn("照合", result["response"])
        rows = self.run_cli("job", "list")
        self.assertEqual([r["parent"] for r in rows], [None, 1, 2])
        self.assertEqual([r["state"] for r in rows], ["approval", "completed", "completed"])
        self.decide(1)
        self.assertEqual(self.run_cli("status")["open_sessions"], 0)

    def test_bottom_up(self):
        self.execute(role="reviewer")
        self.assertEqual(self.run_cli("job", "show", "1")["workflow"]["proposer"], "reviewer")
        self.assertNotIn("決裁候補", self.decide(3, role="reviewer", error=True))
        guide = self.run_cli("job", "show", "1")["decision_guidance"]
        self.assertEqual(guide["status"], "waiting_children")
        self.assertEqual([b["job"] for b in guide["blockers"]], [2, 3])
        error = self.decide(1, error=True)
        self.assertIn("2 (approval: 子ジョブ待ち)", error)
        self.assertIn("次の決裁候補: 3", error)
        self.run_cli("job", "update", "3", "completed", "--session", "1", error=True)
        for job in (3, 2, 1):
            root = self.run_cli("job", "show", "1")["decision_guidance"]
            self.assertEqual(root["next_jobs"], [job])
            leaf = self.run_cli("job", "show", str(job))["decision_guidance"]
            self.assertEqual(leaf["status"], "candidate")
            self.assertEqual(leaf["blockers"], [])
            self.decide(job)
        self.assertEqual(self.run_cli("status")["jobs"], {"completed": 3})

    def test_no_vote_for_unknown_or_previous_attempt(self):
        from agokit.ledger import connect
        from agokit.organization import Organization

        self.execute(role="reviewer")
        org = Organization.load(self.root)
        with connect(org) as db:
            db.db.execute("UPDATE jobs SET state='unknown' WHERE id=3")
            guide = db.show_job(1)["decision_guidance"]
            self.assertEqual(guide["next_jobs"], [])
            self.assertIn("照合", guide["blockers"][-1]["reason"])
            db.db.execute("UPDATE jobs SET parent_attempt=0 WHERE id=3")
            self.assertEqual(db.show_job(1)["decision_guidance"]["next_jobs"], [2])

    def test_denied_and_cycles(self):
        self.execute(role="unlisted", error=True)
        self.assertEqual(self.run_cli("job", "list"), [])
        Path("workflows/loop.dependencies.yaml").write_text("children: [{name: loop}]")
        Path("workflows/loop.py").write_text(
            'async def run(ctx, task): return await ctx.run("loop", task)', encoding="utf-8"
        )
        self.assertIn("循環", self.execute("loop", error=True))
        self.assertEqual(self.run_cli("status")["jobs"], {})
        self.assertEqual(self.run_cli("status")["open_sessions"], 0)
