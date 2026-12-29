import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory

from test_cli import OrganizationCase

from agokit.budgets import BudgetManager
from agokit.execution import Access
from agokit.ledger import connect
from agokit.library import WorkflowLibrary
from agokit.library_adapters import budget_operations
from agokit.organization import Organization


def spec(name, inputs, **kw):
    return {"name": name, "version": "1", "inputs": inputs} | kw


def sequence(*steps):
    return {"steps": list(steps)}


A = {"target": "A/v2", "sha256": "a" * 64, "approver": "owner"}
H = dict(**A, recipient="worker", stage="build")
C = {"role": "expert", "question": "why?"}
M = {"members": ["a", "b", "c"], "chair": "lead", "organizer": "secretary", "topic": "policy"}


def expected(test, result, sends):
    test.assertEqual(
        (
            result["state"],
            result["branch"],
            result["receipt"]["evidence"],
            result["instruction"]["target"],
            sends,
        ),
        ("completed", "approve", "ref2", "A/v2", 1),
    )


class LibraryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ops = {}
        self.deny = set()
        self.calls = []
        self.now = 0
        self.folder = self.enterContext(TemporaryDirectory())
        self.events = [
            {
                "id": "next",
                "issuer": "boss",
                "version": 1,
                "action": "proceed",
                "stage": "build",
                "target": A["target"],
                "sha256": A["sha256"],
            }
        ]
        self.choice = "approve"
        self.override = {}
        self.ops.update(
            decision=lambda p: dict(
                dict(p, actor=p["approver"], choice=self.choice, evidence="ref2", reason="why"),
                **self.override,
            ),
            instructions=lambda p: {"entries": self.events},
            deliver=lambda p: {"ref": "sent"},
            consult=lambda p: {"job": 1, "response": "answer"},
            opinion=lambda p: {"text": p["role"]},
            proposal=lambda p: {"text": "idea" + p["role"]},
            chair=lambda p: {"conclusion": "ok", "reason": "r"},
            minutes=lambda p: {"ref": "record"},
        )

    def lib(self):
        def operation(op):
            async def fn(p, key):
                self.calls.append((op, p, key))
                value = self.ops[op](p)
                return await value if asyncio.iscoroutine(value) else value

            return fn

        return WorkflowLibrary(
            self.folder,
            actor="secretary",
            authorize=lambda a, o, d: o not in self.deny,
            operations={o: operation(o) for o in self.ops},
            clock=lambda: self.now,
        )

    def count(self, o):
        return sum(op == o for op, _, _ in self.calls)

    async def test_fixed_expectation(self):
        for i, route in enumerate(("single", "nested", "resume")):
            self.calls = []
            name, data = (
                ("handoff", H)
                if not i
                else ("sequence", sequence(spec("approval", A), spec("handoff", H, receive=True)))
            )
            if i == 2:
                self.choice = "pending"
                self.assertEqual((await self.lib().run(route, name, data))["state"], "held")
                self.choice = "approve"
            result = await self.lib().run(route, name, data)
            self.assertEqual(result, await self.lib().run(route, name, data))
            item = result.get("output", result)
            expected(self, item, self.count("deliver"))
            for wrong, n in [
                (dict(item, branch="reject"), 1),
                (item, 2),
                (dict(item, receipt={"evidence": ""}), 1),
            ]:
                with self.assertRaises(AssertionError):
                    expected(self, wrong, n)

    async def test_handoff_holds(self):
        for key in ("actor", "target", "sha256", "evidence", "purpose"):
            self.override = {key: ""}
            self.assertEqual((await self.lib().run("h", "handoff", H))["state"], "held")
        self.override = {}
        self.deny.add("decide")
        self.assertEqual((await self.lib().run("h", "handoff", H))["state"], "held")
        self.deny.clear()
        self.events.append(dict(self.events[0], id="pause", action="stop"))
        self.assertEqual((await self.lib().run("h", "handoff", H))["state"], "held")
        self.events.append(dict(self.events[-1], action="revoke", version=2))
        self.deny.add("revoke")
        self.assertEqual((await self.lib().run("h", "handoff", H))["state"], "held")
        self.assertEqual(self.count("deliver"), 0)
        self.deny.clear()
        expected(self, await self.lib().run("h", "handoff", H), self.count("deliver"))
        self.assertEqual(
            (await self.lib().run("h", "handoff", dict(H, stage="other")))["state"], "held"
        )

    async def test_revision_version(self):
        self.choice = "revise"
        old = await self.lib().run("old", "handoff", dict(H, target="A/v1"))
        self.assertEqual(old["branch"], "revise")
        self.choice = "approve"
        for v in ("2", None):
            bad = sequence(spec("handoff", H, version=v))
            self.assertEqual((await self.lib().run("bad", "sequence", bad))["state"], "held")
        self.assertEqual(self.count("deliver"), 0)
        expected(self, await self.lib().run("new", "handoff", H), self.count("deliver"))

    async def test_meeting(self):
        r = await self.lib().run("m", "sequence", sequence(spec("consult", C), spec("meeting", M)))
        self.assertEqual(r["output"]["branch"], "report")
        self.assertEqual(
            [self.count(o) for o in ("consult", "opinion", "proposal", "minutes", "decision")],
            [1, 3, 3, 1, 0],
        )
        for op, p, _ in self.calls:
            if op == "proposal":
                self.assertEqual(p["opinions"], {"a": "a", "b": "b", "c": "c"})
        self.assertEqual(len(r["output"]["record"]["proposals"]), 3)

    async def test_cancel(self):
        state = "running"
        self.ops.update(
            status=lambda p: {"job": "j", "status": state, "after": 9}, stop=lambda p: {}
        )
        lib = self.lib()
        r = await lib.run("w", "sequence", sequence(spec("wait", {"job": "j"})))
        self.assertEqual(r["due"], 9)
        self.deny.add("cancel")
        self.assertEqual((await lib.cancel("w"))["state"], "held")
        self.assertFalse(self.count("stop"))
        self.deny.clear()
        self.assertEqual((await lib.cancel("w"))["state"], "cancel_requested")
        state = "stopped"
        self.assertEqual((await lib.cancel("w"))["state"], "cancelled")
        self.assertEqual(self.count("stop"), 1)

    async def test_wait_fanout(self):
        self.ops["status"] = lambda p: {
            "job": p["job"],
            "status": "finished" if self.now else "running",
            "after": 3,
        }
        data = {"assignments": {"a": spec("consult", C), "b": spec("wait", {"job": "b"})}}

        async def sleep(sec):
            self.now += sec

        result = await self.lib().until_ready("d", "distribute", data, sleep=sleep)
        self.assertEqual(result["state"], "completed")
        self.assertEqual((self.count("consult"), self.count("status"), self.now), (1, 2, 3))

    async def test_recovery(self):
        self.ops.update(
            lookup=lambda p: dict(p, status="absent", evidence="log"), retry=lambda p: 1 / 0
        )
        lib = self.lib()
        data = {"request": "1", "task": "task"}
        for _ in range(2):
            self.assertEqual((await lib.run("r", "recover", data))["state"], "unknown")
        self.assertEqual(self.count("retry"), 1)
        lib.reconcile("r", "retry", evidence="not sent", result=None)
        self.ops["retry"] = lambda p: {"ref": "ok"}
        self.assertEqual((await lib.run("r", "recover", data))["state"], "completed")
        self.assertEqual(self.count("retry"), 2)
        self.assertEqual(lib.history("r")[-1]["state"], "completed")

    async def test_concurrency(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def work(p):
            started.set()
            await release.wait()
            return {}

        self.ops["consult"] = work
        task = asyncio.create_task(self.lib().run("x", "consult", C))
        await asyncio.wait_for(started.wait(), 2)
        self.assertEqual((await self.lib().run("x", "consult", C))["state"], "held")
        release.set()
        await task
        self.assertEqual(self.count("consult"), 1)

    async def test_quality(self):
        self.ops.update(
            create=lambda p: {
                "target": "doc",
                "sha256": ("b" if p["feedback"] else "a") * 64,
                "diff": "fix",
                "impact": "api",
            },
            review=lambda p: {
                "checks": {"api": "pass" if "diff" in p else "fail"},
                "disposition": {"api": "fixed"},
            },
        )
        d = {
            "task": "build",
            "author": "a",
            "reviewer": "b",
            "inspector": "c",
            "conditions": ["api"],
        }
        r = await self.lib().run("q", "quality", d)
        self.assertEqual(r["branch"], "revise")
        self.assertEqual(self.count("create"), 1)
        r = await self.lib().run(
            "next", "quality", dict(d, previous=r["review"], artifact=r["artifact"])
        )
        self.assertEqual(r["receipt"]["purpose"], "acceptance")
        self.assertEqual(r["artifact"]["sha256"], "b" * 64)
        self.assertEqual(self.count("review"), 2)
        self.ops["review"] = lambda p: {}
        self.assertEqual((await self.lib().run("q2", "quality", d))["reason"], "format")

    async def test_deployment(self):
        both = asyncio.Event()

        async def diagnose(p):
            if self.count("diagnose") == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 2)
            return {"status": "ok"}

        for op in ("base", "connect", "definitions", "individual", "repair", "test"):
            self.ops[op] = lambda p: {"status": "ok"}
        self.ops.update(
            common=lambda p: {"status": "ok"},
            diagnose=diagnose,
            apply=lambda p: p,
        )
        data = {"machines": {"one": ["a", "b"], "two": ["c"]}, "plan": "p"}
        r = await self.lib().run("deploy", "deploy", data)
        self.assertEqual(r["state"], "completed")
        self.assertEqual(
            [op for op, p, _ in self.calls if p.get("machine") == "one"],
            [
                "diagnose",
                "base",
                "connect",
                "definitions",
                "common",
                "individual",
                "individual",
                "test",
            ],
        )
        self.assertEqual(self.count("apply"), 1)
        self.ops["common"] = lambda p: {"status": "failed", "recoverable": True}
        self.assertEqual((await self.lib().run("failure", "deploy", data))["state"], "failed")
        self.assertEqual(self.count("repair"), 0)
        self.ops["common"] = lambda p: {"status": "unknown"}
        self.assertEqual((await self.lib().run("unknown", "deploy", data))["state"], "unknown")
        self.assertEqual(self.count("apply"), 1)

    async def test_improve(self):
        self.ops.update(
            actuals=lambda p: {"ref": "logs"},
            draft=lambda p: A,
            change=lambda p: p["proposal"],
            measure=lambda p: {},
        )
        d = {"retrospective": {"period": "1", "meeting": M}, "approver": "boss"}
        self.assertEqual((await self.lib().run("i", "improve", d))["state"], "held")
        self.ops["measure"] = lambda p: {"ref": "stats"}
        self.assertEqual((await self.lib().run("i", "improve", d))["state"], "completed")
        self.assertEqual(self.count("change"), 1)

    async def test_file_contract(self):
        from agokit.library_adapters import submission_hint

        self.ops["consult"] = lambda p: {"response": "提出: a.txt"}
        request = {**C, "inputs": ["src.md"], "outputs": [{"path": "a.txt", "target_chars": 100}]}
        reply = await self.lib().run("files", "consult", request)
        self.assertEqual(reply["answer"]["unreported_outputs"], [])
        hint = submission_hint("consult", self.calls[0][1])
        self.assertIn("src.md", hint)
        self.assertIn("100", hint)
        self.assertNotIn("全文", hint)
        for i, data in enumerate(
            [
                {"inputs": ["../bad"]},
                {"outputs": [{"path": "x", "target_chars": 0}]},
                {"outputs": [{"path": "x", "target_bytes": 1, "target_chars": 5}]},
            ]
        ):
            r = await self.lib().run(f"invalid{i}", "consult", {**C, **data})
            self.assertEqual(r["state"], "held")
        self.assertEqual(len(self.calls), 1)

    async def test_submitted_paths(self):
        self.ops["consult"] = lambda p: {"response": "提出: result.md\n提出: ../other.md"}
        r = await self.lib().run("paths", "consult", {**C, "outputs": ["result.md", "b.md"]})
        self.assertEqual(r["answer"]["outputs"], [])
        self.assertEqual(r["answer"]["uncollected_outputs"], ["result.md", "b.md"])
        self.assertEqual(r["answer"]["unreported_outputs"], ["b.md"])
        for i, files in enumerate([["../bad"], ["/tmp/a"], ["C:/a"], ["a", "a"], ["a\nb"]]):
            result = await self.lib().run("bad" + str(i), "meeting", {**M, "outputs": files})
            self.assertEqual(result["state"], "held")
        self.assertEqual(len(self.calls), 1)

    async def test_report(self):
        self.ops.update(
            issue=lambda p: {"ref": "i"},
            report_status=lambda p: dict(p, actor=p["recipient"], ref="r"),
            report=lambda p: p,
        )
        d = {"instruction": "i", "recipient": "x", "result": "done"}
        r = await self.lib().run(
            "s", "sequence", sequence(spec("instruction", d), spec("report", d))
        )
        self.assertEqual(r["output"]["report"]["result"], "done")

    async def test_transfer_and_bootstrap(self):
        from unittest.mock import Mock

        from agokit.library_adapters import bootstrap_operation

        plan = Mock()
        plan.run.return_value = {"applied": True}
        self.ops["transfer"] = lambda p: p["request"]
        request = {
            "contract": "shared",
            "source": "a",
            "destination": "b",
            "amount": "2",
            "unit": "cpu",
            "kind": "transfer",
        }
        lib = self.lib()
        result = await lib.run("t", "adjustment", {"request": request, "approver": "boss"})
        self.assertEqual(result["adjustment"], request)
        lib.operations["bootstrap"] = bootstrap_operation(plan, "v1")
        self.assertEqual((await lib.run("b", "bootstrap", {"plan": "v2"}))["state"], "held")
        plan.run.assert_not_called()
        self.assertEqual((await lib.run("c", "bootstrap", {"plan": "v1"}))["state"], "completed")
        plan.run.assert_called_once_with("v1")

    async def test_preflight_and_cached_evidence(self):
        data = sequence(spec("consult", C), spec("wait", {}, version="0"))
        self.assertEqual((await self.lib().run("pre", "sequence", data))["state"], "held")
        self.assertFalse(self.calls)
        data = sequence(spec("approval", A), spec("handoff", H, receive=True))
        self.deny.add("receive")
        self.assertEqual((await self.lib().run("s", "sequence", data))["state"], "held")
        self.deny.clear()
        self.override = {"evidence": "replacement"}
        self.assertEqual((await self.lib().run("s", "sequence", data))["state"], "held")
        self.assertFalse(self.count("deliver"))

    async def test_conflicting_orders(self):
        self.events.append(dict(self.events[0], action="stop"))
        self.assertEqual((await self.lib().run("orders", "handoff", H))["state"], "held")
        self.assertFalse(self.count("deliver"))

    async def test_unknown_reconcile_completed(self):
        self.ops["consult"] = lambda p: 1 / 0
        lib = self.lib()
        r = await lib.run("ask", "consult", C)
        lib.reconcile(
            "ask", r["step"], evidence="transcript", result={"job": 123, "response": "ok"}
        )
        self.assertEqual((await lib.run("ask", "consult", C))["answer"]["job"], 123)
        self.assertEqual(self.count("consult"), 1)

    async def test_independent_stop_resume(self):
        self.events.extend(
            [
                dict(self.events[0], id="gate", action="await_approval", approver="owner"),
                dict(self.events[0], id="other", action="await_approval", approver="other"),
            ]
        )
        self.choice = "pending"
        d = sequence(spec("approval", A), spec("handoff", H, receive=True))

        async def resume():
            return await self.lib().run("p", "sequence", d)

        self.assertEqual((await resume())["state"], "held")
        self.events.append(dict(self.events[0], id="stop", action="stop"))
        self.choice = "approve"
        self.assertEqual((await resume())["state"], "held")
        for i in ("other", "stop"):
            self.assertEqual((await resume())["state"], "held")
            self.assertEqual(self.count("deliver"), 0)
            self.events.append(dict(self.events[0], id=i, action="revoke", version=2))
        expected(self, (await resume())["output"], self.count("deliver"))
        self.choice = "revise"
        self.assertEqual((await self.lib().run("new", "sequence", d))["branch"], "revise")
        self.assertEqual(self.count("deliver"), 1)

    async def test_release_and_incomplete_status(self):
        from unittest.mock import patch

        self.ops["status"] = lambda p: dict(p, status="running")
        lib = self.lib()
        data = {"job": "x"}
        self.assertEqual((await lib.run("w", "wait", data))["state"], "held")
        with patch("agokit.library.RELEASE", "changed"):
            changed = await lib.run("w", "wait", data)
            self.assertEqual(changed, {"state": "held", "reason": "実行主体・入力・定義版の不一致"})
        self.assertEqual(self.count("status"), 1)
        self.ops["diagnose"] = lambda p: {"status": "pending"}
        lib = self.lib()
        result = await lib.run("m", "machine", {"plan": "p", "machine": "a", "agents": ["b"]})
        self.assertEqual(result["state"], "unknown")
        lib.reconcile("m", "diagnose", evidence="log", result={"status": "failed"})
        self.assertEqual(
            (await lib.run("m", "machine", {"plan": "p", "machine": "a", "agents": ["b"]}))[
                "state"
            ],
            "failed",
        )

    async def test_cancel_funded_wait(self):
        state = "running"
        self.ops.update(
            reserve=lambda p: p,
            usage=lambda p: {"actual": {"cpu": 2}, "source": "meter"},
            settle=lambda p: p,
            status=lambda p: dict(p, status=state, after=10),
            stop=lambda p: {},
        )
        lib = self.lib()
        data = {"needs": {"cpu": 5}, "work": spec("wait", {"job": "j"})}
        self.assertEqual((await lib.run("f", "funded", data))["state"], "held")
        self.assertEqual((await lib.cancel("f"))["state"], "cancel_requested")
        self.assertFalse(self.count("settle"))
        state = "stopped"
        for _ in range(2):
            result = await self.lib().cancel("f")
            self.assertEqual(result["state"], "cancelled")
            self.assertEqual(result["partial"]["settlement"]["actual"], {"cpu": 2})
        self.assertEqual([self.count(op) for op in ("reserve", "stop", "settle")], [1, 1, 1])


class BudgetTests(OrganizationCase):
    def test_boundaries(self):
        org = Organization.load(self.root)

        def allow(*args):
            return Access.ALLOW

        now = datetime.now(UTC)
        with connect(org) as db:
            db.create_project("test")
            policy = BudgetManager(db, allow).define(
                "shared",
                "cpu",
                now - timedelta(days=1),
                now + timedelta(days=1),
                "owner",
                "plan",
                soft=10,
                normal=15,
                hard=20,
            )
        ops = budget_operations(org, allow, "shared", "test", ("cpu",), (policy,))
        sent = []

        async def dispatch(p, k):
            sent.append(k)
            return {"response": "ok"}

        async def meter(p, k):
            return {"actual": {"cpu": 1}, "source": "meter"}

        async def decision(p, k):
            return dict(p, actor="boss", choice="approve", evidence="ref")

        ops.update(consult=dispatch, usage=meter, decision=decision)
        lib = WorkflowLibrary(
            self.root / "runs", actor="secretary", authorize=lambda *args: True, operations=ops
        )
        for n, state in [(16, "held"), (21, "failed"), (11, "completed")]:
            d = {"needs": {"cpu": n}, "work": spec("consult", C)}
            r = asyncio.run(lib.run(str(n), "funded", d))
            self.assertEqual(r["state"], state, r)
            self.assertEqual(len(sent), int(n == 11))
        self.assertTrue(r["reservation"]["warnings"])
        req = {
            "contract": "shared",
            "kind": "grant",
            "policy": policy,
            "total": "20",
            "expires": (now + timedelta(hours=2)).isoformat(),
        }
        grant = asyncio.run(lib.run("grant", "adjustment", {"request": req, "approver": "boss"}))
        self.assertEqual(grant["state"], "completed", grant)
        self.assertEqual(
            asyncio.run(lib.run("16", "funded", dict(d, needs={"cpu": 16})))["state"], "completed"
        )

    def test_transfer(self):
        org = Organization.load(self.root)

        def allow(*args):
            return Access.ALLOW

        now = datetime.now(UTC)
        with connect(org) as db:
            for name in ("a", "b"):
                db.create_project(name)
            policy = BudgetManager(db, allow).define(
                "shared",
                "cpu",
                now - timedelta(days=1),
                now + timedelta(days=1),
                "owner",
                "plan",
                soft=10,
                normal=15,
                hard=20,
            )
            db.db.executemany(
                "INSERT INTO allocations VALUES(?,?,?,NULL)",
                [("a", policy, "9"), ("b", policy, "4")],
            )
        ops = budget_operations(org, allow, "shared", "a", ("cpu",), (policy,))

        async def decision(p, k):
            return dict(p, actor="boss", choice="approve", evidence="ref")

        ops["decision"] = decision
        lib = WorkflowLibrary(
            self.root / "runs", actor="secretary", authorize=lambda *args: True, operations=ops
        )
        req = {
            "kind": "transfer",
            "contract": "shared",
            "policy": policy,
            "source": "a",
            "destination": "b",
            "amount": "2",
            "unit": "cpu",
            "before": {"a": ["9", None], "b": ["4", None]},
        }
        data = {"request": req, "approver": "boss"}
        result = asyncio.run(lib.run("move", "adjustment", data))
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(asyncio.run(lib.run("again", "adjustment", data))["state"], "held")
        with connect(org) as db:
            self.assertEqual(
                BudgetManager(db, allow).balance(policy)["allocated_remaining"],
                {"a": "7", "b": "6"},
            )
