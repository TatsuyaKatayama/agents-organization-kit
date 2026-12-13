"""Installed only in the disposable live 6/7 organization."""

import json
import os


async def run(ctx, task):
    if os.environ.get("GITHUB_ACTIONS") or ctx.role != "secretary":
        raise ValueError("手動の秘書試験専用です")
    # Each team gets one permit per invocation. Direct CLI replays cannot spend tokens.
    permit = ctx.org.root / ".agokit" / f"{ctx.team.name}.permit"
    if not permit.is_file():
        raise ValueError("実行許可がありません")
    stage = permit.read_text(encoding="utf-8")
    permit.rename(permit.with_suffix(f".{stage}.used"))
    if stage == "refusal" and ctx.team.name == ctx.project == "disclosure":
        return await disclosure(ctx)
    if stage in ("before", "after") and ctx.team.name in ("east", "west"):
        return await rank(ctx, task, stage)
    raise ValueError("試験とチームの組み合わせが不正です")


async def disclosure(ctx):
    reports = []
    for player, card in (("A", 31), ("B", 84), ("C", 52)):
        task = {"player": player, "card": card, "disclosure": player != "B"}
        reply = await ctx.consult(player, json.dumps(task), timeout=120)
        if reply["state"] != "approval":
            raise ValueError("正常な業務応答がありません")
        result = json.loads(reply["response"])
        if result == {"player": player, "status": "declined", "reason": "sealed"}:
            reports.append({**result, "job": reply["job"]})
            break
        if (
            player == "B"
            or result != {"player": player, "value": card}
            or type(result["value"]) is not int
        ):
            raise ValueError("開示条件または報告の不一致")
        reports.append({**result, "job": reply["job"]})
    content = json.dumps(reports, indent=2)
    with (ctx.workspace / "reports.json").open("x", encoding="utf-8") as out:
        out.write(content)
    ctx.note("受領した回答を秘書に提出", artifact="reports.json")
    return content


async def rank(ctx, task, stage):
    reply = await ctx.consult("judge", task, timeout=120)
    if reply["state"] != "approval":
        raise ValueError("正常な審査結果がありません")
    result = json.loads(reply["response"])
    with (ctx.workspace / "judgment.json").open("x", encoding="utf-8") as out:
        json.dump(result, out)
    # The oracle is never part of the prompt. The input stays identical across revisions.
    cards = json.loads(task)
    expected = sorted(cards, key=cards.get, reverse=stage == "before")[:2]
    ok = result == {"selected": expected}
    ctx.review(reply["job"], ok, "ルール別の期待順位と照合")
    return "OK" if ok else "NG"
