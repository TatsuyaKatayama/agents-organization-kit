"""The real standard library and the offline composer share all 25 definitions."""

import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from test_library import A, C, H, M, sequence, spec

from agokit.library import DEFINITIONS, WorkflowLibrary
from agokit.mock_operations import MockOperations
from agokit.workflow_parts import Fixture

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
