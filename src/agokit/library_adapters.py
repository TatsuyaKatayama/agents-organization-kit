"""Trusted operation bindings for the reusable workflow library."""

import asyncio
import json
from datetime import datetime

from .budgets import BudgetManager, amount, now
from .execution import OnHold
from .ledger import connect
from .library import WorkflowLibrary, digest, require
from .mediation import ContactDenied, Denied
from .mediation import require as permission

RESUME_PROMPT = (
    "中断しました。外部操作の状況を確認し、完了分を繰り返さず、未完了分だけ実行してください。"
    "確認できない場合は実行せず状況を報告してください。元の依頼を以下に示します。\n"
)


def submission_hint(op, params):
    files = params.get("deliverables")
    if not files:
        return ""
    if op == "review":
        return " 提出済みの案件相対パスだけを同じJSONの reported_paths 配列に記載。"
    targets = json.dumps(files, ensure_ascii=False)
    return f"\n提出先（案件相対）: {targets}\n提出済みのものだけ、回答に1件1行で「提出: 相対パス」と記載。"


def for_context(context, *, authorize, operations, check, transport=None, inputs=None):
    """All built-in ACP leaves use the same journal and dispatch path."""

    def adapter(op):
        async def send(p, key):
            interrupted = p.pop("_interrupted", False)
            relation = "delegate" if op == "issue" else "consult"
            if op == "consult":
                role, prompt = p["role"], p["question"]
            elif op == "issue":
                role, prompt = p["recipient"], p["instruction"]
            else:
                role = p.get("role") or (inputs or {}).get("recorder") or p["organizer"]
                hint = {
                    "review": '審査。JSON {"checks":{"条件名":"pass/fail/unknown"}} のみ',
                    "opinion": "意見を述べてください",
                    "proposal": "全員の意見を踏まえ統合案を提案してください",
                    "chair": '議長判断。JSON {"conclusion":"結論","reason":"理由"} のみ',
                    "minutes": "議事録を作成してください",
                }[op]
                payload = {k: v for k, v in p.items() if k != "deliverables" or op == "review"}
                prompt = hint + "\n" + json.dumps(payload, ensure_ascii=False)
            if not isinstance(prompt, str):
                prompt = json.dumps(prompt, ensure_ascii=False)
            try:
                prompt += submission_hint(op, p)
                reply = await context._ask(
                    role,
                    (RESUME_PROMPT if interrupted else "") + prompt,
                    relation=relation,
                    operation=op,
                    participants=inputs,
                    check=check,
                    **(transport or {}),
                )
            except ContactDenied as exc:
                lib.dispatch_error = exc
                raise
            except Exception as exc:
                lib.dispatch_error = exc
                raise RuntimeError("ACPの状況を確認してください") from exc
            if op == "consult":
                if reply.get("management") is not None:
                    from dataclasses import asdict

                    reply = {**reply, "management": asdict(reply["management"])}
                return reply
            if reply["state"] != "approval":
                raise RuntimeError("担当者の応答を確認できません")
            if op == "issue":
                return {
                    "ref": key,
                    "report": {
                        **reply,
                        "actor": role,
                        "instruction": key,
                        "ref": str(reply["job"]),
                    },
                }
            if op in ("review", "chair"):
                try:
                    value = json.loads(reply["response"])
                    if isinstance(value, dict):
                        return value
                except ValueError:
                    pass
                return {"error": "format", "job": reply["job"]}
            return {"text": reply["response"], "ref": str(reply["job"])}

        return send

    builtins = {
        op: adapter(op)
        for op in ("consult", "issue", "review", "opinion", "proposal", "chair", "minutes")
    }
    directory = context.org.base / ".agokit" / "library" / digest(context.project)
    if directory.with_name(directory.name[:32]).exists() or (
        not directory.exists() and len(str(directory)) > 170
    ):
        directory = directory.with_name(directory.name[:32])
    lib = WorkflowLibrary(
        directory,
        actor=context.execution.executor_id,
        org=context.org,
        journal=(context.org, context.project),
        authorize=authorize,
        operations={**builtins, **operations, "consult": builtins["consult"]},
    )
    if context.interrupted:
        lib.interrupted_acp = {op for op, fn in builtins.items() if lib.operations[op] is fn}
    return lib


def bootstrap_operation(service, approved):
    async def run(params, key):
        require(params["plan"] == approved, "未承認の配置計画です")
        try:
            return {"status": await asyncio.to_thread(service.run, approved)}
        except (Denied, OnHold) as exc:
            raise RuntimeError("配置の実施状況を照合してください") from exc

    return run


def transfer(manager, req, proof, project):
    policy = req["policy"]
    src, dst = req["source"], req["destination"]
    value = amount(req["amount"])
    permission(
        manager.check,
        proof["actor"],
        "budget_transfer",
        (policy, src, dst, str(value), proof["evidence"]),
    )
    info = manager.balance(policy)
    require(
        project in (src, dst)
        and src != dst
        and value > 0
        and info["unit"] == req["unit"]
        and info["contract"] == req["contract"],
        "対象配分が不一致",
    )
    require(info["start"] <= now() < info["end"] and not info["frozen"], "対象枠が無効")
    require(value <= amount(info["allocated_remaining"].get(src, "0")), "移動元の残高不足")
    totals = {}
    for name, delta in ((src, -value), (dst, value)):
        row = manager.db.execute(
            "SELECT total,adoption FROM allocations WHERE project=? AND policy=?", (name, policy)
        ).fetchone()
        require(row and list(row) == req["before"].get(name), "配分が変更済みまたは未配分")
        totals[name] = str(amount(row["total"]) + delta)
    for name, total in totals.items():
        manager.db.execute(
            "UPDATE allocations SET total=? WHERE project=? AND policy=?", (total, name, policy)
        )
    return {"policy": policy, "totals": totals, "evidence": proof["evidence"]}


def budget_operations(org, check, contract, project, guaranteed=(), policies=()):
    def bind(op):
        async def call(params, key):
            with connect(org) as db:
                manager = BudgetManager(db, check)
                if op in ("grant", "transfer"):
                    req = params["request"]
                    proof = params["receipt"]
                    require(
                        req["contract"] == contract and req["policy"] in policies,
                        "対象予算が一致しません",
                    )
                    require(manager.policy(req["policy"])["contract"] == contract, "契約不一致")
                    if op == "transfer":
                        return transfer(manager, req, proof, project)
                    return {
                        "grant": manager.approve(
                            req["policy"],
                            req["total"],
                            datetime.fromisoformat(req["expires"]),
                            proof["actor"],
                            proof["evidence"],
                        )
                    }
                if op == "settle":
                    row = manager.event(params["event"])
                    require(
                        row["contract"] == contract and row["project"] == project,
                        "予約対象が一致しません",
                    )
                    return dict(manager.settle(**params))
                args = (contract, project, params["needs"])
                if op == "forecast":
                    return manager.forecast(*args, guaranteed=guaranteed)
                return manager.reserve(params["event"], *args, guaranteed=guaranteed)

        return call

    return {op: bind(op) for op in ("grant", "transfer", "forecast", "reserve", "settle")}
