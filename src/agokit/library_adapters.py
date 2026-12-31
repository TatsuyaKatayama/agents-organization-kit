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
    hint = ""
    if params.get("inputs"):
        hint += "\n参照先（案件相対）: " + json.dumps(params["inputs"], ensure_ascii=False)
    if params.get("outputs"):
        hint += "\n提出先（案件相対）: " + json.dumps(params["outputs"], ensure_ascii=False)
        if any(isinstance(item, dict) and len(item) > 1 for item in params["outputs"]):
            hint += " target_charsは文字数、target_bytesはバイト数の目安。"
        if op == "review":
            hint += " 判定JSONに提出済みの相対パスだけを outputs 配列で追加。"
        else:
            hint += "\n提出済みのものだけ1件1行で「提出: 相対パス」。本文の転載不要、申し送りは200字目安。"
    return hint


async def collect_turn(org, deployment, project, params, prompt, send, *, interrupted=False):
    """Standard WF: compare only requested outputs and request submission at most once."""
    if not params.get("outputs"):
        return await send(prompt)
    from . import collection
    from .deployment import Deployment

    outputs = [{"path": v} if isinstance(v, str) else v for v in params["outputs"]]
    target = Deployment.load(org, deployment, resolve=False)

    async def inspect():
        return await asyncio.to_thread(collection.snapshot, org, target, project, outputs)

    before = await inspect()
    if any(row["state"] in ("invalid", "unavailable") for row in before.values()):
        raise OnHold("提出先を安全に照合できません")
    reply = await send(prompt)
    evidence = {"deployment": deployment}

    async def refresh():
        evidence["files"] = collection.compare(outputs, before, await inspect())

    await refresh()
    missing = [row["path"] for row in evidence["files"] if row["state"] in ("missing", "unchanged")]
    if (
        missing
        and not interrupted
        and params.get("resubmit", True)
        and reply.get("session")
        and reply.get("stop_reason") == "end_turn"
        and reply.get("work_result") not in ("blocked", "waiting")
        and not reply.get("management")
        and not any(row["state"] in ("invalid", "unavailable") for row in evidence["files"])
    ):
        text = (
            "作業は再実行せず、直前の成果物のうち次だけを提出してください。提出不能なら理由のみ回答。"
            + json.dumps(missing, ensure_ascii=False)
        )
        try:
            retry = await send(text, reply["session"])
        except (ValueError, RuntimeError) as exc:
            raise RuntimeError(
                "再提出の結果を確認してください。元の業務は再実行しないでください"
            ) from exc
        evidence["resubmission"] = {
            "job": retry["job"],
            "session": retry["session"],
            "work_result": retry.get("work_result", "unknown"),
        }
        await refresh()
        reply = {**reply, "initial_session": reply["session"], "session": retry["session"]}
    return {**reply, "collection": evidence}


def evidence(reply):
    return {k: reply[k] for k in ("collection", "session", "initial_session") if k in reply}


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
                    "review": '初回は全件を審査し指摘を出し切る。再監査は前回指摘の解消と変更差分・影響だけを確認し、新たな問題は差し戻す。JSON {"checks":{"条件名":"pass/fail/unknown"},"disposition":{"前回指摘":"処置"}} のみ',
                    "opinion": "意見を述べてください",
                    "proposal": "全員の意見を踏まえ統合案を提案してください",
                    "chair": '議長判断。JSON {"conclusion":"結論","reason":"理由"} のみ',
                    "minutes": "議事録を作成してください",
                }[op]
                payload = {k: v for k, v in p.items() if k not in ("inputs", "outputs", "resubmit")}
                prompt = hint + "\n" + json.dumps(payload, ensure_ascii=False)
            if not isinstance(prompt, str):
                prompt = json.dumps(prompt, ensure_ascii=False)

            async def ask(text, source=None):
                options = dict(transport or {})
                if source is not None:
                    options.update(source=source, refs=())
                elif interrupted and not options.get("source"):
                    # An explicit process interruption is a fresh recovery request,
                    # not a fallback after a refused restore.
                    options["source"] = "new"
                return await context._ask(
                    role,
                    text,
                    relation=relation,
                    operation=op,
                    participants=inputs,
                    check=check,
                    **options,
                )

            try:
                prompt += submission_hint(op, p)
                prompt = (RESUME_PROMPT if interrupted else "") + prompt
                if p.get("outputs"):
                    from .coordination import allow

                    allow(context._current(), relation, context.role, role)
                    reply = await collect_turn(
                        context.org,
                        context.team.members[role],
                        context.project,
                        p,
                        prompt,
                        ask,
                        interrupted=interrupted or bool((transport or {}).get("bridge")),
                    )
                else:
                    reply = await ask(prompt)
            except OnHold:
                raise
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
                        for reserved in ("collection", "session", "initial_session"):
                            value.pop(reserved, None)
                        return {**value, **evidence(reply)}
                    problem = "not_object"
                except json.JSONDecodeError:
                    problem = "invalid_json" if reply["response"].strip() else "missing"
                except ValueError:
                    problem = "invalid_json"
                return {
                    "error": "format",
                    "job": reply["job"],
                    "format_reason": problem,
                    **evidence(reply),
                }
            return {"text": reply["response"], "ref": str(reply["job"]), **evidence(reply)}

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
