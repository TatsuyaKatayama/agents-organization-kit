"""Local ACP demo. No LLM, network connection or credentials required."""

import json
import sys
from pathlib import Path


def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def update(text):
    send(
        {
            "method": "session/update",
            "params": {
                "sessionId": "demo-1",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": text},
                },
            },
        }
    )


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        params = request.get("params", {})
        if method == "initialize":
            result = {"protocolVersion": 1, "agentCapabilities": {}}
        elif method == "session/new":
            if Path(params["cwd"]) != Path.cwd():
                raise ValueError("Unexpected workspace")
            result = {"sessionId": "demo-1"}
        elif method == "session/prompt":
            update(f"workspace={Path.cwd().name}\n")
            update(params["prompt"][0]["text"])
            result = {"stopReason": "end_turn"}
        elif "id" in request:
            send({"id": request["id"], "error": {"code": -32601, "message": "Unknown method"}})
            continue
        else:
            continue
        send({"id": request["id"], "result": result})


if __name__ == "__main__":
    main()
