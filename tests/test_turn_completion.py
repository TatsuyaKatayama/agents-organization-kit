import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

from acp.schema import AgentMessageChunk, TextContentBlock
from live.check import successful_reads

from agokit.dispatch import ActivityClient, _turn_process


def add(client, text, key=None, phase=None):
    client.receive_text(
        AgentMessageChunk(
            sessionUpdate="agent_message_chunk",
            messageId=key,
            content=TextContentBlock(type="text", text=text),
            _meta={"jetbrains": {"air": {"phase": phase}}},
        )
    )


class TurnCompletionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = ActivityClient(None, 1, 1)

    def test_messages(self):
        c = self.client
        add(c, "progress", "p")
        add(c, "a", "f")
        add(c, "b", "f")
        c.select_answer()
        self.assertEqual("".join(c.chunks), "ab")
        self.assertEqual(c.meter.received, 10)

    def test_explicit(self):
        c = self.client
        add(c, "final", "f", "final_answer")
        add(c, "!", "f")
        add(c, "progress", "p", "commentary")
        add(c, "later", "x")
        c.select_answer()
        self.assertEqual("".join(c.chunks), "final!")

    def test_no_id(self):
        add(self.client, "a")
        add(self.client, "b")
        self.client.select_answer()
        self.assertEqual("".join(self.client.chunks), "ab")

    async def test_boundary_without_a_reply(self):
        c = self.client
        c.external_id = "example"
        c.attempted = True
        from acp.schema import ToolCallStart

        tool = ToolCallStart(sessionUpdate="tool_call", toolCallId="1", title="read")
        with patch.object(c, "record"):
            add(c, "progress")
            await c.session_update("other", tool)
            self.assertEqual(c.tool_count, 0)
            await c.session_update("example", tool)
        c.select_answer()
        self.assertEqual(c.chunks, [])
        self.assertEqual(c.selection["method"], "missing")
        self.assertEqual(c.progress, ["progress"])

    def test_explicit_phase_wins_over_boundary(self):
        c = self.client
        add(c, "answer", "a", "final_answer")
        c.tool_count += 1
        add(c, "update")
        c.select_answer()
        self.assertEqual(c.chunks, ["answer"])
        self.assertEqual(c.progress, ["update"])

    def test_id_takes_priority_over_unlabelled_message(self):
        c = self.client
        add(c, "first", "p")
        c.tool_count += 1
        add(c, "answer", "f")
        add(c, "note")
        c.select_answer()
        self.assertEqual(c.chunks, ["answer"])
        self.assertEqual(c.selection["method"], "message_id")
        self.assertEqual(c.progress, ["first", "note"])

    async def test_status_update_does_not_break_text(self):
        from acp.schema import ToolCallProgress

        c = self.client
        c.external_id = "example"
        c.attempted = True
        c.tool_count = 1
        add(c, "a")
        with patch.object(c, "record"):
            await c.session_update(
                "example",
                ToolCallProgress(
                    sessionUpdate="tool_call_update", toolCallId="1", status="completed"
                ),
            )
        add(c, "b")
        c.select_answer()
        self.assertEqual(c.chunks, ["a", "b"])

    def test_progress_only(self):
        add(self.client, "wait", None, "commentary")
        self.client.select_answer()
        self.assertFalse(self.client.chunks)

    def test_overflow(self):
        self.client.meter.limit = 3
        add(self.client, "abc", "p")
        add(self.client, "x", "f")
        self.client.select_answer()
        self.assertFalse(self.client.chunks)
        self.assertTrue(self.client.meter.overflow.is_set())

    async def test_probe_resets_between_prompts(self):
        from agokit.probes import ProbeClient

        client = ProbeClient(None, None, None)

        async def prompt(c, conn, text, org, event):
            self.assertTrue(c.attempted)
            if text == "first":
                add(c, "note")
                c.tool_count += 1
            add(c, text)
            return SimpleNamespace(stop_reason="end_turn")

        with patch("agokit.dispatch.bounded_prompt", prompt):
            await client.prompt(None, "first", None, "a")
            self.assertEqual(client.progress, ["note"])
            await client.prompt(None, "second", None, "b")
            self.assertEqual(client.chunks, ["second"])
            self.assertEqual(client.progress, [])
            self.assertEqual(client.selection["tool_calls"], 0)

    async def test_cleanup(self):
        for code, error, warning in [
            (0, ProcessLookupError, None),
            (None, ProcessLookupError, "ProcessLookupError"),
            (0, OSError, "OSError"),
        ]:

            @asynccontextmanager
            async def spawn(client, code=code, error=error):
                yield "reply", SimpleNamespace(returncode=code)
                raise error()

            c = ActivityClient(None, 1, 1)
            with patch("agokit.dispatch.spawn_agent_process", spawn):
                async with _turn_process(c) as result:
                    self.assertEqual(result, "reply")
                self.assertEqual(c.usage.get("shutdown_warning"), warning)
                with self.assertRaises(ProcessLookupError):
                    async with _turn_process(c):
                        raise ProcessLookupError()

    def test_read_only(self):
        one = {"kind": "read", "completed": 1, "failed": 0, "unknown": 0, "cancelled": 0}
        self.assertTrue(successful_reads([one]))
        self.assertFalse(successful_reads([]))
        for extra in (
            {"kind": "edit"},
            {"kind": "execute"},
            {"unknown": 1},
            {"failed": 1},
            {"cancelled": 1},
        ):
            self.assertFalse(successful_reads([one, one | extra]))
