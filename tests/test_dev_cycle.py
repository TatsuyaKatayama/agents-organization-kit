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
        self.plan = yaml.safe_load((folder / "dev-cycle.yaml").read_text(encoding="utf8"))
        self.enterContext(patch.object(cycle, "PLAN", self.plan))
        self.ctx = SimpleNamespace(
            job=8,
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
            return {"choice": choice, "sha256": "abc"}

        def gate(ctx, label, *args):
            events.append(label)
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
            ["dev-outline", "dev-outline-review"] * 2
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
        child = AsyncMock(return_value={"choice": "pass"})
        with (
            patch.object(cycle, "step", child),
            patch.object(cycle, "gate", return_value={"choice": "revise", "evidence": "fix"}),
            patch.object(cycle.cp, "park", side_effect=cycle.cp.Parked),
            self.assertRaises(cycle.cp.Parked),
        ):
            asyncio.run(cycle.run(self.ctx, "task"))
        self.assertEqual(child.await_count, 6)
        self.assertFalse(any("detail" in call.args[1] for call in child.await_args_list))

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
