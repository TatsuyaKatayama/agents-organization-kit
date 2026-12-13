"""One real ACP call per participant. Only the secretary decides who wins."""

import json
import os
from random import SystemRandom


async def run(ctx, task):
    # Consume the one-off permit before sending anything, even if the first call fails.
    if os.environ.get("GITHUB_ACTIONS"):
        raise ValueError("GitHub Actions では実行できません")
    if ctx.project != "cards" or ctx.team.name != "cards" or ctx.role not in ("secretary", "A"):
        raise ValueError("検証用の案件・チーム・起案者が必要です")
    permit = ctx.workspace / ".collect-once"
    if not permit.is_file() or (ctx.workspace / "reports.json").exists():
        raise ValueError("実行許可なし、または収集済みです。新しい試験組織を用意してください")
    permit.rename(ctx.workspace / ".collect-started")
    reports = []
    bottom_up = ctx.role == "A"
    deck = SystemRandom().sample(range(10, 50) if bottom_up else range(1, 100), 3)
    hands = dict(zip("ABC", deck, strict=True))
    order = ["A"] if bottom_up else list("ABC")
    while order:
        player = order.pop(0)
        card = hands[player]
        task_data = {"宛先": player, "あなたのカード": card}
        if bottom_up and player == "A":
            task_data["依頼"] = "上位2名の選抜を起案し、他の担当者BとCへの相談順を決めてください。"
        question = json.dumps(task_data, ensure_ascii=False)
        reply = await ctx.consult(player, question, timeout=120)
        if reply["state"] != "approval":
            raise ValueError(f"{player}: {reply['state']}")
        result = json.loads(reply["response"])
        expected = {"player": player, "value": card}
        if bottom_up and player == "A":
            plan = result["consult"]
            if plan not in (["B", "C"], ["C", "B"]):
                raise ValueError("起案者の相談順が不正です")
            expected["consult"] = plan
            order.extend(plan)
        if result != expected or type(result["value"]) is not int:
            raise ValueError(f"{player}: 配札と報告が一致しません")
        reports.append({**result, "job": reply["job"]})
        ctx.note(f"{player} の報告を照合")
    content = json.dumps(reports, indent=2)
    with (ctx.workspace / "reports.json").open("x", encoding="utf-8") as out:
        out.write(content)
    ctx.note("3人のカード報告を受領", artifact="reports.json")
    return content
