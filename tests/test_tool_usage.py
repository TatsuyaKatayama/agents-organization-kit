import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agokit.tool_usage import Calls, report


def event(key, **fields):
    return SimpleNamespace(
        tool_call_id=key,
        **{"name": None, "kind": None, "status": None, "field_meta": None, **fields},
    )


class ToolTests(unittest.TestCase):
    def test_updates_and_absent_fields(self):
        calls = Calls()
        with patch("agokit.tool_usage.now", side_effect=["1", "2", "3", "4", "5", "6"]):
            calls.observe(event("a", name="mcp__kit__one"))
            calls.observe(event("a", kind="future_kind", status="completed"))
            calls.observe(event("a", status="completed"))
            calls.observe(event("b", name="mcp__kit__one", kind="other"))
            calls.observe(event("c", kind="read", name="cat secret/path", status="failed"))
            calls.observe(event("d", kind="edit"))
        calls.question(event("d"))
        calls.observe(event("d", kind="edit", status="completed"))
        a, b, c = calls.summary(True)
        self.assertEqual(
            (a["kind"], a["name"], a["last"], a["completed"]),
            ("future_kind", "mcp__kit__one", "3", 1),
        )
        self.assertEqual((b["kind"], b["cancelled"]), ("other", 1))
        self.assertEqual((c["kind"], c["name"], c["failed"]), ("read", None, 1))

    def test_legacy_and_nameless(self):
        calls = Calls()
        for key in ("read", "execute"):
            calls.observe(event(key, kind=key))
        old = calls.summary(False)[0]
        del old["kind"]
        data = report(
            [
                {"agent": "a", "deployment": "d", "role": None, "calls": c}
                for c in (None, [], [old], calls.summary(False), calls.summary(False))
            ],
            None,
        )
        self.assertEqual(data["turns_without_calls"], 2)
        self.assertEqual(
            [(x["kind"], x["unknown"]) for x in data["tools"]],
            [(None, 1), ("read", 2), ("execute", 2)],
        )
