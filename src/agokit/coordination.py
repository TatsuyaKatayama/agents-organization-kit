"""Validate team policies and retain decision rules as they were when work began."""

import json
from pathlib import PurePosixPath

from .deployment import skill_texts
from .ledger import connect, now
from .organization import validate_id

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
        raise ValueError(f"{actor} → {target} は {key} で許可されていません。")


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


def pending(db, job, role, *, delegate_to=None):
    from .organization import Organization
    from .workflows import Team

    row = db._job(job)
    owner = db.workflow_owner(job)
    if not owner or row["state"] not in ("approval", "unknown"):
        raise ValueError("判定可能なワークフローのジョブを指定してください。")
    rule = policy(db, job, owner)
    # Keep the original voting threshold. A saved role cannot authorize a replacement agent.
    org = Organization.load(db.org.root)
    team = Team.load(org, owner["team"])
    decision = team.coordination.get("decision", {})
    if role not in rule["voters"] or team.agent(org, role) != rule["voters"][role]:
        raise ValueError("現在の担当者と決裁権を確認してください。")
    if rule["rule"] == "single":
        if (
            # Council rules govern the root decision, not child receipt confirmations.
            (row["parent"] is None and decision.get("rule", "single") != "single")
            or team.approver != owner["approver"]
            or team.agent(org, team.approver) != owner["approver_agent"]
        ):
            raise ValueError("元の決裁者の権限が変更されています。")
        deputy = delegate_to if delegate_to is not None else role
        if deputy != team.approver and (
            deputy not in decision.get("delegates", [])
            or (
                delegate_to is not None and team.agent(org, deputy) != rule["delegates"].get(deputy)
            )
        ):
            raise ValueError("この決裁権の委譲は許可されていません。")
    elif "voters" in decision and role not in decision["voters"]:
        raise ValueError("現在の投票者に決裁権がありません。")
    return row, rule


def delegate(org, job, role, to, reason):
    with connect(org) as db:
        row, rule = pending(db, job, role, delegate_to=to)
        if not reason.strip() or to not in rule["delegates"]:
            raise ValueError("この決裁権の委譲は許可されていません。")
        sid = db.open_session(row["project"], rule["voters"][role])["id"]
        db.attach(job, sid)
        rule["voters"] = {to: rule["delegates"][to]}
        rule["delegates"] = {}
        db.db.execute("UPDATE policies SET policy=? WHERE job=?", (json.dumps(rule), job))
        db._record(job, sid, "delegation", row["state"], note=f"{role} -> {to}: {reason}")
        db.close_session(sid)
        return rule


def vote(org, job, role, accepted, reason, parent=None):
    if not reason.strip() or not isinstance(accepted, bool):
        raise ValueError("採否と理由が必要です。")
    with connect(org) as db:
        row, rule = pending(db, job, role)
        if parent is not None and row["parent"] != parent:
            raise ValueError("対象ワークフローの子ジョブではありません。")
        voters = rule["voters"]
        if db.has_open_children(job):
            raise ValueError("決裁権と未終了の子ジョブを確認してください。")
        if accepted:
            workspace = org.workspace(row["project"])
            for name in rule["artifacts"]:
                path = workspace / name
                if not path.is_file() or not path.resolve().is_relative_to(workspace):
                    raise ValueError(f"必須成果物がありません: {name}")
        votes = dict(db.db.execute("SELECT role,accepted FROM votes WHERE job=?", (job,)))
        if role in votes:
            raise ValueError(f"{role} は投票済みです。")
        votes[role] = accepted
        db.db.execute(
            "INSERT INTO votes VALUES (?,?,?,?,?,?)",
            (job, role, voters[role], accepted, reason, now()),
        )
        threshold = len(voters) if rule["rule"] == "unanimous" else len(voters) // 2 + 1
        yes = sum(votes.values())
        sid = db.open_session(row["project"], voters[role])["id"]
        db.attach(job, sid)
        if yes >= threshold or yes + len(voters) - len(votes) < threshold:
            result = db.update_job(
                job, sid, "completed" if yes >= threshold else "failed", note=reason, decision=True
            )
        else:
            result = db._record(job, sid, "vote", row["state"], note=reason)
        db.close_session(sid)
        return result
