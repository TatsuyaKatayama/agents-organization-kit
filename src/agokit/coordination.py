"""Validate team policies and retain decision rules as they were when work began."""

import json
from pathlib import PurePosixPath

from .deployment import skill_texts
from .ledger import connect
from .mediation import ContactDenied
from .organization import validate_id
from .reconciliation import has_unresolved_effects, reconcile_job_call

RULES = {"single", "majority", "unanimous"}


def names(values, allowed=None):
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise ValueError("役割や資産は ID のリストで指定してください。")
    for value in values:
        validate_id(value)
        if allowed is not None and value not in allowed:
            raise ValueError(f"未登録の役割です: {value}")
    if len(set(values)) != len(values):
        raise ValueError("ID の重複があります。")
    return values


def validate(org, team):
    cfg = team.coordination
    roles = {"secretary", *team.members}
    fields = {"consult", "delegate", "procedures", "skills", "artifacts", "decision"}
    if not isinstance(cfg, dict) or set(cfg) - fields:
        raise ValueError("coordination の指定が不正です。")
    for key in ("consult", "delegate", "procedures", "skills"):
        mapping = cfg.get(key, {})
        if not isinstance(mapping, dict) or set(mapping) - roles:
            raise ValueError(f"{key} の役割を確認してください。")
        for role, values in mapping.items():
            names(values, roles if key in ("consult", "delegate") else None)
            if key == "skills":
                missing = set(values) - skill_texts(org, team.agent(org, role)).keys()
                if missing:
                    raise ValueError(f"{role} の必須スキル不足: {sorted(missing)}")
    artifacts = cfg.get("artifacts", [])
    if not isinstance(artifacts, list) or any(
        not isinstance(a, str)
        or not a
        or ":" in a
        or "\\" in a
        or PurePosixPath(a).is_absolute()
        or ".." in PurePosixPath(a).parts
        for a in artifacts
    ):
        raise ValueError("成果物には案件内の相対パスを指定してください。")
    decision = cfg.get("decision", {})
    if not isinstance(decision, dict) or set(decision) - {"rule", "voters", "delegates"}:
        raise ValueError("decision の指定が不正です。")
    rule = decision.get("rule", "single")
    voters = names(decision.get("voters", [team.approver]), roles)
    deputies = names(decision.get("delegates", []), roles)
    if (
        not isinstance(rule, str)
        or rule not in RULES
        or not voters
        or (rule == "single" and voters != [team.approver])
    ):
        raise ValueError("決裁方法と投票者の組み合わせが不正です。")
    if rule != "single" and (len(voters) < 2 or deputies):
        raise ValueError("合議には2名以上が必要です。合議の代理投票はできません。")
    if len({team.agent(org, r) for r in voters + deputies}) != len(voters + deputies):
        raise ValueError("同じ担当者は複数の決裁枠を持てません。")


def allow(team, key, actor, target):
    mapping = team.coordination.get(key)
    if mapping is not None and target not in mapping.get(actor, []):
        raise ContactDenied(f"{actor} → {target} は {key} で許可されていません。")


def snapshot(db, team, job):
    cfg = team.coordination
    decision = cfg.get("decision", {})
    voters = decision.get("voters", [team.approver])
    deputies = decision.get("delegates", [])
    rule = {
        "rule": decision.get("rule", "single"),
        "voters": {r: team.agent(db.org, r) for r in voters},
        "delegates": {r: team.agent(db.org, r) for r in deputies},
        "artifacts": cfg.get("artifacts", []),
    }
    db.db.execute("INSERT INTO policies(job,policy) VALUES (?,?)", (job, json.dumps(rule)))


def policy(db, job, owner):
    saved = db.db.execute("SELECT policy FROM policies WHERE job=?", (job,)).fetchone()
    if saved:
        return json.loads(saved[0])
    return {
        "rule": "single",
        "voters": {owner["approver"]: owner["approver_agent"]},
        "delegates": {},
        "artifacts": [],
    }


def delegate(org, job, role, to, reason):
    from .permissions import PermissionManager

    with connect(org) as db:
        return PermissionManager(db).grant_delegation(job, role, to, reason, transfer=True)


def revoke(org, job, role, reason):
    from .permissions import PermissionManager

    with connect(org) as db:
        return PermissionManager(db).revoke_delegation(job, role, reason)


def reconcile(org, job, role, outcome, evidence):
    """Confirm the result before allowing ordinary voting on a disconnected workflow."""
    from .organization import Organization
    from .workflows import Team

    if outcome not in ("succeeded", "failed") or not evidence.strip():
        raise ValueError("照合結果と根拠が必要です。")
    with connect(org) as db:
        row = db._job(job)
        owner = db.workflow_owner(job)
        if not owner or row["state"] != "unknown" or db.has_open_children(job):
            raise ValueError("未終了の子がない結果不明のジョブを指定してください。")
        if has_unresolved_effects(db, job):
            raise ValueError("先に外部処理と承認の行使結果を照合してください。")
        current = Organization.load(org.root)
        team = Team.load(current, owner["team"])
        if role != team.approver:
            raise ValueError("現在の責任者が照合してください。")
        agent = team.agent(current, role)
        sid = db.open_session(row["project"], agent)["id"]
        db.attach(job, sid)
        state = "approval" if outcome == "succeeded" else "failed"
        result = db._record(job, sid, "reconciliation", state, note=evidence)
        reconcile_job_call(db, job, row["current_attempt"], agent, outcome, evidence)
        db.close_session(sid)
        return result


def _decision_block(db, item, children):
    from .permissions import PermissionManager

    job, state, attempt = item["id"], item["state"], item["current_attempt"]
    if state != "approval":
        reason = {
            "unknown": "結果の照合が必要",
            "running": "実行中",
            "pending": "実行待ち",
            "suspended": "中断中",
        }.get(state, "待機中")
        waits = db.reasons(job, attempt)
        return reason + (" (" + ", ".join(waits) + ")" if waits else "")
    if children:
        return "子ジョブ待ち"
    try:
        PermissionManager(db).check_state(job)
    except ValueError as exc:
        return str(exc)
    if db.has_required_wait(job, attempt):
        return "必須条件の解消が必要"
    return None


def decision_guidance(db, row):
    """Show ordering only. Voter authority and evidence are checked when voting."""
    blockers, candidates = [], []
    pending = list(db.open_children(row["id"]))
    if not pending:
        reason = _decision_block(db, row, pending)
        if not reason:
            return {"status": "candidate", "blockers": [], "next_jobs": [row["id"]]}
        return {"status": "blocked", "reason": reason, "blockers": [], "next_jobs": []}

    # Include all open branches of the current attempt, even below a waiting parent.
    for item in pending:
        job = item["id"]
        children = list(db.open_children(job))
        pending.extend(children)
        reason = _decision_block(db, item, children)
        if not reason:
            candidates.append(job)
        blockers.append({"job": job, "state": item["state"], "reason": reason or "決裁待ち"})
    return {"status": "waiting_children", "blockers": blockers, "next_jobs": candidates}


def vote(org, job, role, accepted, reason, parent=None):
    from .decisions import ApprovalManager, ApprovalTarget
    from .permissions import PermissionManager

    with connect(org) as db:
        if parent is not None:
            from . import checkpoints
            from .run_store import digest

            vote_key = f"vote:{job}:{role}"
            signature = digest([accepted, reason])
            old = json.loads(checkpoints.get(db, parent)["history"]).get(vote_key)
            if old:
                if old["signature"] != signature:
                    raise ValueError("保存済みの判定と異なります")
                return old["result"]
        row, rule = PermissionManager(db).require(job, role)
        if parent is not None and row["parent"] != parent:
            raise ValueError("対象ワークフローの子ジョブではありません。")
        if db.has_open_children(job):
            guide = decision_guidance(db, row)
            details = "、".join(
                f"{b['job']} ({b['state']}: {b['reason']})" for b in guide["blockers"]
            )
            targets = ", ".join(map(str, guide["next_jobs"])) or "なし"
            raise ValueError(f"未終了の子ジョブ: {details}。次の決裁候補: {targets}。")
        target = ApprovalTarget.workflow(db, job, rule, require_files=accepted)
        manager = ApprovalManager(db)
        request = manager.request_approval(target)
        answer = manager.resolve_approval(request, role, accepted, reason)
        sid = db.open_session(row["project"], rule["voters"][role])["id"]
        db.attach(job, sid)
        if answer == "pending":
            result = db._record(job, sid, "vote", row["state"], note=reason)
        else:
            if answer == "approved":
                current = ApprovalTarget.workflow(db, job, rule, require_files=True)
                manager.consume(request, current, f"workflow:{job}:{current.attempt}", local=True)
            state = "completed" if answer == "approved" else "failed"
            result = db.update_job(job, sid, state, note=reason, decision=True)
        if parent is not None:
            checkpoints.remember(db, parent, vote_key, {"signature": signature, "result": result})
        db.close_session(sid)
        return result
