"""Single-role reference for a fixed inlet velocity of 10."""

import json


async def run(ctx, task):
    record = json.loads(task)
    return "OK" if record["proposed"] == 10 and record["reported"] == 10 else "NG"
