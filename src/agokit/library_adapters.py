"""Trusted operation bindings for the reusable workflow library."""

import asyncio
from datetime import datetime

from .budgets import BudgetManager, amount, now
from .execution import OnHold
from .ledger import connect
from .library import WorkflowLibrary, digest, require
from .mediation import Denied
from .mediation import require as permission


def for_context(context, *, authorize, operations, check):
    async def consult(params, key):
        try:
            result = await context.consult(params["role"], params["question"], check=check)
        except (Denied, OnHold) as exc:
            raise RuntimeError("相談先の実行状態を確認してください") from exc
        return {k: result[k] for k in ("job", "response", "state")}

    directory = context.org.base / ".agokit" / "library" / digest(context.project)
    return WorkflowLibrary(
        directory,
        actor=context.execution.executor_id,
        authorize=authorize,
        operations={**operations, "consult": consult},
    )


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
