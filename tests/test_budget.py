from datetime import UTC, datetime, timedelta

from test_cli import OrganizationCase

from agokit.budgets import BudgetManager
from agokit.execution import Access, OnHold, VersionRef
from agokit.goals import GoalManager
from agokit.ledger import connect
from agokit.mediation import Denied
from agokit.organization import Organization
from agokit.resources import ResourceManager


def allow(*args):
    return Access.ALLOW


class BudgetCase(OrganizationCase):
    def setUp(self):
        super().setUp()
        self.org = Organization.load(self.root)
        self.db = self.enterContext(connect(self.org))
        self.db.create_project("test")
        self.b = ResourceManager(self.db).budgets(allow)
        self.t = datetime.now(UTC)
        self.g = GoalManager(self.db, allow)

    def define(self, unit="cpu", **kw):
        return self.b.define(
            "shared",
            unit,
            self.t - timedelta(days=1),
            self.t + timedelta(days=1),
            "a",
            "plan",
            **kw,
        )

    def reserve(self, key, n):
        return self.b.reserve(key, "shared", "test", {"cpu": n}, guaranteed={"cpu"})

    def test_uncertain_advisory_consumption(self):
        self.db.create_project("other")
        for contract in ("unconfigured", "shared"):
            if contract == "shared":
                policy = self.define(soft=10)
            self.b.reserve(contract, contract, "test", {"cpu": 1})
            self.b.unknown(contract)
            result = self.b.reserve(contract + "next", contract, "other", {"cpu": 1})
            self.assertEqual(result["warnings"][0]["reason"], "unreconciled")
            self.assertEqual(self.b.event(contract)["state"], "unknown")
            with self.assertRaises(Denied):
                self.b.reserve(contract, contract, "test", {"cpu": 1})
        self.assertFalse(self.b.balance(policy)["frozen"])

    def test_strength_and_grant(self):
        p = self.define(soft=80, normal=100, hard=120)
        self.assertFalse(self.reserve("a", 80)["warnings"])
        self.assertEqual(self.reserve("b", 20)["warnings"][0]["excess"], "20")
        with self.assertRaises(OnHold):
            self.reserve("c", 5)
        grant = self.b.approve(p, 120, self.t + timedelta(hours=1), "owner", "yes")
        with self.assertRaises(Denied):
            self.reserve("c", 21)
        self.reserve("c", 20)
        self.b.revoke(grant, "owner", "change")
        self.b.settle("c", {"cpu": 5}, "meter")
        with self.assertRaises(OnHold):
            self.reserve("d", 1)
        self.assertEqual(self.b.balance(p)["used"], "5")

    def test_same_contract_two_windows(self):
        p = self.define(hard=100)
        self.b.assign_team("test", "review", "owner", "assign")
        self.define(scope="team", subject="review", hard=80)
        self.b.define(
            "shared",
            "cpu",
            self.t - timedelta(hours=1),
            self.t + timedelta(hours=4),
            "owner",
            "short",
            hard=60,
        )
        with self.assertRaises(Denied):
            self.reserve("x", 61)
        self.assertEqual(self.b.balance(p)["reserved"], "0")
        self.reserve("x", 60)
        with self.assertRaises(Denied):
            self.reserve("x", 1)
        self.b.unknown("x")
        with self.assertRaises(OnHold):
            self.reserve("y", 0)
        self.b.reconcile("x", {"cpu": 40}, "admin", "stopped")
        self.reserve("y", 20)
        self.assertEqual(self.b.balance(p)["remaining"], "40")

    def test_measurement_and_duplicate(self):
        p = self.define("credit", soft="0.3")
        for i, value in enumerate(["0.1", "0.2"]):
            self.b.reserve(str(i), "shared", "test", {"credit": 0})
            for _ in range(2):
                self.b.settle(str(i), {"credit": value}, "KAS")
        self.assertEqual(self.b.balance(p)["used"], "0.3")
        with self.assertRaises(OnHold):
            self.b.settle("1", {"credit": "0.15"}, "KAS")
        with self.assertRaises(Denied):
            BudgetManager(self.db, lambda *_: Access.DENY).assign_team("test", "dev", "admin", "no")

    def test_incapable_and_breach(self):
        p = self.define(hard=80)
        with self.assertRaises(OnHold):
            self.b.reserve("a", "shared", "test", {"cpu": 1})
        self.reserve("a", 1)
        self.assertEqual(self.b.settle("a", {"cpu": 3}, "meter")["state"], "breach")
        self.assertTrue(self.b.balance(p)["frozen"])
        self.b.reconcile("a", {"cpu": 3}, "user", "audit")
        self.assertEqual(self.b.balance(p)["remaining"], "77")
        self.assertFalse(self.b.balance(p)["frozen"])
        for n in [True, -1, "NaN", float("inf")]:
            with self.assertRaises(ValueError):
                self.reserve("bad", n)

    def test_soft_and_weighted(self):
        g = self.g
        opts = {"A": {"q": 100, "cpu": 92}, "B": {"q": 90, "cpu": 80}, "C": {"q": 1, "cpu": 0}}
        key = g.plan(
            "test",
            "a",
            "b",
            "month",
            {"q": ("min", 80)},
            [],
            soft={"cpu": ("max", 80)},
            weighted={"q": (0, 100, 1)},
            penalties={"cpu": 0.01},
        )

        def score():
            return g.evaluate(key, "a", "forecast", opts, "estimate")

        self.assertEqual(score()["winner"], "B")
        self.assertEqual(score()["deviations"]["A"]["cpu"], 12)
        opts["A"]["cpu"] = 90
        self.assertEqual(score()["state"], "tie")
        del opts["B"]["cpu"]
        self.assertEqual(score()["state"], "incomplete")
        with self.assertRaises(ValueError):
            g.plan("test", "a", "b", "month", {}, [("q", "max")], weighted={"q": (0, 1, 1)})

    def test_observation(self):
        key = self.g.plan("test", "a", "b", "day", {}, [], soft={"cpu": ("max", 5)})
        p = self.define(soft=5)
        self.reserve("one", 10)
        self.b.settle("one", {"cpu": 8}, "test")
        ref = VersionRef("artifact", "x", "v1")
        o = self.g.record_result(key, "a", {"X": {}}, "test", ref, consumption={"X": ["one"]})
        r = self.g.record_evaluation(o, "b", "review")
        self.assertEqual(r["state"], "feasible")
        self.assertEqual(r["deviations"]["X"], {"cpu": 3})
        self.assertEqual(self.b.balance(p)["used"], "8")
        with self.assertRaises(ValueError):
            self.b.totals("test", ["one", "one"])


class ConcurrentBudget(OrganizationCase):
    def test_concurrent_reservations(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        org = Organization.load(self.root)
        t = datetime.now(UTC)
        with connect(org) as ledger:
            BudgetManager(ledger, allow).define(
                "shared",
                "cpu",
                t - timedelta(days=1),
                t + timedelta(days=1),
                "admin",
                "test",
                hard=100,
            )
        barrier = Barrier(2)

        def start(key):
            barrier.wait(timeout=10)
            with connect(org) as ledger:
                try:
                    BudgetManager(ledger).reserve(
                        key, "shared", key, {"cpu": 60}, guaranteed={"cpu"}
                    )
                except Denied:
                    return False
                return True

        with ThreadPoolExecutor(2) as workers:
            self.assertEqual(sorted(workers.map(start, ("a", "b"))), [False, True])
        with connect(org) as ledger:
            self.assertEqual(BudgetManager(ledger).balance(1)["remaining"], "40")
