"""One stdio process per turn. Only this peer's saved input survives a restart."""

import json
import sys
from pathlib import Path


def emit(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)


def text(value):
    emit(
        method="session/update",
        params={
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": str(value)},
            },
        },
    )


sys.stdin.reconfigure(encoding="utf-8")
role, behavior = sys.argv[1:]
codex = role == "codex"
sid = f"{role}-only"
history = Path(f"{sid}.json")
previous = None
for line in sys.stdin:
    req = json.loads(line)
    method, params = req["method"], req.get("params", {})
    if method == "initialize":
        caps = {"sessionCapabilities": {"resume": {}}} if codex else {"loadSession": True}
        result = {"protocolVersion": 1, "agentCapabilities": caps}
    elif method in ("session/new", "session/resume", "session/load"):
        assert params["cwd"] == (str(Path.cwd()) if codex else "/mnt/mock/案件 A")
        if method == "session/new":
            assert not history.exists()
            result = {"sessionId": sid}
        else:
            assert method == ("session/resume" if codex else "session/load")
            assert params["sessionId"] == sid
            previous = json.loads(history.read_text(encoding="utf-8"))
            if not codex:
                text(previous * 2)  # Replay the old answer before session/load completes.
            result = {}
    elif method == "session/prompt":
        assert params["sessionId"] == sid
        prompt = params["prompt"][0]["text"]
        if previous is None:
            assert prompt.startswith(f"# 担当 {role}\n") and "# 共有スキル number\n" in prompt
            task = prompt.split("# 今回の依頼\n")[1]
            if task.startswith("{"):
                request = json.loads(task)
                answer = int(request["task"]) + (3 if codex else 1)
                choice = "consult" if not codex and answer > 10 else "done"
                text(json.dumps({"choice": choice, "value": str(answer), "reason": "threshold"}))
                emit(id=req["id"], result={"stopReason": "end_turn"})
                continue
            received = int(task)
            history.write_text(json.dumps(received), encoding="utf-8")
            answer = received + 3 if codex else received * 2
        else:
            received = int(prompt)  # No prior value, role or summary supplied on restoration.
            answer = received + previous if codex else received - previous
        if behavior == "proposal" and previous is None:
            # Only the proposer knows its threshold for requesting a second opinion.
            text(json.dumps({"value": answer, "consult": "codex" if answer >= 80 else None}))
        elif behavior == "invalid":
            text("not a number")
        else:
            text(answer)
        result = {"stopReason": "cancelled" if behavior == "cancel" else "end_turn"}
        if codex:
            result["usage"] = {"inputTokens": 3, "outputTokens": 1, "totalTokens": 4}
    else:
        continue
    emit(id=req["id"], result=result)
