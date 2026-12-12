"""Local stdio ACP peer. Its only private input is its own hand."""

import json
import sys
import uuid
from pathlib import Path


def send(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)


def rank(reports, skills):
    order = skills["comparison"].split("tie-break: ")[-1].strip()
    if order not in ("ascending", "descending"):
        raise ValueError("invalid tie-break")
    by_id = sorted(reports, key=lambda r: r["player"], reverse=order == "descending")
    return sorted(by_id, key=lambda r: r["value"], reverse=True)[:2]


def respond(player, hand, task, skills):
    op = task["op"]
    if "card-protocol" not in skills:
        raise ValueError("missing protocol")
    if hand.get("fault") == "refuse":
        return None
    if hand.get("fault") == "exit":
        raise SystemExit(2)
    if op == "propose":
        return {"proposer": player, "proposal": "select-two"}
    if op in ("read", "offer", "relay"):
        own = {"player": player, "value": hand["value"]}
        if op == "relay":
            return {"reports": rank([*task["reports"], own], skills)}
        return {"report": own, "kind": op}
    if op in ("rank", "ballot", "review"):
        if "comparison" not in skills:
            raise ValueError("missing comparison")
        reports = task["reports"]
        best = [r["player"] for r in rank(reports, skills)]
        if op == "rank":
            return {"selected": best}
        return {"voter": player, "accept": best == task["selected"], "recommend": best}
    raise ValueError("unknown operation")


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    player = sys.argv[1]
    if not player.isalnum():
        raise ValueError("invalid player")
    private = Path(".hands") / player
    hand = json.loads((private / "card.json").read_text(encoding="utf-8"))
    sid = None
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request["method"]
        params = request.get("params", {})
        if method == "initialize":
            result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
        elif method in ("session/new", "session/load"):
            if Path(params["cwd"]) != Path.cwd():
                raise ValueError("workspace mismatch")
            if method == "session/new":
                sid = uuid.uuid4().hex
                skills = None
            else:
                sid = uuid.UUID(params["sessionId"]).hex
                skills = json.loads((private / sid).read_text(encoding="utf-8"))
            result = {"sessionId": sid} if method == "session/new" else {}
        elif method == "session/prompt" and sid and params["sessionId"] == sid:
            text = params["prompt"][0]["text"]
            if skills is None:
                header, text = text.rsplit("# 今回の依頼\n", 1)
                skills = {}
                for section in header.split("\n# 共有スキル ")[1:]:
                    name, body = section.split("\n", 1)
                    skills[name] = body.strip()
                (private / sid).write_text(json.dumps(skills), encoding="utf-8")
            reply = respond(player, hand, json.loads(text), skills)
            if reply is not None:
                update = {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": json.dumps(reply)},
                }
                send(method="session/update", params={"sessionId": sid, "update": update})
            result = {"stopReason": "end_turn" if reply is not None else "refusal"}
        else:
            send(id=request["id"], error={"code": -32601, "message": "Unsupported"})
            continue
        send(id=request["id"], result=result)


if __name__ == "__main__":
    main()
