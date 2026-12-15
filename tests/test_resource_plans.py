from datetime import UTC, datetime, timedelta

from test_cli import OrganizationCase

from agokit.budgets import BudgetManager
from agokit.designs import PARAMETERS
from agokit.execution import Access, OnHold, TaskRef
from agokit.goals import GoalManager
from agokit.ledger import connect
from agokit.mediation import Denied
from agokit.organization import Organization
from agokit.planning import OrganizationManager


def allow(*_):
    return Access.ALLOW


class ResourcePlans(OrganizationCase):
    def setUp(self):
        super().setUp()
        self.org = Organization.load(self.root)
        self.ledger = self.enterContext(connect(self.org))
        self.b = BudgetManager(self.ledger, allow)
        self.p = OrganizationManager(self.ledger, allow)
        for project in ("a", "b"):
            self.ledger.create_project(project)
        self.t = datetime.now(UTC)
        self.end = self.t + timedelta(days=2)
        self.key = self.b.define(
            "default",
            "characters",
            self.t - timedelta(days=1),
            self.end,
            "owner",
            "test",
            hard=1000,
        )
        t = TaskRef("analysis", "1", "T")
        self.p.analyze(t, "demo", "basis", [])
        self.p.confirm(t, "user", "ok")

    def design(self, name, n, goal=None, quality=10):
        plan = {
            "reason": "forecast",
            "contracts": {
                "default": {
                    "allocation": {"characters": n},
                    "requests": {"worker": {"characters": n}},
                }
            },
            "metrics": {"quality": quality},
        }
        if goal:
            plan["goal"] = goal
        self.p.save_organization_design(
            name,
            "1",
            "analysis",
            "1",
            situation="org",
            parameters={k: {"choice": "yes", "reason": "test"} for k in PARAMETERS},
            roles={"worker": {"tasks": ["T"], "agent": self.org.secretary, "approver": True}},
            resources=plan,
        )
        return name, "1"

    def adopt(self, project, key):
        return self.p.adopt(project, *key, "admin", "allocation")

    def test_adoption_rechecks_shares(self):
        a = self.design("one", 600)
        b = self.design("two", 500)
        self.assertEqual(
            [p["state"] for p in self.p.compare_designs(a, b, project="b")["plans"]],
            ["ready", "ready"],
        )
        self.adopt("a", a)
        with self.assertRaises(Denied):
            self.adopt("b", b)
        self.b.reserve("1", "default", "a", {"characters": 300}, guaranteed={"characters"})
        self.assertEqual(self.b.balance(self.key)["free"], "400")
        self.b.settle("1", {"characters": 120}, "meter")
        self.adopt("a", a)
        self.assertEqual(self.b.balance(self.key)["free"], "400")
        self.assertEqual(self.b.balance(self.key)["allocated_remaining"]["a"], "480")
        with self.assertRaises(OnHold):
            self.b.reserve("2", "default", "a", {"characters": 500}, guaranteed={"characters"})
        self.adopt("a", b)
        self.adopt("b", b)
        self.assertEqual(self.b.balance(self.key)["free"], "0")

    def test_criteria_and_authority(self):
        goal = GoalManager(self.ledger, allow).plan(
            "a",
            "user",
            "user",
            "day",
            {"quality": ("min", 8)},
            [("characters", "min")],
            soft={"characters": ("max", 300)},
        )
        a = self.design("one", 400, goal)
        b = self.design("two", 100, goal, 1)
        c = self.design("three", 250, goal)
        r = self.p.compare_designs(a, b, c, project="a")
        self.assertEqual([v["state"] for v in r["plans"]], ["warning", "denied", "ready"])
        self.assertEqual(r["comparison"]["winner"], "2")
        with self.assertRaises(Denied):
            self.adopt("a", b)
        self.p.check = lambda actor, op, target: (
            Access.DENY if op == "budget_allocate" else Access.ALLOW
        )
        with self.assertRaises(Denied):
            self.adopt("a", a)
        self.assertFalse(self.p.adoption_history("a"))

    def test_windows(self):
        a = self.design("one", 300)
        b = self.design("two", 400)

        def report(t, windows):
            self.b.report_windows("default", t, self.end, windows, "actor", "trusted")

        report(self.t - timedelta(seconds=1), {"5h": (5, self.end), "week": (100, self.end)})
        self.assertEqual(self.p.compare_designs(a, b, project="a")["plans"][0]["state"], "hold")
        with self.assertRaises(OnHold):
            report(self.t, {"5h": (9, self.end)})
        with self.assertRaises(OnHold):
            self.adopt("a", a)
        report(self.t, {"5h": (6, self.end), "week": (20, self.end)})
        self.adopt("a", a)
        with self.assertRaises(OnHold):
            self.b.check_windows("default", self.end.isoformat())
