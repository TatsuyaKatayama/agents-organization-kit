"""Offline checks for the manual runner. No runtime, token or network required."""

import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from live import check, collect


class LiveGuardTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.ctx = SimpleNamespace(
            project="cards",
            team=SimpleNamespace(name="cards"),
            role="secretary",
            workspace=self.work,
            consult=AsyncMock(),
            note=lambda *a, **kw: None,
        )

    def test_actions_cannot_start_collection(self):
        with (
            patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}),
            self.assertRaisesRegex(ValueError, "GitHub Actions"),
        ):
            check.collect(None)

    def test_one_shot_permit_consumed_even_on_bad_reply(self):
        with self.assertRaisesRegex(ValueError, "実行許可なし"):
            asyncio.run(collect.run(self.ctx, ""))
        self.ctx.consult.assert_not_awaited()
        (self.work / ".collect-once").touch()
        self.ctx.consult.return_value = {
            "state": "approval",
            "response": '{"player":"B","value":7}',
        }
        with self.assertRaisesRegex(ValueError, "配札"):
            asyncio.run(collect.run(self.ctx, ""))
        with self.assertRaisesRegex(ValueError, "実行許可なし"):
            asyncio.run(collect.run(self.ctx, ""))
        self.ctx.consult.assert_awaited_once()
        self.assertFalse((self.work / "reports.json").exists())

    def test_only_the_addressed_card_is_sent_once(self):
        def respond(player, question, timeout):
            data = json.loads(question)
            self.assertEqual(set(data), {"宛先", "あなたのカード"})
            self.assertEqual(data["宛先"], player)
            return {
                "state": "approval",
                "job": ord(player),
                "response": json.dumps({"player": player, "value": data["あなたのカード"]}),
            }

        (self.work / ".collect-once").touch()
        self.ctx.consult.side_effect = respond
        results = json.loads(asyncio.run(collect.run(self.ctx, "")))
        self.assertEqual([r["player"] for r in results], list("ABC"))
        self.assertEqual(len({r["value"] for r in results}), 3)
        self.assertEqual(self.ctx.consult.await_count, 3)
        self.assertFalse((self.work / "selection.json").exists())
