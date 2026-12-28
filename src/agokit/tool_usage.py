"""Count only observed ACP calls, never command text, labels, input or output."""

import re
from datetime import UTC, datetime, timedelta

from .ledger import now


class Calls:
    def __init__(self):
        self.calls = {}
        self.questions = set()

    def question(self, call):
        key = getattr(call, "tool_call_id", None)
        self.questions.add(key)
        self.calls.pop(key, None)

    def observe(self, update):
        key = update.tool_call_id
        if key in self.questions:
            return
        row = self.calls.setdefault(key, {"name": None, "kind": None, "status": "unknown"})
        row["at"] = now()
        meta = (update.field_meta or {}).get("kiro")
        name = update.name or (meta.get("toolId") if isinstance(meta, dict) else None)
        for field, value in (("name", name), ("kind", update.kind)):
            if isinstance(value, str) and re.fullmatch(r"[\w.@:-]{1,120}", value):
                row[field] = value
        if update.status in ("completed", "failed", "cancelled"):
            row["status"] = update.status

    def summary(self, cancelled):
        groups = {}
        for row in self.calls.values():
            key = row["name"], row["kind"]
            item = groups.setdefault(
                key,
                {
                    "name": key[0],
                    "kind": key[1],
                    "last": row["at"],
                    "completed": 0,
                    "failed": 0,
                    "unknown": 0,
                    "cancelled": 0,
                },
            )
            item["last"] = max(item["last"], row["at"])
            state = row["status"]
            item["cancelled" if cancelled and state == "unknown" else state] += 1
        return list(groups.values())


def report(turns, days):
    if days is not None and not 1 <= days <= 36500:
        raise ValueError("days は1〜36500日で指定してください。")
    since = (datetime.now(UTC) - timedelta(days=days)).isoformat() if days else None
    groups = {}
    missing = 0
    for t in turns:
        if since and t["opened_at"] < since:
            continue
        if not t["calls"]:
            missing += 1
        for call in t["calls"] or []:
            key = (t["agent"], t["deployment"], t["role"], call["name"], call.get("kind"))
            row = groups.setdefault(
                key,
                {
                    "agent": key[0],
                    "deployment": key[1],
                    "role": key[2],
                    "name": key[3],
                    "kind": key[4],
                    "last": call["last"],
                    "count": 0,
                },
            )
            row["last"] = max(row["last"], call["last"])
            for status in ("completed", "failed", "cancelled", "unknown"):
                row[status] = row.get(status, 0) + call[status]
                row["count"] += call[status]
    return {"since": since, "turns_without_calls": missing, "tools": list(groups.values())}
