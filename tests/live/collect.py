"""One real ACP call per participant. Only the secretary decides who wins."""

import json
from random import SystemRandom


async def run(ctx, task):
    # Consume the one-off permit before sending anything, even if the first call fails.
    if ctx.project != "cards" or ctx.team.name != "cards" or ctx.role != "secretary":
        raise ValueError("検証用の案件・チーム・秘書が必要です")
    permit = ctx.workspace / ".collect-once"
    if not permit.is_file() or (ctx.workspace / "reports.json").exists():
        raise ValueError("実行許可なし、または収集済みです。新しい試験組織を用意してください")
    permit.rename(ctx.workspace / ".collect-started")
    reports = []
    for player, card in zip("ABC", SystemRandom().sample(range(1, 100), 3), strict=True):
        question = json.dumps({"宛先": player, "あなたのカード": card}, ensure_ascii=False)
        reply = await ctx.consult(player, question, timeout=120)
        if reply["state"] != "approval":
            raise ValueError(f"{player}: {reply['state']}")
        result = json.loads(reply["response"])
        if result != {"player": player, "value": card} or type(result["value"]) is not int:
            raise ValueError(f"{player}: 配札と報告が一致しません")
        reports.append({**result, "job": reply["job"]})
        ctx.note(f"{player} の報告を照合")
    content = json.dumps(reports, indent=2)
    with (ctx.workspace / "reports.json").open("x", encoding="utf-8") as out:
        out.write(content)
    ctx.note("3人のカード報告を受領", artifact="reports.json")
    return content
