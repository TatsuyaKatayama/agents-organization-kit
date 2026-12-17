"""Restricted context for compiled workflows. Persist a claim before each handoff."""

import json

from .compiler import digest
from .ledger import connect

SCHEMA = """CREATE TABLE IF NOT EXISTS generated_steps(
    job INTEGER, attempt INTEGER, sequence INTEGER, candidate TEXT, step TEXT,
    role TEXT, input TEXT, response TEXT, PRIMARY KEY(job,attempt,sequence))"""


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("応答に重複キーがあります")
    return result


class GeneratedContext:
    def __init__(self, ctx, manifest):
        self.ctx = ctx
        self.manifest = manifest
        self.sequence = 0

    async def extend(self, index):
        from . import checkpoints

        key = f"limit:{index}:{self.sequence}"
        if not checkpoints.recall(self.ctx, key):
            checkpoints.park(self.ctx, {"kind": "limit", "key": key})

    async def consult(self, step, role, text):
        return await self._send(step, role, text, False)

    async def run(self, step, role, text):
        return await self._send(step, role, text, True)

    async def _send(self, step, role, text, delegate):
        ctx = self.ctx
        contract = self.manifest["contracts"][step]
        if role != contract["role"] or delegate != (contract["kind"] == "order"):
            raise ValueError("工程の契約違反")
        if delegate:
            from .workflows import workflow_path

            if digest(workflow_path(ctx.org, step).read_bytes()) != self.manifest["children"][step]:
                raise ValueError("承認後に委任先の手順が変更されています")
        self.sequence += 1
        key = (ctx.job, ctx.execution.attempt_id, self.sequence)
        if contract["kind"] in ("meeting", "approval"):
            return ctx.gate(f"{self.sequence}:{step}", contract, text)
        from . import checkpoints

        if hasattr(ctx, "team"):
            checkpoints.boundary(ctx, f"boundary:{self.sequence}")
        if hasattr(ctx, "team") and "contacts" in contract:
            allowed = ctx._current().coordination.get("consult")
            if allowed is not None:
                contract = {
                    **contract,
                    "contacts": [r for r in contract["contacts"] if r in allowed.get(role, [])],
                }
        payload = json.dumps(
            {
                "step": step,
                "task": text,
                "contract": contract,
                "output": "JSON only: choice, reason and value as strings; evidence as object if required",
            },
            ensure_ascii=False,
        )
        identity = (self.manifest["candidate"], step, role, digest(payload.encode()))
        child_key = f"child:{self.sequence}:{identity[-1]}"
        child = checkpoints.recall(ctx, child_key) if delegate else None
        with connect(ctx.org) as ledger:
            db = ledger.db
            db.execute(SCHEMA)
            old = db.execute(
                "SELECT candidate,step,role,input,response FROM generated_steps WHERE job=? AND attempt=? AND sequence=?",
                key,
            ).fetchone()
            if child:
                if not old or tuple(old[:4]) != identity:
                    raise ValueError("子の再開条件不一致")
            elif old:
                if tuple(old[:4]) != identity or old[4] is None:
                    raise ValueError("送信結果不明または再開条件不一致。照合してください")
                result = json.loads(old[4])
                return result["choice"], result["value"]
            if not old:
                db.execute(
                    "INSERT INTO generated_steps VALUES(?,?,?,?,?,?,?,NULL)", (*key, *identity)
                )
        reply = (
            await ctx.run(step, payload, role=role, resume=child)
            if delegate
            else await ctx.consult(role, payload)
        )
        if delegate and reply["state"] in ("waiting", "suspended"):
            checkpoints.park(ctx, {"kind": "child", "key": child_key, "child": reply["job"]})
        if reply["state"] != "approval":
            raise ValueError("応答が完了していません")
        data = json.loads(reply["response"], object_pairs_hook=unique)
        if (
            not isinstance(data, dict)
            or not all(isinstance(data.get(k), str) for k in ("choice", "value", "reason"))
            or not data["reason"].strip()
            or data["choice"] not in contract["options"]
        ):
            raise ValueError("工程の応答形式が不正です")
        evidence = data.get("evidence", {})
        for field in contract.get("inputs", []) + contract.get("handoff", []):
            if (
                not isinstance(evidence, dict)
                or not isinstance(evidence.get(field), str)
                or not evidence[field].strip()
            ):
                raise ValueError("引渡証跡が必要です")
        with connect(ctx.org) as ledger:
            ledger.db.execute(
                "UPDATE generated_steps SET response=? WHERE job=? AND attempt=? AND sequence=?",
                (json.dumps({**data, "job": reply.get("job")}, ensure_ascii=False), *key),
            )
        if hasattr(ctx, "team"):
            checkpoints.boundary(ctx, f"after:{self.sequence}")
        return data["choice"], data["value"]
