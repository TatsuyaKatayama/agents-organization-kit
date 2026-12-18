import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import yaml

from operations.development.workflows import cycle_template as cycle


class CycleTest(unittest.TestCase):
    def setUp(self):
        folder = Path(cycle.__file__).parent
        self.enterContext(patch.object(cycle.cp, "recall", return_value=None))
        self.enterContext(patch.object(cycle.cp, "remember"))
        self.enterContext(patch.object(cycle, "validate_audit"))
        self.plan = yaml.safe_load((folder / "dev-cycle.yaml").read_text(encoding="utf8"))
        self.enterContext(patch.object(cycle, "PLAN", self.plan))
        self.ctx = SimpleNamespace(
            job=8,
            cursor={},
            execution=SimpleNamespace(root_job_id=8),
            role="coordinator",
            team=SimpleNamespace(name="development"),
            route=SimpleNamespace(task=SimpleNamespace(task_id="scope")),
        )
        self.enterContext(patch.object(cycle, "route_for"))

    def test_order_and_rework(self):
        events = []
        choices = iter(["revise", "pass", "pass", "revise", "pass"])

        async def child(ctx, name, *args):
            events.append(name)
            choice = next(choices) if name.endswith(("review", "audit")) else "submit"
            return {"choice": choice, "sha256": "abc", "body": "data"}

        def gate(ctx, label, *args):
            events.append(label)
            if label == "reuse":
                return {"choice": "gap", "entry": "cli", "proof": "test", "reason": "missing"}
            return {"choice": "approve", "push": "sha", "integrate": "merge", "learn": "review"}

        def handoff(*args):
            events.append("handoff")
            return [], "evidence"

        with (
            patch.object(cycle, "step", child),
            patch.object(cycle, "gate", gate),
            patch.object(cycle, "handoff", handoff),
        ):
            asyncio.run(cycle.run(self.ctx, "task"))
        self.assertEqual(
            events,
            ["reuse"]
            + ["dev-outline", "dev-outline-review"] * 2
            + [
                "owner-gate",
                "dev-detail",
                "dev-detail-review",
                "dev-split",
                "handoff",
                "dev-audit",
                "handoff",
                "dev-audit",
                "finish",
            ],
        )

    def test_stop_on_owner_rework(self):
        child = AsyncMock(return_value={"choice": "pass", "body": "data"})
        with (
            patch.object(cycle, "step", child),
            patch.object(
                cycle,
                "gate",
                side_effect=lambda ctx, label, *a: (
                    {"choice": "gap", "entry": "e", "proof": "p", "reason": "r"}
                    if label == "reuse"
                    else {"choice": "revise", "evidence": "fix"}
                ),
            ),
            patch.object(cycle.cp, "park", side_effect=cycle.cp.Parked),
            self.assertRaises(cycle.cp.Parked),
        ):
            asyncio.run(cycle.run(self.ctx, "task"))
        self.assertEqual(child.await_count, 6)
        self.assertFalse(any("detail" in call.args[1] for call in child.await_args_list))

    def test_reuse_without_design(self):
        with (
            patch.object(
                cycle,
                "gate",
                side_effect=[
                    {"choice": choice, "entry": "cli", "proof": "tested", "reason": "r"}
                    for choice in ("existing", "combine")
                ],
            ),
            patch.object(cycle, "design") as design,
        ):
            result = asyncio.run(cycle.run(self.ctx, "A-01 B-02"))
            design.assert_not_called()
            self.assertIn("combine", result)

    def test_reject_other_role(self):
        self.ctx.role = "architect"
        with self.assertRaises(ValueError):
            asyncio.run(cycle.run(self.ctx, "task"))

    def test_gate_rejects_stale_approval(self):
        from unittest.mock import MagicMock

        ctx = MagicMock()
        ctx.cursor = {}
        ctx.job = 8
        ctx.execution.request_id = "workflow-8"
        valid = {"choice": "approve", "sha256": "current", "evidence": "owner message"}
        replies = [
            {**valid, "sha256": "old"},
            {**valid, "evidence": " "},
            {**valid, "choice": "pass"},
            valid,
        ]
        with (
            patch.object(cycle, "connect"),
            patch.object(cycle, "JobManager") as mgr,
            patch.object(cycle, "ask_local", side_effect=replies) as read,
        ):
            result = cycle.gate(
                ctx,
                "owner-gate",
                {"sha256": "current"},
                ["sha256", "evidence"],
                ["approve", "revise"],
            )
        self.assertEqual(result, valid)
        self.assertEqual(read.call_count, 4)
        self.assertEqual(
            [c.kwargs["action"] for c in mgr.return_value.transition.call_args_list],
            ["wait", "resolve"],
        )
        ctx.note.assert_called_once()

    def test_unknown_stops_before_design(self):
        with (
            patch.object(cycle, "connect"),
            patch.object(cycle, "JobManager"),
            patch.object(cycle, "ask_local", return_value={"choice": "unknown"}),
            patch.object(cycle.cp, "recall", return_value=None),
            patch.object(cycle.cp, "save"),
            patch.object(cycle.cp, "transition") as state,
            patch.object(cycle, "design") as design,
            self.assertRaises(cycle.cp.Parked),
        ):
            self.ctx.org = SimpleNamespace(secretary="secretary")
            asyncio.run(cycle.run(self.ctx, "A-01"))
        design.assert_not_called()
        self.assertEqual(state.call_args.args[2], "suspend")

    def test_terminal_closed_keeps_wait(self):
        from unittest.mock import MagicMock

        ctx = MagicMock(cursor={}, job=8)
        with (
            patch.object(cycle, "connect"),
            patch.object(cycle, "JobManager") as jobs,
            patch.object(cycle, "ask_local", side_effect=EOFError),
            patch.object(cycle.cp, "save") as save,
            patch.object(cycle.cp, "transition") as state,
            self.assertRaises(cycle.cp.Parked),
        ):
            cycle.gate(ctx, "owner-gate", {"sha256": "current"}, ["evidence"], ["approve"])
        self.assertEqual(
            [c.kwargs["action"] for c in jobs.return_value.transition.call_args_list], ["wait"]
        )
        self.assertEqual(state.call_args.args[2], "suspend")
        self.assertEqual(
            save.call_args.args[2]["id"], jobs.return_value.transition.call_args.kwargs["target"]
        )


class AuditTest(unittest.TestCase):
    task = "| ROUTE-05 | first |\n| ROUTE-08 | second |"

    def setUp(self):
        self.good = "；".join(k + "|OK" for k in cycle.scopes(self.task))
        self.bad = self.good.replace("05|OK", "05|NG") + "；F1|高|ROUTE-05|根拠|修正"

    def test_coverage(self):
        self.assertEqual(cycle.scopes(self.task), ("ROUTE-05", "ROUTE-08", *cycle.AXES))
        cycle.validate_audit(self.task, {"choice": "pass", "body": self.good})
        cycle.validate_audit(self.task, {"choice": "revise", "body": self.bad})
        for body in [
            self.bad,
            self.good.split("；", 1)[1],
            self.good + "；要求|OK",
            self.good.replace("05|OK", "05|未確認"),
            self.good.replace("05|OK", "05|対象外|理由"),
        ]:
            with self.subTest(body=body), self.assertRaises(ValueError):
                cycle.validate_audit(self.task, {"choice": "pass", "body": body})

    def test_recheck(self):
        prior = ("前版", self.bad)
        prompt = cycle.review_prompt(self.task, prior, "新版")
        for value in ("-前版", "+新版", self.bad):
            self.assertIn(value, prompt)
        with self.assertRaises(ValueError):
            cycle.validate_audit(self.task, {"choice": "pass", "body": self.good}, prior)
        cycle.validate_audit(
            self.task, {"choice": "pass", "body": self.good + "；解消|F1|確認"}, prior
        )
        cycle.validate_audit(
            self.task, {"choice": "revise", "body": self.bad + "；継続|F1|未修正"}, prior
        )

    def test_missing_coverage_goes_back_to_reviewer(self):
        ctx = SimpleNamespace(cursor={})
        replies = AsyncMock(
            side_effect=[
                {"choice": "pass", "body": "要求|OK"},
                {"choice": "pass", "body": self.good},
            ]
        )
        with patch.object(cycle, "step", replies), patch.object(cycle, "PLAN", {"max_rounds": 3}):
            answer = asyncio.run(
                cycle.inspect_submission(ctx, "dev-outline-review", self.task, [], "初稿", None)
            )
        self.assertEqual(answer["body"], self.good)
        self.assertEqual(
            [item.args[1] for item in replies.await_args_list], ["dev-outline-review"] * 2
        )
        self.assertIn("不足", replies.await_args_list[1].args[2])

    def test_exclusion_cannot_replace_mandatory_target(self):
        task = self.task + "\n参考 ROUTE-10"
        supplemental = "；ROUTE-10変更適用|対象外|別件"
        cycle.validate_audit(task, {"choice": "pass", "body": self.good + supplemental})
        with self.assertRaises(ValueError):
            cycle.validate_audit(
                task,
                {
                    "choice": "pass",
                    "body": self.good.replace("ROUTE-05|OK", "ROUTE-05|対象外|別件") + supplemental,
                },
            )
