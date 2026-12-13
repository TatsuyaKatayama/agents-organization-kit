"""Offline checks for the manual runner. No runtime, token or network required."""

import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from live import check, collect, reconsider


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
        # Simulate a local invocation only for these workflows with fake ACP clients.
        self.enterContext(patch.object(collect, "os", SimpleNamespace(environ={})))
        self.enterContext(patch.object(reconsider, "os", SimpleNamespace(environ={})))

    def test_actions_cannot_start_collection(self):
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            for run in (check.collect, check.change):
                with self.subTest(run=run), self.assertRaisesRegex(ValueError, "GitHub Actions"):
                    run(None)

    def test_follow_proposers_order(self):
        self.ctx.role = "A"

        def respond(player, question, timeout):
            data = json.loads(question)
            self.assertEqual(data["宛先"], player)
            result = {"player": player, "value": data["あなたのカード"]}
            if player == "A":
                self.assertIn("起案", data["依頼"])
                result["consult"] = ["C", "B"]
            else:
                self.assertEqual(set(data), {"宛先", "あなたのカード"})
            return {"state": "approval", "job": ord(player), "response": json.dumps(result)}

        self.ctx.consult.side_effect = respond
        (self.work / ".collect-once").touch()
        asyncio.run(collect.run(self.ctx, ""))
        self.assertEqual([c.args[0] for c in self.ctx.consult.await_args_list], list("ACB"))

    def test_invalid_plan_stops_after_proposal(self):
        self.ctx.role = "A"
        self.ctx.consult.return_value = {
            "state": "approval",
            "response": '{"player":"A","value":23,"consult":["B","B"]}',
        }
        (self.work / ".collect-once").touch()
        with self.assertRaisesRegex(ValueError, "相談順"):
            asyncio.run(collect.run(self.ctx, ""))
        self.ctx.consult.assert_awaited_once()

    def test_resume_only_one_role_once_without_old_card(self):
        self.ctx.role = "A"
        self.ctx.org = None
        self.ctx.job = 6
        self.ctx.team.members = {"B": "B"}
        self.ctx.team.coordination = {"consult": {"A": ["B"]}}
        (self.work / ".change-once").write_text('{"player":"B","source":4}', encoding="utf-8")
        with patch.object(reconsider, "ask", new_callable=AsyncMock) as ask:
            ask.return_value = {
                "mode": "resume",
                "state": "approval",
                "job": 7,
                "response": '{"player":"B","previous":18,"value":68}',
            }
            asyncio.run(reconsider.run(self.ctx, ""))
            with self.assertRaisesRegex(ValueError, "実行許可なし"):
                asyncio.run(reconsider.run(self.ctx, ""))
            ask.assert_awaited_once()
            self.assertEqual(ask.await_args.args[1:3], ("B", "cards"))
            self.assertEqual(ask.await_args.kwargs["source"], 4)
            self.assertEqual(ask.await_args.kwargs["parent"], 6)
            self.assertNotIn("handoff", ask.await_args.kwargs)
            question = ask.await_args.args[3]
            self.assertIn("50", question)
            self.assertNotIn("18", question)
            self.assertNotIn("68", question)

    def test_new_session_is_not_a_resume(self):
        prior = {"agent": "B", "id": 4, "external_id": "previous"}
        current = {"mode": "resume", "source": 4, "root": 4, "external_id": "new"}
        with patch.object(check, "check_call"), self.assertRaisesRegex(ValueError, "復元"):
            check.check_resume(None, None, self.work, {"A": 27, "B": 18, "C": 31}, [prior], current)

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
