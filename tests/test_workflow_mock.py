"""The real standard library and the offline composer share all 25 definitions."""

import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from test_library import A, C, H, M, sequence, spec

from agokit.library import DEFINITIONS, WorkflowLibrary
from agokit.mock_operations import MockOperations
from agokit.workflow_parts import Fixture, checked, simulate

MEETING = {**M, "recorder": "lead"}
ARTIFACT = {"target": "mock", "sha256": "a" * 64}
REVIEW = {"author": "a", "reviewer": "b", "conditions": ["ok"], "artifact": "text"}
RETRO = {"period": "day", "meeting": MEETING}
CASES = {
    "sequence": (sequence(spec("consult", C)), "parts"),
    "distribute": ({"assignments": {"a": spec("consult", C)}}, "parts"),
    "approval": (A, "receipt"),
    "acceptance": (A, "receipt"),
    "handoff": (H, "delivery"),
    "consult": (C, "answer"),
    "meeting": (MEETING, "minutes"),
    "instruction": ({"recipient": "worker", "instruction": "go"}, "report"),
    "report": ({"recipient": "worker", "instruction": "1", "result": "yes"}, "report"),
    "review": (REVIEW, "review"),
    "quality": ({**REVIEW, "inspector": "c", "task": "write"}, "review"),
    "wait": ({"job": "one"}, "output"),
    "recover": ({"request": "one", "task": "check"}, "output"),
    "budget": ({"needs": {}}, "forecast"),
    "adjustment": (
        {"approver": "owner", "request": {"kind": "grant", "contract": "c"}},
        "adjustment",
    ),
    "funded": ({"needs": {}, "work": spec("consult", C)}, "settlement"),
    "machine": ({"machine": "m", "plan": "v", "agents": ["a"]}, "stages"),
    "deploy": ({"machines": {"m": ["a"]}, "plan": "v"}, "applied"),
    "bootstrap": ({"plan": "v"}, "deployment"),
    "retrospective": (RETRO, "proposal"),
    "change": ({"proposal": ARTIFACT, "approver": "owner"}, "applied"),
    "improve": ({"retrospective": RETRO, "approver": "owner"}, "evaluation"),
    "external_job": ({"job": "one", "task": "go"}, "launch"),
    "prepare_monitor": ({"tool": "log", "role": "a", "requirements": []}, "candidate"),
    "user_workflow": ({"name": "child", "team": "dev", "task": "go"}, "response"),
}
TEAM = SimpleNamespace(
    members=dict.fromkeys(["a", "b", "c", "lead", "worker", "expert", "owner"]), coordination={}
)


LOOP = """async def run(ctx, task):
    for i in range(3):
        text = await ctx.instruct('a',task,key='write')
        audit = await ctx.audit('a','b',text['response'],['ok'],key='review')
        if audit['branch']=='pass':
            break
    else:
        return 'held'
    await ctx.instruct('c','deliver',key='send')
    return 'done'
"""


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def trial(self, mode="custom", src=LOOP, **case):
        fn, lines = checked(src)
        return await simulate(fn, Fixture(TEAM, mode, case=case), lines)

    async def test_stage(self):
        src = """async def run(ctx, task):
    with ctx.stage("検収",job=1):
        return "done"
"""
        self.assertEqual((await self.trial("pass", src))["terminal"], "done")
        with self.assertRaises(ValueError):
            checked(src.replace('ctx.stage("検収",job=1)', "task"))

    async def test_loop(self):
        result = await self.trial("revise_then_pass")
        self.assertEqual(
            [s["branch"] for s in result["steps"] if s["step"] == "review"], ["revise", "pass"]
        )
        self.assertEqual(result["terminal"], "done")
        self.assertIsNone(result["matched"])
        result = await self.trial(
            "revise", expect={"counts": {"review": 3}, "forbid": ["send"], "terminal": "held"}
        )
        self.assertEqual(len(result["unvisited_lines"]), 1)
        self.assertTrue(result["matched"])
        with self.assertRaisesRegex(ValueError, "禁止"):
            await self.trial(expect={"forbid": ["send"]})

    async def test_independent_judgments(self):
        src = """async def run(ctx,task):
    for j in range(2):
        await ctx.audit('a','b',task,['ok'])
        await ctx.audit('a','c',task,['ok'])
    return task
"""
        trace = await self.trial("revise_then_pass", src)
        self.assertEqual(
            [s["branch"] for s in trace["steps"]], ["revise", "revise", "pass", "pass"]
        )

    async def test_resume_and_exception(self):
        result = await self.trial(
            outcomes={"review": ["revise", "pass"]},
            interrupt={"step": "review", "at": 2},
            expect={"order": ["write", "review", "write", "review", "send"], "terminal": "done"},
        )
        self.assertEqual(result["replayed"], 3)
        self.assertTrue(result["resumed"])
        await self.trial(
            outcomes={"review": ["error"]}, expect={"terminal": "exception", "forbid": ["send"]}
        )
        await self.trial(
            src="""async def run(ctx,task):
    try:
        await ctx.instruct('a',task,key='write')
    except ValueError:
        return 'handled'
    return 'unexpected'
""",
            outcomes={"write": ["error"]},
            expect={"terminal": "handled"},
        )
        for c in (
            {"interrupt": {"step": "none", "at": 1}},
            {"outcomes": {"missing": ["revise"]}},
            {"expect": {"other": 1}},
            {"expect": {"terminal": "wrong"}},
        ):
            with self.assertRaises(ValueError):
                await self.trial(**c)


class PartTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_definitions_match_real_runner(self):
        self.assertEqual(set(CASES), set(DEFINITIONS))
        with TemporaryDirectory() as tmp:
            for name, (data, field) in CASES.items():
                with self.subTest(name=name):
                    ctx = Fixture(TEAM, "pass")
                    ops = MockOperations(ctx.role, "pass", 1, set(), ctx.validate)
                    lib = WorkflowLibrary(
                        tmp,
                        actor=ctx.role,
                        authorize=lambda *_: True,
                        operations=ops.operations,
                        clock=ops.clock,
                    )
                    expected = await lib.run(name, name, data)
                    actual = await ctx.standard(name, name, data)
                    self.assertEqual(actual["state"], "completed", actual)
                    self.assertIn(field, actual)
                    self.assertEqual(actual, expected)
                    if name == "user_workflow":
                        self.assertEqual(ctx.children, {"child"})

    async def test_outputs(self):
        for mode in ("pass", "revise"):
            ctx = Fixture(TEAM, mode)
            files = ["out/資料.md", "out/検討 結果.txt"]
            replies = [
                await ctx.instruct("a", "go", outputs=files),
                await ctx.consult("expert", "ask", outputs=files),
                (await ctx.meeting("lead", ["a"], "topic", outputs=files))["minutes"],
                (await ctx.audit("a", "b", "text", ["ok"], outputs=files))["review"],
            ]
            for report in replies:
                self.assertGreater(report["session"], 0)
                self.assertEqual(report["outputs"], files if mode == "pass" else [])
                self.assertEqual(report["unreported_outputs"], [] if mode == "pass" else files)

    async def test_simple(self):
        ctx = Fixture(TEAM, "revise")
        self.assertEqual((await ctx.consult("expert", "ask"))["work_result"], "completed")
        self.assertEqual((await ctx.instruct("a", "go"))["actor"], "a")
        self.assertEqual(
            (await ctx.audit("a", "b", "text", ["ok"]))["review"]["checks"], {"ok": "fail"}
        )
        self.assertEqual((await ctx.meeting("lead", ["a"], "topic"))["minutes"]["text"], "mock")
        with self.assertRaises(ValueError):
            await ctx.standard("a", "approval", {})
