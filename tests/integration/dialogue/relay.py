"""Relay the last verified number only. Each participant keeps its own history."""

import re


async def run(ctx, task):
    sessions = {}
    value = task
    for role in ("codex", "kas", "codex", "kas"):
        reply = await ctx.consult(role, value, source=sessions.get(role), timeout=15)
        if reply["state"] != "approval":
            raise ValueError(f"{role} が応答を完了しませんでした")
        value = reply["response"].strip()
        if not re.fullmatch(r"[0-9]{1,6}", value):
            raise ValueError(f"{role} の応答が整数ではありません")
        sessions[role] = reply["session"]
    return value
