from pathlib import Path

from test_cli import OrganizationCase

from examples.add_echo import add_echo


class QualityTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)

    def test_impact_includes_transitive_reference(self):
        review = Path("skills/review/SKILL.md")
        review.write_text("---\nname: review\nrequires: [basic]\n---\nreview", encoding="utf-8")
        Path("skills/basic").mkdir()
        Path("skills/basic/SKILL.md").write_text("---\nname: basic\n---\ncommon", encoding="utf-8")
        result = self.run_cli("quality", "impact", "basic")
        self.assertEqual(result["agents"], ["checker"])
        self.assertEqual(result["deployments"], ["checker-local"])
        self.assertTrue(result["teams"]["demo"]["suite"])

    def test_regression_and_recovery(self):
        first = self.run_cli("quality", "check", "review")
        self.assertTrue(first["ok"])
        stats = first["runs"]["demo"]["summary"]["team"]
        self.assertEqual(stats["consultations"], 1)
        self.assertEqual(stats["usage"]["turn_count"], 1)
        self.assertIsNone(stats["usage"]["session_costs"])
        skill = Path("skills/review/SKILL.md")
        original = skill.read_text(encoding="utf-8")
        skill.write_text(original.replace("合否とその根拠", "欠落"), encoding="utf-8")
        self.assertFalse(self.run_cli("quality", "run", "demo", exit_code=1)["ok"])
        failed = self.run_cli("quality", "show", "2")
        self.assertFalse(failed["ok"])
        delta = self.run_cli("quality", "compare", "1", "2")
        self.assertEqual(delta["regressions"], [["team", "handoff", 1]])
        self.assertNotEqual(*delta["revisions"])
        skill.write_text(original, encoding="utf-8")
        self.assertTrue(self.run_cli("quality", "run", "demo")["ok"])
        self.assertEqual(
            self.run_cli("quality", "compare", "2", "3")["improvements"], [["team", "handoff", 1]]
        )

    def test_untested_team_prevents_skill_approval(self):
        Path("teams/second.yaml").write_bytes(Path("teams/demo.yaml").read_bytes())
        result = self.run_cli("quality", "check", "review", exit_code=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["missing"], ["second"])
        self.assertTrue(result["runs"]["demo"]["ok"])
        Path("tests/second.yaml").write_bytes(Path("tests/demo.yaml").read_bytes())
        spec = Path("packages/demo.yaml").read_text(encoding="utf-8")
        Path("packages/second.yaml").write_text(
            spec.replace("tests/demo.yaml", "tests/second.yaml"), encoding="utf-8"
        )
        checked = self.run_cli("quality", "check", "review")
        self.assertTrue(checked["ok"])
        self.assertEqual(set(checked["runs"]), {"demo", "second"})

    def test_incompatible_inputs(self):
        self.run_cli("quality", "run", "demo", "--repeat", "0", error=True)
        first = self.run_cli("quality", "run", "demo", "--repeat", "2")
        self.assertEqual(len({trial["project"] for trial in first["trials"]}), 2)
        test = Path("tests/demo.yaml")
        test.write_text(
            test.read_text(encoding="utf-8").replace("確認を依頼します", "別の依頼"),
            encoding="utf-8",
        )
        self.run_cli("quality", "run", "demo")
        self.assertIn("期待値", self.run_cli("quality", "compare", "1", "2", error=True))
