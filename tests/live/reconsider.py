"""Resume only the changed participant. No deal, report or summary in the prompt."""

import json
import os

from agokit.coordination import allow
from agokit.dispatch import ask


async def run(ctx, task):
    if os.environ.get("GITHUB_ACTIONS") or (ctx.project, ctx.team.name, ctx.role) != (
        "cards",
        "cards",
        "A",
    ):
        raise ValueError("検証用の現場起案だけを許可します")
    permit = ctx.workspace / ".change-once"
    if not permit.is_file() or (ctx.workspace / "change.json").exists():
        raise ValueError("実行許可なし、または変更済みです")
    started = permit.rename(ctx.workspace / ".change-started")
    request = json.loads(started.read_text(encoding="utf-8"))
    player = request["player"]
    allow(ctx.team, "consult", ctx.role, player)
    # Context.consult does not expose source. Use the same dispatch path with the prior session.
    reply = await ask(
        ctx.org,
        ctx.team.members[player],
        ctx.project,
        "あなたの直前のカードを50増やします。変更前と変更後を共有スキルに従って報告してください。",
        parent=ctx.job,
        source=request["source"],
        timeout=120,
    )
    if reply["state"] != "approval" or reply["mode"] not in ("load", "resume"):
        raise ValueError("変更対象のセッションを復元できません")
    result = json.loads(reply["response"])
    if (
        result.get("player") != player
        or type(result.get("previous")) is not int
        or type(result.get("value")) is not int
        or set(result) != {"player", "previous", "value"}
    ):
        raise ValueError("変更報告の形式が不正です")
    content = json.dumps({**result, "job": reply["job"]}, indent=2)
    with (ctx.workspace / "change.json").open("x", encoding="utf-8") as out:
        out.write(content)
    ctx.note("カード変更の報告を受領", artifact="change.json")
    return content
