"""The proposing peer chooses whether to request advice. The secretary decides later."""

import json


async def run(ctx, task):
    async def consult(role, value, source=None):
        reply = await ctx.consult(role, str(value), source=source, timeout=15)
        if reply["state"] != "approval":
            raise ValueError("応答が完了していません")
        return reply["session"], json.loads(reply["response"])

    source, draft = await consult(ctx.role, task)
    if type(draft["value"]) is not int or draft["consult"] not in (None, "codex"):
        raise ValueError("起案内容が不正です")
    if draft["consult"] is None:
        return str(draft["value"])
    _, advice = await consult(draft["consult"], draft["value"])
    if type(advice) is not int:
        raise ValueError("修正意見が不正です")
    _, revised = await consult(ctx.role, advice, source)
    if type(revised) is not int:
        raise ValueError("修正案が不正です")
    return str(revised)
