"""Run one assigned role's part of a card workflow."""

import json


async def run(ctx, task):
    work = json.loads(task)
    if work["step"] == "sort":
        result = ctx.tool("sort-two")
        if not result["ok"]:
            raise ValueError("sort failed")
        return result["output"]
    if work["step"] == "group":
        records = []
        for participant in work["members"]:
            result = await ctx.consult(participant, json.dumps({"op": "read"}))
            if result["state"] != "approval":
                raise ValueError(f"{participant} did not respond")
            record = json.loads(result["response"])["report"]
            if record["player"] != participant:
                raise ValueError("wrong participant")
            records.append(record)
        # Returning just the winner would drop a runner-up in the same group.
        ordered = sorted(records, key=lambda item: (-item["value"], item["player"]))
        return json.dumps(ordered[:2])
    result = await ctx.consult(work["to"], json.dumps(work["message"]))
    if result["state"] != "approval":
        raise ValueError(f"{work['to']} did not respond")
    reply = json.loads(result["response"])
    if work["step"] == "nominate" and (
        reply["kind"] != "offer" or reply["report"]["player"] != ctx.role
    ):
        raise ValueError("invalid nomination")
    return result["response"]
