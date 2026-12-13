"""Job-scoped judgments, approvals and single-use authorizations."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime

from .execution import ExecutionContext, OnHold
from .ledger import now
from .permissions import PermissionManager, expiry

REVIEW = "workflow.decide"


def _digest(data):
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class ApprovalTarget:
    job: int
    operation: str
    digest: str
    attempt: int

    @classmethod
    def for_operation(cls, ctx: ExecutionContext, args: dict):
        operation = ctx.call_path[-1]
        if ctx.job_id is None or operation == REVIEW:
            raise ValueError("業務操作と対象ジョブを指定してください。")
        # Resume can change the session and deadline but must not change the action.
        identity = ctx.history()
        for key in ("session_id", "deadline"):
            del identity[key]
        return cls(ctx.job_id, operation, _digest([identity, args]), ctx.attempt_id)

    @classmethod
    def workflow(cls, ledger, job, rule, *, require_files):
        row = ledger._job(job)
        workspace = ledger.org.workspace(row["project"])
        artifacts = {}
        for name in rule["artifacts"]:
            path = workspace / name
            if not path.is_file() or not path.resolve().is_relative_to(workspace):
                if require_files:
                    raise ValueError(f"必須成果物がありません: {name}")
                artifacts[name] = None
            else:
                with path.open("rb") as stream:
                    artifacts[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        return cls(job, REVIEW, _digest([job, row["project"], artifacts]), row["current_attempt"])


class DecisionManager:
    def __init__(self, ledger):
        self.ledger = ledger

    def record_decision(self, job, role, kind, reason, *, evidence=()):
        if kind not in ("proposal", "advice", "adopt", "reject", "exception", "arbitration"):
            raise ValueError("判断の種別が不正です。")
        return self._record(job, role, kind, reason, evidence, None)

    def _record(self, job, role, kind, reason, evidence, approval):
        if not reason.strip():
            raise ValueError("判断の根拠が必要です。")
        row, rule = PermissionManager(self.ledger).require(job, role)
        decision = self.ledger.db.execute(
            """INSERT INTO decisions(job,approval,role,agent,kind,reason,evidence,delegation,at,attempt)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                job,
                approval,
                role,
                rule["voters"][role],
                kind,
                reason,
                json.dumps(evidence),
                PermissionManager.delegation_id(rule, role),
                now(),
                row["current_attempt"],
            ),
        ).lastrowid
        self.ledger._record(job, None, "judgment", row["state"], actor=rule["voters"][role])
        return decision

    def get_decision(self, decision_id):
        row = self.ledger.db.execute(
            "SELECT * FROM decisions WHERE id=?", (decision_id,)
        ).fetchone()
        if not row:
            raise ValueError("判断記録がありません。")
        return {**row, "evidence": json.loads(row["evidence"])}


class ApprovalManager:
    """All mutations run under the ledger's BEGIN IMMEDIATE transaction."""

    def __init__(self, ledger):
        self.ledger = ledger
        self.db = ledger.db
        self.permissions = PermissionManager(ledger)

    def _request(self, request):
        row = self.db.execute("SELECT * FROM approvals WHERE id=?", (request,)).fetchone()
        if not row:
            raise ValueError("承認依頼がありません。")
        if self.ledger._job(row["job"])["current_attempt"] != row["attempt"]:
            raise ValueError("旧試行の承認は使えません。")
        return row

    def request_approval(self, target: ApprovalTarget, *, expires_at: datetime | None = None):
        job, _, _ = self.permissions.check_state(target.job)
        if target.attempt != job["current_attempt"]:
            raise ValueError("旧試行の承認依頼です。")
        end = expiry(expires_at)
        if target.operation == REVIEW:
            # Returning to an earlier file version must not revive its old ballots.
            self.db.execute(
                """UPDATE approvals SET state='superseded' WHERE job=? AND operation=?
                   AND target<>? AND state='pending'""",
                (target.job, REVIEW, target.digest),
            )
        active = self.db.execute(
            """SELECT * FROM approvals WHERE job=? AND operation=? AND target=?
               AND state IN ('pending','approved')""",
            (target.job, target.operation, target.digest),
        ).fetchone()
        if active:
            if active["expires_at"] and active["expires_at"] <= now():
                self.db.execute("UPDATE approvals SET state='expired' WHERE id=?", (active["id"],))
            elif active["expires_at"] != end:
                raise ValueError("既存の承認依頼と期限が異なります。")
            else:
                return active["id"]
        request = self.db.execute(
            """INSERT INTO approvals(job,operation,target,state,requested_at,expires_at,attempt)
               VALUES (?,?,?,'pending',?,?,?)""",
            (target.job, target.operation, target.digest, now(), end, target.attempt),
        ).lastrowid
        self.ledger._record(target.job, None, "approval_requested", job["state"], actor="core")
        return request

    def get_pending_requests(self, job, role):
        _, rule = self.permissions.require(job, role)
        return self.ledger.rows(
            """SELECT a.* FROM approvals a WHERE job=? AND state='pending'
               AND (expires_at IS NULL OR expires_at>?)
               AND NOT EXISTS (SELECT 1 FROM decisions WHERE approval=a.id AND agent=?)
               ORDER BY a.id""",
            job,
            now(),
            rule["voters"][role],
        )

    def _votes(self, request):
        votes = self.ledger.rows("SELECT * FROM decisions WHERE approval=?", request)
        for vote in votes:
            _, rule = self.permissions.require(vote["job"], vote["role"])
            if (
                rule["voters"][vote["role"]] != vote["agent"]
                or PermissionManager.delegation_id(rule, vote["role"]) != vote["delegation"]
            ):
                raise ValueError("判断時の決裁権または委譲が失効しています。")
        return votes

    def withdraw(self, request, role, reason):
        row = self._request(request)
        self.permissions.require(row["job"], role, original=True)
        if row["state"] not in ("pending", "approved") or not reason.strip():
            raise ValueError("取り下げ可能な依頼と理由が必要です。")
        self.db.execute("UPDATE approvals SET state='withdrawn' WHERE id=?", (request,))
        owner = self.ledger.workflow_owner(row["job"])
        sid = self.ledger.open_session(
            self.ledger._job(row["job"])["project"], owner["approver_agent"]
        )["id"]
        self.ledger.attach(row["job"], sid)
        self.ledger._record(row["job"], sid, "withdrawal", "approval", note=f"{request}: {reason}")
        self.ledger.close_session(sid)

    def resolve_approval(self, request, role, accepted, reason, *, evidence=()):
        row = self._request(request)
        job = row["job"]
        _, rule = self.permissions.require(job, role)
        if row["state"] != "pending" or (row["expires_at"] and now() >= row["expires_at"]):
            raise ValueError("承認依頼は確定済みまたは期限切れです。")
        if type(accepted) is not bool:
            raise ValueError("採否が必要です。")
        votes = self._votes(request)
        if any(v["role"] == role or v["agent"] == rule["voters"][role] for v in votes):
            raise ValueError(f"{role} は投票済みです。")
        DecisionManager(self.ledger)._record(
            job, role, "accept" if accepted else "reject", reason, evidence, request
        )
        count = 1 if rule["rule"] == "single" else len(rule["voters"])
        threshold = count if rule["rule"] == "unanimous" else count // 2 + 1
        yes = sum(v["kind"] == "accept" for v in votes) + accepted
        if yes < threshold <= yes + count - len(votes) - 1:
            return "pending"
        state = "approved" if yes >= threshold else "rejected"
        self.db.execute(
            "UPDATE approvals SET state=?,resolved_at=? WHERE id=?", (state, now(), request)
        )
        return state

    def consume(self, request, target, use_id, *, local=False, actor="core"):
        row = self._request(request)
        if (
            not isinstance(use_id, str)
            or row["attempt"] != target.attempt
            or not use_id.strip()
            or (row["job"], row["operation"], row["target"])
            != (target.job, target.operation, target.digest)
        ):
            raise ValueError("承認対象または行使 ID が一致しません。")
        prior = self.db.execute("SELECT * FROM approval_uses WHERE id=?", (use_id,)).fetchone()
        if prior:
            if prior["approval"] != request:
                raise ValueError("別の承認に使われた行使 ID です。")
            if prior["state"] == "unknown":
                raise OnHold("結果不明のため照合してください。")
            return False
        self.permissions.check_state(target.job)
        if row["state"] != "approved" or (row["expires_at"] and now() >= row["expires_at"]):
            raise ValueError("有効な未使用の承認が必要です。")
        if not self._votes(request):
            raise ValueError("判断記録がありません。")
        self.db.execute("UPDATE approvals SET state='used' WHERE id=?", (request,))
        self.db.execute(
            """INSERT INTO approval_uses(id,approval,state,started_at,finished_at)
               VALUES (?,?,?,?,?)""",
            (use_id, request, "completed" if local else "unknown", now(), now() if local else None),
        )
        if not local:
            self.ledger._record(target.job, None, "dispatch", "unknown", actor=actor)
        return True

    def reconcile(self, use_id, role, completed, evidence):
        row = self.db.execute(
            """SELECT a.job FROM approval_uses u JOIN approvals a ON a.id=u.approval
               WHERE u.id=? AND u.state='unknown'""",
            (use_id,),
        ).fetchone()
        if not row or not evidence.strip() or type(completed) is not bool:
            raise ValueError("照合対象・結果・根拠を確認してください。")
        owner = self.ledger.workflow_owner(row["job"])
        from .organization import Organization
        from .workflows import Team

        org = Organization.load(self.ledger.org.root)
        team = Team.load(org, owner["team"])
        if role != team.approver:
            raise ValueError("現在の責任者が照合してください。")
        self._finish(use_id, completed, team.agent(org, role), evidence)

    def _finish(self, use_id, completed, actor, evidence):
        result = self.db.execute(
            """UPDATE approval_uses SET state=?,finished_at=?,checked_by=?,evidence=?
               WHERE id=? AND state='unknown'""",
            ("completed" if completed else "failed", now(), actor, evidence, use_id),
        )
        if result.rowcount != 1:
            raise ValueError("照合済みか、行使記録がありません。")
        job = self.db.execute(
            """SELECT a.job FROM approval_uses u JOIN approvals a ON u.approval=a.id
               WHERE u.id=?""",
            (use_id,),
        ).fetchone()[0]
        self.ledger._record(job, None, "use_confirmed", "approval", actor=actor)
