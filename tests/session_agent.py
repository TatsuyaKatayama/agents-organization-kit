"""Tiny ACP peer for restoration tests. Reports deliberately synthetic token and price data."""

import json
import sys
import time
from pathlib import Path


def emit(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def update(data, session="example"):
    emit({"method": "session/update", "params": {"sessionId": session, "update": data}})


def text(value, session="example"):
    update(
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": value}},
        session,
    )


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    mode = sys.argv[1]
    native = (
        sys.argv[2]
        if len(sys.argv) > 2 and sys.argv[2] in ("kiro", "codex", "agy", "claude", "muse")
        else None
    )
    resumed = False
    for line in sys.stdin:
        req = json.loads(line)
        method = req["method"]
        if native and method in ("session/new", "session/load", "session/resume"):
            params = req["params"]
            cwd = Path(params["cwd"])
            assert cwd.resolve() == Path.cwd()
            role = {"claude": "CLAUDE.md", "kiro": ".kiro/agents/agokit-checker.json"}.get(
                native, "AGENTS.md"
            )
            skills = ".claude" if native == "claude" else ".agents"
            assert (cwd / role).is_file()
            assert (cwd / skills / "skills/review/SKILL.md").is_file()
            assert not (cwd / skills / "skills/agokit-management").exists()
            if cwd.parent.name == ".agokit-roles":
                assert params["additionalDirectories"] == [str(cwd.parent.parent)]
        if method == "initialize":
            caps = {
                "resume": {"sessionCapabilities": {"resume": {}}},
                "load": {"loadSession": True},
                "none": {},
                "stream": {},
                "slow": {"sessionCapabilities": {"resume": {}}},
                "cancel": {},
                "question": {},
                "tools": {},
                "malformed": {},
            }
            result = {"protocolVersion": 1, "agentCapabilities": caps[mode]}
        elif method == "session/new":
            result = {"sessionId": "example"}
        elif method in ("session/load", "session/resume"):
            assert req["params"]["sessionId"] == "example"
            resumed = True
            if method == "session/load":
                text("old-message")
            result = {}
        elif method == "session/prompt":
            if native:
                text("Interim note.")
                emit(
                    {
                        "id": 43,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": "example",
                            "toolCall": {"toolCallId": "read"},
                            "options": [{"optionId": "once", "name": "once", "kind": "allow_once"}],
                        },
                    }
                )
                answer = json.loads(next(sys.stdin))
                assert answer["result"]["outcome"]["optionId"] == "once"
                update(
                    {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "read",
                        "title": "read",
                        "kind": "read",
                        "status": "completed",
                    }
                )
            if mode == "tools":
                update(
                    {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "1",
                        "title": "SECRET",
                        "rawInput": {"secret": "SECRET"},
                        "_meta": {"kiro": {"toolId": "read_file"}},
                        "kind": "read",
                    }
                )
                for _ in range(2):
                    update(
                        {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "1",
                            "status": "completed",
                        }
                    )
                update(
                    {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "2",
                        "title": "SECRET",
                        "kind": "execute",
                        "status": "failed",
                    }
                )
            if mode == "question":
                emit(
                    {
                        "id": 42,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": "example",
                            "toolCall": {"toolCallId": "question"},
                            "options": [
                                {"optionId": key, "name": key, "kind": "allow_once"}
                                for key in ("keep-iterating", "cancel")
                            ],
                        },
                    }
                )
                replies = [json.loads(next(sys.stdin)) for _ in range(2)]
                assert any(r.get("method") == "session/cancel" for r in replies)
                answer = next(r for r in replies if r.get("id") == 42)
                assert answer["result"]["outcome"]["outcome"] == "cancelled"
                # Even a peer reporting end_turn must not advance to approval.
                emit({"id": req["id"], "result": {"stopReason": "end_turn"}})
                continue
            message = req["params"]["prompt"][0]["text"]
            if resumed and "# 担当" in message:
                raise ValueError("duplicate instructions")
            if mode == "slow" and not resumed:
                text("partial")
                time.sleep(4)
            if mode == "cancel":
                text("partial")
                emit({"id": req["id"], "result": {"stopReason": "cancelled"}})
                continue
            if mode == "resume" and ("再監査は前回指摘" in message or "議長判断。" in message):
                text("Checking the files.")
                for index in range(2):
                    update(
                        {
                            "sessionUpdate": "tool_call",
                            "toolCallId": str(index),
                            "title": "read",
                            "kind": "read",
                        }
                    )
                    update(
                        {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": str(index),
                            "status": "completed",
                        }
                    )
                update(
                    {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {"type": "text", "text": "private thought"},
                    }
                )
            if mode == "malformed":
                text('prefix{"checks":{"test":"pass"}}')
            elif mode == "resume" and "再監査は前回指摘" in message:
                answer = json.dumps({"checks": {"test": "pass" if resumed else "fail"}})
                text(answer[:5])
                text(answer[5:])
            elif mode == "resume" and "意見を述べてください" in message:
                text("opinion")
            elif mode == "resume" and "議長判断。" in message:
                text(json.dumps({"conclusion": "ok", "reason": "ok"}))
            elif mode == "stream":
                text("先頭")
                text("other-message", "unrelated")
                text("と末尾")
            else:
                text("restored" if resumed else message)
            for cost in [0.1, 0.3 if resumed else 0.2]:
                update(
                    {
                        "sessionUpdate": "usage_update",
                        "used": 100,
                        "size": 500,
                        "cost": {"currency": "USD", "amount": cost},
                    }
                )
            if mode == "stream":
                update(
                    {
                        "sessionUpdate": "usage_update",
                        "used": 999,
                        "size": 1000,
                        "cost": {"currency": "USD", "amount": 99},
                    },
                    "unrelated",
                )
            result = {
                "stopReason": "end_turn",
                "usage": {"inputTokens": 8, "outputTokens": 2, "totalTokens": 10},
            }
            if mode == "resume" and "再監査は前回指摘" in message:
                result["usage"].update(cachedReadTokens=3, cachedWriteTokens=1)
        else:
            continue
        if native == "kiro" and method in ("session/new", "session/load", "session/resume"):
            result["modes"] = {
                "currentModeId": "agokit-checker",
                "availableModes": [{"id": "agokit-checker", "name": "checker"}],
            }
        emit({"id": req["id"], "result": result})


if __name__ == "__main__":
    main()
