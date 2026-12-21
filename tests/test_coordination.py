from pathlib import Path

import yaml
from test_cli import OrganizationCase

from agokit.organization import Organization
from agokit.workflows import Team, config_version
from examples.add_echo import add_echo


class CoordinationTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.run_cli("project", "create", "test")
        self.run_cli("agent", "add", "planner", "--instructions", "企画")
        self.run_cli("deployment", "add", "planning", "--agent", "planner", "--runtime", "echo")
        self.path = Path("teams/demo.yaml")
        self.team = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        self.team["members"]["planner"] = "planning"
        Path("workflows/simple.py").write_text("async def run(ctx, task): return task")
        Path("workflows/assign.dependencies.yaml").write_text(
            "children: [{name: simple, role: planner}]"
        )
        Path("workflows/assign.py").write_text(
            "async def run(ctx, task):\n"
            "    child=await ctx.run('simple',task,role='planner')\n"
            "    return child['response']"
        )

    def policy(self, **settings):
        self.team["coordination"] = settings
        self.path.write_text(yaml.safe_dump(self.team), encoding="utf-8")

    def execute(self, name="simple", error=False):
        return self.run_cli(
            "workflow", "run", name, "proposal", "--project", "test", "--team", "demo", error=error
        )

    def vote(self, role, choice="accept", error=False):
        return self.run_cli(
            "workflow", "decide", "1", choice, "--by", role, "--reason", "照合済み", error=error
        )

    def test_legacy_publication_marker_preserves_team_version(self):
        org = Organization.load(self.root, draft=True)
        decision = {"rule": "single", "voters": [self.team["approver"]]}
        self.policy(decision=decision)
        original = Team.load(org, "demo")
        marker = {"approval": "required", "reason": "legacy-default"}
        self.policy(decision=decision, publication=marker)
        loaded = Team.load(org, "demo")
        self.assertEqual(loaded, original)
        self.assertEqual(config_version(org, loaded), config_version(org, original))
        for policy in (None, {**marker, "approval": "not-required"}, {**marker, "extra": True}):
            with self.subTest(policy=policy):
                self.policy(publication=policy)
                with self.assertRaisesRegex(ValueError, "coordination"):
                    Team.load(org, "demo")

    def test_majority_frozen_on_creation(self):
        self.policy(decision={"rule": "majority", "voters": ["secretary", "reviewer", "planner"]})
        self.execute()
        self.policy()
        self.assertEqual(self.vote("reviewer")["state"], "approval")
        self.vote("reviewer", error=True)
        self.assertEqual(self.vote("secretary", "reject")["state"], "approval")
        self.assertEqual(self.vote("planner")["state"], "completed")
        self.assertEqual(len(self.run_cli("job", "show", "1")["votes"]), 3)

    def test_unanimous(self):
        self.policy(decision={"rule": "unanimous", "voters": ["reviewer", "planner"]})
        self.execute()
        self.vote("secretary", error=True)
        self.assertEqual(self.vote("planner", "reject")["state"], "failed")

    def test_revoked_vote_is_not_counted_at_finalization(self):
        self.policy(decision={"rule": "majority", "voters": ["secretary", "reviewer", "planner"]})
        self.execute()
        self.vote("reviewer")
        self.policy(decision={"rule": "majority", "voters": ["secretary", "planner"]})
        self.assertIn("決裁権", self.vote("planner", error=True))
        job = self.run_cli("job", "show", "1")
        self.assertEqual(job["state"], "approval")
        self.assertEqual(len(job["decisions"]), 1)

    def test_changed_artifact_requires_new_votes(self):
        self.policy(
            decision={"rule": "unanimous", "voters": ["reviewer", "planner"]},
            artifacts=["result.txt"],
        )
        self.execute()
        path = Path("workspaces/test/result.txt")
        path.write_text("v1")
        self.vote("reviewer")
        path.write_text("v2")
        self.assertEqual(self.vote("planner")["state"], "approval")
        self.assertEqual(self.vote("reviewer")["state"], "completed")
        job = self.run_cli("job", "show", "1")
        self.assertEqual([a["state"] for a in job["approvals"]], ["superseded", "used"])
        self.assertEqual(len(job["decisions"]), 3)

    def test_replaced_approver_cannot_exercise_old_decision(self):
        self.policy()
        self.execute()
        self.team["approver"] = "planner"
        self.policy()
        self.assertIn("権限", self.vote("secretary", error=True))
        self.vote("planner", error=True)
        job = self.run_cli("job", "show", "1")
        self.assertEqual(job["votes"], [])
        self.assertEqual(job["state"], "approval")

    def test_revoke_delegation_before_vote(self):
        self.policy(decision={"delegates": ["reviewer"]})
        self.execute()
        self.run_cli(
            "workflow",
            "delegate",
            "1",
            "--by",
            "secretary",
            "--reason",
            "担当変更",
            "--to",
            "reviewer",
        )
        self.policy()
        self.assertIn("委譲", self.vote("reviewer", error=True))
        self.assertEqual(self.run_cli("job", "show", "1")["votes"], [])

    def test_single_delegation_and_artifact(self):
        self.policy(decision={"delegates": ["reviewer"]}, artifacts=["report.md"])
        self.execute()
        args = ("workflow", "delegate", "1", "--by", "secretary", "--reason", "担当変更", "--to")
        self.run_cli(*args, "planner", error=True)
        self.run_cli(*args, "reviewer")
        self.vote("secretary", error=True)
        self.assertIn("成果物", self.vote("reviewer", error=True))
        Path("workspaces/test/report.md").write_text("report")
        self.assertEqual(self.vote("reviewer")["state"], "completed")

    def test_rules_block_unlisted_work(self):
        self.policy(consult={})
        self.assertIn("consult", self.execute("review", error=True))
        self.policy(delegate={})
        self.assertIn("delegate", self.execute("assign", error=True))
        self.policy(procedures={"secretary": ["simple"]})
        self.assertIn("procedures", self.execute("review", error=True))
        self.policy(skills={"reviewer": ["missing"]})
        self.assertIn("必須スキル", self.execute(error=True))
        self.policy(skills={"reviewer": ["review"]}, delegate={"secretary": ["planner"]})
        self.execute("assign")
        self.assertEqual(self.run_cli("job", "list")[-1]["agents"], "planner")
