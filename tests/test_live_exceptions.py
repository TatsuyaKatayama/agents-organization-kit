"""Offline regression tests for 6/7. No real deployments are launched."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from live import exception_workflow as flow
from live import exceptions as runner


def answer(job, **fields):
    return {"state": "approval", "job": job, "response": json.dumps(fields)}


class ExceptionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / ".agokit").mkdir()
        self.ctx = SimpleNamespace(
            org=SimpleNamespace(root=root),
            workspace=root,
            consult=AsyncMock(),
            note=Mock(),
            review=Mock(),
            role="secretary",
            project="disclosure",
            team=SimpleNamespace(name="disclosure"),
        )

    def test_decline_stops_instead_of_asking_next_or_selecting(self):
        self.ctx.consult.side_effect = [
            answer(2, player="A", value=31),
            answer(3, player="B", status="declined", reason="sealed"),
        ]
        response = json.loads(asyncio.run(flow.disclosure(self.ctx)))
        self.assertEqual([call.args[0] for call in self.ctx.consult.await_args_list], ["A", "B"])
        self.assertNotIn("value", response[1])
        self.assertFalse((self.ctx.workspace / "selection.json").exists())
        self.ctx.review.assert_not_called()

    def test_leaked_value_is_not_a_valid_refusal(self):
        self.ctx.consult.side_effect = [
            answer(2, player="A", value=31),
            answer(3, player="B", status="declined", reason="sealed", value=84),
        ]
        with self.assertRaisesRegex(ValueError, "開示条件"):
            asyncio.run(flow.disclosure(self.ctx))
        self.assertEqual(self.ctx.consult.await_count, 2)
        self.assertFalse((self.ctx.workspace / "reports.json").exists())

    def test_protocol_failure_is_not_a_business_refusal(self):
        self.ctx.consult.return_value = {"state": "failed", "stop_reason": "refusal"}
        with self.assertRaisesRegex(ValueError, "業務応答"):
            asyncio.run(flow.disclosure(self.ctx))
        self.assertFalse((self.ctx.workspace / "reports.json").exists())

    def test_wrong_ranking_after_update_is_rejected(self):
        self.ctx.consult.return_value = answer(2, selected=["C", "A"])
        self.assertEqual(asyncio.run(flow.rank(self.ctx, runner.DEAL, "after")), "NG")
        self.assertEqual(self.ctx.review.call_args.args[:2], (2, False))
        self.ctx.consult.assert_awaited_once_with("judge", runner.DEAL, timeout=120)

    def test_ci_cannot_issue_or_consume_permits(self):
        env = SimpleNamespace(environ={"GITHUB_ACTIONS": "true"})
        with (
            patch.object(runner, "os", env),
            self.assertRaisesRegex(ValueError, "GitHub Actions"),
            runner.permits(self.ctx.org, "after", runner.TEAMS),
        ):
            self.fail("issued a live permit")
        with patch.object(flow, "os", env), self.assertRaisesRegex(ValueError, "手動"):
            asyncio.run(flow.run(self.ctx, runner.DEAL))
        self.ctx.consult.assert_not_awaited()

    def test_failed_run_cannot_be_replayed(self):
        local = SimpleNamespace(environ={})
        self.ctx.consult.side_effect = TimeoutError()
        with patch.object(runner, "os", local), patch.object(flow, "os", local):
            with (
                self.assertRaises(TimeoutError),
                runner.permits(self.ctx.org, "refusal", ["disclosure"]),
            ):
                asyncio.run(flow.run(self.ctx, ""))
            with self.assertRaisesRegex(ValueError, "実行許可"):
                asyncio.run(flow.run(self.ctx, ""))
            with (
                self.assertRaises(FileExistsError),
                runner.permits(self.ctx.org, "refusal", ["disclosure"]),
            ):
                self.fail("issued a duplicate permit")
        self.ctx.consult.assert_awaited_once()
