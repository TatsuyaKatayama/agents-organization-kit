from contextlib import chdir
from datetime import UTC, datetime, timedelta

from test_cli import OrganizationCase

from agokit.candidates import SkillManager
from agokit.execution import Access, OnHold, TaskRef, VersionRef
from agokit.goals import GoalManager
from agokit.ledger import connect
from agokit.mediation import Denied
from agokit.organization import Organization
from agokit.planning import OrganizationManager
from agokit.quality import suite
from examples.add_echo import add_echo


def allow(*args):
    return Access.ALLOW


class PlanningTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.org = Organization.load(self.root)
        self.a = TaskRef("analysis", "1", "C1")
        self.b = TaskRef("analysis", "2", "C1")
        self.rule = VersionRef("criterion", "fit", "1")
        with connect(self.org) as db:
            db.create_project("test")
            p = OrganizationManager(db, allow)
            p.analyze(self.a, "check", "interview", [self.rule])
            p.confirm(self.a, "user", "approved")

    def test_partial(self):
        with connect(self.org) as db:
            p = OrganizationManager(db, allow)
            p.analyze(self.b, "check", "interview", [self.rule], previous=self.a)
            self.assertEqual(p.confirmation(self.b)["version"], "1")
            c = TaskRef("analysis", "3", "C1")
            p.analyze(c, "check", "new basis", [self.rule], previous=self.b)
            self.assertIsNone(p.confirmation(c))
            p.confirm(self.a, "user", "withdrawn", accepted=False)
            self.assertIsNone(p.confirmation(self.b))

    def test_reverse(self):
        with connect(self.org) as db:
            p = OrganizationManager(db, allow)
            role = VersionRef("role", "checker", "1")
            p.analyze(TaskRef("analysis", "1", "C2"), "other", "evidence", [role])
            for asset in (
                role,
                VersionRef("normal", "n", "1"),
                VersionRef("abnormal", "a", "1"),
                VersionRef("tool", "t", "1"),
                VersionRef("artifact", "out", "1"),
            ):
                p.link(self.a, "used", asset)
            db.open_session("test")
            db.create_job("work", 1, tasks=(self.a,))
            links = p.get_dependencies(self.rule)
            self.assertEqual({l["task"] for l in links}, {"C1"})
            self.assertEqual(len(links), 7)

    def test_reporting_assignment(self):
        with connect(self.org) as db:
            p = OrganizationManager(db, allow)
            p.department("top")
            p.department("sub", "top")
            with self.assertRaises(ValueError):
                p.department("top", "sub")
            p.report_to("checker", self.org.secretary)
            with self.assertRaises(ValueError):
                p.report_to(self.org.secretary, "checker")
            t = datetime.now(UTC)
            p.assign("test", self.a, "review", "checker", t, t + timedelta(hours=1))
            with self.assertRaises(OnHold):
                p.assign("test", self.a, "review", self.org.secretary, t, t + timedelta(hours=2))
            self.assertEqual(p.resolve("test", self.a, "review", t), "checker")
            with self.assertRaises(OnHold):
                p.resolve("test", self.a, "review", t, independent=True, contributors={"checker"})

    def test_goals(self):
        with connect(self.org) as db:
            g = GoalManager(db, allow)
            goal = g.plan(
                "test",
                "a",
                "b",
                "Q1",
                {"accuracy": ("min", 90)},
                [("accuracy", "max"), ("cost", "min")],
            )
            options = {
                "1": {"accuracy": 89},
                "2": {"accuracy": 91, "cost": 4},
                "3": {"accuracy": 91, "cost": 3},
            }
            self.assertEqual(g.evaluate(goal, "a", "forecast", options, "estimate")["winner"], "3")
            options["2"]["cost"] = 3
            self.assertEqual(g.evaluate(goal, "b", "actual", options, "test")["state"], "tie")
            del options["3"]["cost"]
            self.assertEqual(
                g.evaluate(goal, "b", "actual", options, "test")["state"], "incomplete"
            )

    def test_skill(self):
        run = self.run_cli("quality", "run", "demo")
        with connect(self.org) as db:
            s = SkillManager(db, allow)
            key = s.stage("review", {"demo": run["id"]})
            with self.assertRaises(ValueError):
                s.review(key, "checker", "ok")
            skill = self.root / "skills/review/SKILL.md"
            text = skill.read_text(encoding="utf8")
            skill.write_text(text + "change", encoding="utf8")
            with self.assertRaises(OnHold):
                s.review(key, self.org.secretary, "ok")
            skill.write_text(text, encoding="utf8")
            self.assertTrue(s.review(key, self.org.secretary, "ok"))

    def test_separate_candidate(self):
        root = self.root.parent / "stage"
        self.run_cli("init", str(root))
        add_echo(root)
        source = Organization.load(root)
        with chdir(root):
            run = self.run_cli("quality", "run", "demo")
        with connect(self.org) as db:
            args = ("review", {"demo": run["id"]})
            with self.assertRaises(Denied):
                SkillManager(db, lambda *args: Access.DENY, source=source).stage(
                    *args, actor="checker"
                )
            m = SkillManager(db, allow, source=source)
            key = m.stage(*args, actor="checker")
            self.assertTrue(m.review(key, self.org.secretary, "qa"))
            self.assertFalse(db.rows("SELECT * FROM quality_runs"))

    def test_views(self):
        with connect(self.org) as db:
            views = OrganizationManager(db, allow).views()
            self.assertEqual(views["agent_skills"]["checker"], ["review"])
            self.assertEqual(views["skill_tools"]["review"], [])

    def test_proposer(self):
        with (self.root / "tests/demo.yaml").open("a", encoding="utf8") as f:
            f.write("\nproposer: reviewer\n")
        self.assertEqual(suite(self.org, "demo", include_proposer=True)[-1], "reviewer")
