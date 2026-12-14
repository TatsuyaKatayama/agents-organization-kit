"""Live checks for a workflow decision, in the caller's ledger transaction."""

import json
from datetime import UTC, datetime
from uuid import uuid4

from .coordination import allow, policy
from .execution import Access, OnHold, PermissionResult
from .ledger import now
from .organization import Organization


def expiry(value: datetime | None):
    if value is None:
        return None
    if value.utcoffset() is None or value <= datetime.now(UTC):
        raise ValueError("有効期限はタイムゾーン付きの未来の日時にしてください。")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


class PermissionManager:
    def __init__(self, ledger):
        self.db = ledger

    def _scope(self, job):
        owner = self.db.workflow_owner(job)
        if not owner:
            raise ValueError("判定可能なワークフローのジョブを指定してください。")
        return self.db._job(job), owner, policy(self.db, job, owner)

    def check_state(self, job):
        row, owner, rule = self._scope(job)
        if (
            row["state"] == "unknown"
            or self.db.db.execute(
                "SELECT 1 FROM invocations WHERE job=? AND state='unknown'", (job,)
            ).fetchone()
            or self.db.db.execute(
                """SELECT 1 FROM approvals a JOIN approval_uses u ON u.approval=a.id
               WHERE a.job=? AND u.state='unknown'""",
                (job,),
            ).fetchone()
        ):
            raise OnHold("未終了または結果不明の処理を照合してください。")
        if row["state"] != "approval":
            raise ValueError("判定可能なワークフローのジョブを指定してください。")
        from .history import VersionManager

        VersionManager(self.db).check(job, row["current_attempt"])
        return row, owner, rule

    @staticmethod
    def evaluate(ctx, operation, *, org, parent=None) -> PermissionResult:
        """Live procedure check, separate from the right to approve its result."""
        from .workflows import _current_team

        try:
            team = _current_team(org, ctx)
            allow(team, "procedures", ctx.role_id, operation)
            if parent is None:
                if ctx.parent_job_id is not None or ctx.role_id not in team.proposers:
                    raise ValueError("起案権がありません。")
            else:
                if parent.job_id != ctx.parent_job_id or parent.executor_id != ctx.requester_id:
                    raise ValueError("親ジョブと依頼者が一致しません。")
                _current_team(org, parent)
                if parent.role_id != ctx.role_id:
                    allow(team, "delegate", parent.role_id, ctx.role_id)
        except ValueError as exc:
            return PermissionResult(Access.DENY, (str(exc),), (), now())
        return PermissionResult(Access.ALLOW, (), (team.name, ctx.role_id, operation), now())

    def evaluate_decision(self, job, role) -> PermissionResult:
        try:
            _, rule = self.require(job, role)
        except OnHold as exc:
            return PermissionResult(Access.HOLD, (str(exc),), (), now())
        except ValueError as exc:
            return PermissionResult(Access.DENY, (str(exc),), (), now())
        refs = (f"job:{job}", rule["voters"][role])
        if grant := self.delegation_id(rule, role):
            refs += (grant,)
        return PermissionResult(Access.ALLOW, (), refs, now())

    @staticmethod
    def delegation_id(rule, role):
        grant = rule.get("grant")
        return grant["id"] if grant and grant["to"] == role else None

    def require(self, job, role, *, original=False):
        from .workflows import Team

        row, owner, rule = self.check_state(job)
        org = Organization.load(self.db.org.root)
        team = Team.load(org, owner["team"])
        decision = team.coordination.get("decision", {})
        if original:
            if role != owner["approver"]:
                raise ValueError("委譲元だけが撤回できます。")
        elif role not in rule["voters"] or team.agent(org, role) != rule["voters"][role]:
            raise ValueError("現在の担当者と決裁権を確認してください。")
        if rule["rule"] == "single":
            # Council rules apply to the root vote only.
            if (
                (row["parent"] is None and decision.get("rule", "single") != "single")
                or team.approver != owner["approver"]
                or team.agent(org, team.approver) != owner["approver_agent"]
            ):
                raise ValueError("元の決裁者の権限が変更されています。")
            if role != team.approver:
                end = rule.get("grant", {}).get("expires_at")
                if role not in decision.get("delegates", []) or (end and now() >= end):
                    raise ValueError("この決裁権の委譲は許可されていません。")
        elif "voters" in decision and role not in decision["voters"]:
            raise ValueError("現在の投票者に決裁権がありません。")
        return row, rule

    def _save(self, row, rule, actor, kind, reason):
        if not reason.strip():
            raise ValueError("委譲・撤回には理由が必要です。")
        job = row["id"]
        sid = self.db.open_session(row["project"], actor)["id"]
        self.db.attach(job, sid)
        self.db.db.execute("UPDATE policies SET policy=? WHERE job=?", (json.dumps(rule), job))
        self.db._record(job, sid, kind, row["state"], note=reason)
        self.db.close_session(sid)
        return rule

    def grant_delegation(self, job, role, to, reason, *, transfer=False, expires_at=None):
        from .workflows import Team

        row, rule = self.require(job, role)
        if rule["rule"] != "single" or to not in rule["delegates"] or rule.get("grant"):
            raise ValueError("この決裁権の委譲は許可されていません。")
        org = Organization.load(self.db.org.root)
        team = Team.load(org, self.db.workflow_owner(job)["team"])
        if (
            to not in team.coordination.get("decision", {}).get("delegates", [])
            or team.agent(org, to) != rule["delegates"][to]
        ):
            raise ValueError("現在の担当者に委譲できません。")
        actor = rule["voters"][role]
        grant = {
            "id": uuid4().hex,
            "from": role,
            "to": to,
            "expires_at": expiry(expires_at),
            "transfer": transfer,
        }
        rule["grant"] = grant
        if transfer:
            rule["voters"] = {}
        rule["voters"][to] = rule["delegates"][to]
        return self._save(
            row, rule, actor, "delegation", f"{role} -> {to} ({grant['id']}): {reason}"
        )

    def revoke_delegation(self, job, role, reason):
        row, rule = self.require(job, role, original=True)
        grant = rule.pop("grant", None)
        if not grant or grant["from"] != role:
            raise ValueError("撤回可能な委譲がありません。")
        actor = self.db.workflow_owner(job)["approver_agent"]
        rule["voters"] = {role: actor}
        return self._save(row, rule, actor, "revocation", f"{grant['id']}: {reason}")
