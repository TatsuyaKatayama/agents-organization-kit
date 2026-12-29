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
