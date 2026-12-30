"""Run the built-in definitions with deterministic, in-memory operation replies."""

from contextlib import nullcontext
from functools import partial

from .execution import OnHold
from .library import DEFINITIONS, VERSION, Step, dependencies
from .service_runtime import CONTRACTS


class EmptyJournal:
    """One isolated invocation. There are no earlier effects or pending timers."""

    def reserve(self, *args):
        return None

    def resolve(self, *args):
        pass

    def transaction(self):
        return nullcontext()

    def row(self, db, key):
        return {"result": None}


class MockOperations:
    def __init__(self, actor, outcome, index, children, validate):
        self.actor = actor
        self.outcome = outcome
        self.index = index
        self.children = children
        self.validate = validate
        self.store = EmptyJournal()
        names = {op for _, ops in CONTRACTS.values() for op in ops.split()}
        self.operations = {op: partial(self.reply, op) for op in names | {"grant", "transfer"}}

    @staticmethod
    def clock():
        return 0

    def check(self, actor, op, data):
        # No credentials, real policy providers or user operations in a mock.
        pass

    async def run(self, key, name, inputs):
        if not isinstance(key, str) or not key.strip() or key.startswith("@"):
            raise ValueError("工程キーが不正です")
        try:
            dependencies(name, inputs, VERSION)
            return await self._run(key, None, name, inputs, VERSION)
        except OnHold as exc:
            raise ValueError(f"{name}: {exc}") from exc

    async def _run(self, key, parent, name, inputs, version):
        missing = set(CONTRACTS[name][0].split()) - inputs.keys()
        if missing:
            raise ValueError(f"{name} 必須入力 {sorted(missing)}")
        self.validate(name, inputs)
        result = await DEFINITIONS[name](Step(self, key, inputs))
        if "run" in result and result["run"] != key:
            result["child"] = result["run"]
        return {"state": "completed", **result, "run": key}

    async def reply(self, op, p, key):
        ref = str(self.index)
        message = {
            "job": self.index,
            "state": "approval",
            "response": "mock",
            "work_result": "completed",
            "session": self.index,
            "source": None,
            "mode": "new",
            "external_id": ref,
            "stop_reason": "end_turn",
            "usage": {},
        }
        from .library import output_names

        files = output_names(p) if self.outcome == "pass" else []
        if p.get("outputs"):
            message["collection"] = {
                "files": [
                    {"path": path, "state": "created" if path in files else "missing"}
                    for path in output_names(p)
                ]
            }
        if files:
            message["response"] += "".join(f"\n提出: {path}" for path in files)
        if op == "consult":
            return message
        if op == "issue":
            return {
                "ref": key,
                "report": {**message, "ref": ref, "actor": p["recipient"], "instruction": key},
            }
        if op == "review":
            return {
                "session": self.index,
                **(
                    {"outputs": files, "collection": message["collection"]}
                    if p.get("outputs")
                    else {}
                ),
                "checks": dict.fromkeys(
                    p["conditions"], "pass" if self.outcome == "pass" else "fail"
                ),
                "disposition": dict.fromkeys(p.get("previous", {}).get("checks", {}), "mock"),
            }
        if op == "decision":
            return {
                **p,
                "actor": p["approver"],
                "choice": "approve" if self.outcome == "pass" else self.outcome,
                "evidence": ref,
                "reason": "mock",
            }
        if op == "instructions":
            return {
                "entries": [
                    {**p, "id": ref, "issuer": self.actor, "version": 1, "action": "proceed"}
                ]
            }
        if op == "chair":
            return {"conclusion": "mock", "reason": "mock"}
        if op in ("opinion", "proposal", "minutes"):
            return {
                "text": message["response"],
                "session": self.index,
                "ref": ref,
                **({"collection": message["collection"]} if "collection" in message else {}),
            }
        if op in ("create", "draft"):
            return {"target": "mock", "sha256": "a" * 64, "diff": "mock", "impact": "mock"}
        if op == "change":
            return p["proposal"]
        if op in ("lookup", "status"):
            return {**p, "status": "finished", "evidence": ref}
        if op == "usage":
            return {"source": "mock", "actual": {}}
        if op == "workflow":
            self.children.add(p["name"])
            return {"job": self.index, "state": "completed", "response": "mock"}
        if op in ("inspect_monitor", "build_monitor", "test_monitor", "register_monitor"):
            return {"revision": "mock", "passed": True}
        if op in ("apply", "bootstrap", "submit"):
            return {**p, "ref": ref}
        return {"ref": ref, "status": "ok"}
