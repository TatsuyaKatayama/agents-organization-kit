"""Cards are absent from the input. Route only information received over ACP."""

import json


async def run(ctx, task):
    players = json.loads(task)["players"]
    mode = ctx.team.name
    ballots = []

    async def ask(role, **message):
        reply = await ctx.consult(role, json.dumps(message), timeout=10)
        if reply["state"] != "approval":
            raise ValueError(f"{role} declined")
        return json.loads(reply["response"])

    async def assign(role, **work):
        result = await ctx.run("unit", json.dumps(work), role=role)
        return json.loads(result["response"])

    reports = []
    if mode == "bottomup":
        for p in players:
            entry = await assign(p, step="nominate", to=p, message={"op": "offer"})
            reports.append(entry["report"])
    elif mode == "peer":
        # The baton contains only the current two best reports.
        for sender, receiver in zip(players, players[1:] + players[:1], strict=True):
            packet = await assign(
                sender, step="pass", to=receiver, message={"op": "relay", "reports": reports}
            )
            reports = packet["reports"]
    elif mode == "hierarchy":
        for members in (players[:2], players[2:]):
            reports.extend(await assign(members[0], step="group", members=members))
    else:
        for p in players:
            answer = await ask(p, op="read")
            if answer["report"]["player"] != p:
                raise ValueError("invalid sender")
            reports.append(answer["report"])

    if mode == "procedure":
        (ctx.workspace / "reports.json").write_text(json.dumps(reports), encoding="utf-8")
        selected = await assign("clerk", step="sort")
    elif mode in ("output", "qualified", "delegated"):
        selected = (await ask("clerk", op="rank", reports=reports))["selected"]
    else:
        ordered = sorted(reports, key=lambda item: (-item["value"], item["player"]))
        selected = [item["player"] for item in ordered[:2]]

    if len(set(selected)) != 2 or not set(selected).issubset(players):
        raise ValueError("two distinct players required")
    if mode in ("council", "delegated"):
        for voter in players if mode == "council" else ["clerk"]:
            ballot = await ask(
                voter,
                op="ballot" if mode == "council" else "review",
                reports=reports,
                selected=selected,
            )
            if ballot["voter"] != voter or not isinstance(ballot["accept"], bool):
                raise ValueError("invalid ballot")
            ballots.append(ballot)
    result = {"selected": selected, "ballots": ballots}
    content = json.dumps(result)
    (ctx.workspace / "selection.json").write_text(content, encoding="utf-8")
    ctx.note("選抜結果を提出", artifact="selection.json")
    return content
