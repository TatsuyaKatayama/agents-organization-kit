"""Immutable, per-call execution metadata. Only trusted core code constructs contexts."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from inspect import isawaitable
from uuid import uuid4


def _required(*values: str) -> None:
    if any(type(value) is not str or not value.strip() for value in values):
        raise ValueError("識別子と版には空でない文字列が必要です。")


@dataclass(frozen=True, slots=True)
class TaskRef:
    analysis_id: str
    analysis_version: str
    task_id: str

    def __post_init__(self):
        _required(self.analysis_id, self.analysis_version, self.task_id)


@dataclass(frozen=True, slots=True)
class VersionRef:
    kind: str
    object_id: str
    version: str

    def __post_init__(self):
        _required(self.kind, self.object_id, self.version)


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecutionContext:
    organization_id: str
    config_version: str
    requester_id: str
    executor_id: str
    call_path: tuple[str, ...]
    deadline: datetime
    team_id: str | None = None
    role_id: str | None = None
    project_id: str | None = None
    purpose_id: str | None = None
    recipient_id: str | None = None
    decision_maker_id: str | None = None
    delegation_refs: tuple[str, ...] = ()
    task_refs: tuple[TaskRef, ...] = ()
    target_refs: tuple[VersionRef, ...] = ()
    version_refs: tuple[VersionRef, ...] = ()
    request_id: str | None = None
    job_id: int | None = None
    attempt_id: int | None = None
    root_job_id: int | None = None
    parent_job_id: int | None = None
    session_id: int | None = None
    deployment_ref: VersionRef | None = None
    workspace_id: str | None = None

    def __post_init__(self):
        _required(self.organization_id, self.config_version, self.requester_id, self.executor_id)
        for value in (
            self.team_id,
            self.role_id,
            self.project_id,
            self.decision_maker_id,
            self.request_id,
            self.workspace_id,
            self.purpose_id,
            self.recipient_id,
        ):
            if value is not None:
                _required(value)
        for name, kind in (
            ("task_refs", TaskRef),
            ("target_refs", VersionRef),
            ("version_refs", VersionRef),
            ("delegation_refs", str),
            ("call_path", str),
        ):
            raw = getattr(self, name)
            if not isinstance(raw, (tuple, list)):
                raise TypeError(f"{name} の参照列が不正です。")
            refs = tuple(raw)
            if any(type(ref) is not kind for ref in refs):
                raise ValueError(f"{name} の参照型が不正です。")
            object.__setattr__(self, name, refs)
        if (
            not self.call_path
            or type(self.deadline) is not datetime
            or self.deadline.utcoffset() is None
        ):
            raise ValueError("呼び出し経路とタイムゾーン付き期限が必要です。")
        versions = {(ref.kind, ref.object_id) for ref in self.version_refs}
        if len(versions) != len(self.version_refs):
            raise ValueError("同じ対象の固定版が重複しています。")
        _required(*self.call_path, *self.delegation_refs)
        if self.deployment_ref is not None and type(self.deployment_ref) is not VersionRef:
            raise ValueError("配置には版付きの参照が必要です。")
        for value in (
            self.job_id,
            self.attempt_id,
            self.root_job_id,
            self.parent_job_id,
            self.session_id,
        ):
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError("ジョブ・試行・セッションの ID は正の整数です。")
        if self.job_id is None:
            if any(
                v is not None
                for v in (self.root_job_id, self.parent_job_id, self.request_id, self.attempt_id)
            ):
                raise ValueError("ジョブのない照会に試行情報は指定できません。")
        elif not (self.root_job_id and self.request_id and self.attempt_id):
            raise ValueError("ジョブにはルート・依頼・試行が必要です。")
        elif (self.parent_job_id is None) != (self.root_job_id == self.job_id) or (
            self.parent_job_id == self.job_id
        ):
            raise ValueError("親子ジョブの関係が不正です。")

    @staticmethod
    def stage(name, *, job=None):
        """Optionally identify a local check and its related job."""
        from .diagnostics import stage

        return stage(name, job=job)

    def history(self) -> dict:
        """Detached metadata only. No business arguments, messages or authorization results."""
        return {**asdict(self), "deadline": self.deadline.isoformat()}


class Access(Enum):
    ALLOW = "allow"
    HOLD = "hold"
    DENY = "deny"


@dataclass(frozen=True, slots=True)
class PermissionResult:
    access: Access
    reasons: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    checked_at: str


class OnHold(ValueError):
    """A prerequisite is unresolved. The operation has not run."""


_RESERVED = {field.name for field in fields(ExecutionContext)} | {
    "ctx",
    "context",
    "execution",
    "permissions",
    "permission",
    "approval",
    "approved",
    "approval_state",
    "approval_id",
    "use_id",
    "authority",
    "executor",
    "requester",
    "decision_maker",
}


class ToolExecutor:
    """Core entry points. The policy reads current state on every check, including resume."""

    def __init__(
        self,
        check: Callable[[ExecutionContext, str], Access | PermissionResult],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._check = check
        self._clock = clock

    def authorize(self, ctx: ExecutionContext, operation: str) -> None:
        _required(operation)
        if ctx.deadline <= self._clock():
            raise TimeoutError("操作の実行期限を過ぎています。")
        result = self._check(ctx, operation)
        reason = ""
        if isinstance(result, PermissionResult):
            reason = " ".join(result.reasons)
            result = result.access
        if result is Access.HOLD:
            raise OnHold(reason or f"{operation} の前提条件を確認できません。")
        if result is not Access.ALLOW:
            raise ValueError(reason or f"{operation} は許可されていません。")

    async def invoke(self, registry, ctx, args, *, org=None, token=None, available=lambda: True):
        from .registry import invoke

        return await invoke(
            self, registry, ctx, args, org=org, token=token, available=available, internal=False
        )

    async def invoke_internal(
        self, registry, ctx, args, *, org=None, token=None, available=lambda: True
    ):
        from .registry import invoke

        return await invoke(
            self, registry, ctx, args, org=org, token=token, available=available, internal=True
        )

    def _deadline(self, timeout: timedelta | None) -> datetime:
        # Legacy Python workflows have no overall time limit.
        return datetime.max.replace(tzinfo=UTC) if timeout is None else self._clock() + timeout

    def start(
        self, operation: str, *, timeout: timedelta | None, job_id: int | None = None, **resolved
    ) -> ExecutionContext:
        """Only resolved core metadata belongs here. A standalone read needs no job."""
        ctx = ExecutionContext(
            call_path=(operation,),
            deadline=self._deadline(timeout),
            job_id=job_id,
            root_job_id=job_id,
            **resolved,
        )
        self.authorize(ctx, operation)
        return ctx

    def child(
        self,
        parent: ExecutionContext,
        operation: str,
        *,
        job_id: int,
        request_id: str,
        timeout: timedelta | None,
        version_refs: tuple[VersionRef, ...] = (),
        **resolved,
    ) -> ExecutionContext:
        if parent.job_id is None or request_id == parent.request_id:
            raise ValueError("子ジョブには親ジョブと新しい依頼が必要です。")
        versions = {(r.kind, r.object_id): r for r in parent.version_refs}
        for ref in version_refs:
            if versions.setdefault((ref.kind, ref.object_id), ref) != ref:
                raise ValueError("子ジョブで固定版を変更できません。")
        ctx = ExecutionContext(
            organization_id=parent.organization_id,
            config_version=parent.config_version,
            project_id=parent.project_id,
            requester_id=parent.executor_id,
            root_job_id=parent.root_job_id,
            parent_job_id=parent.job_id,
            job_id=job_id,
            request_id=request_id,
            version_refs=tuple(versions.values()),
            call_path=(*parent.call_path, operation),
            deadline=min(parent.deadline, self._deadline(timeout)),
            **resolved,
        )
        self.authorize(ctx, operation)
        return ctx

    def resume(
        self, saved: ExecutionContext, *, paused_at: datetime, session_id: int | None = None
    ) -> ExecutionContext:
        """Restore a paused attempt from trusted ledger data, excluding user wait time."""
        now = self._clock()
        if saved.job_id is None or paused_at > now:
            raise ValueError("再開元または停止時刻が不正です。")
        deadline = saved.deadline
        if deadline != datetime.max.replace(tzinfo=UTC):
            deadline = now + (deadline - paused_at)
        ctx = replace(saved, session_id=session_id, deadline=deadline)
        self.authorize(ctx, "resume_job")
        self.authorize(ctx, ctx.call_path[-1])
        return ctx

    def execute(self, ctx: ExecutionContext, handler: Callable, /, **args):
        """Invoke a core-selected handler with business arguments only."""
        if _RESERVED.intersection(args):
            raise ValueError("実行情報・権限・承認は業務引数に指定できません。")
        self.authorize(ctx, ctx.call_path[-1])
        return handler(ctx, **args)

    @staticmethod
    def new_use_id() -> str:
        """Allocate once per intended action, including all notifications of that action."""
        return uuid4().hex

    async def execute_approved(self, org, ctx, approval_id, use_id, handler, /, **args):
        """Reserve before dispatch. Never hold the SQLite writer lock across an external call."""
        from .decisions import ApprovalManager, ApprovalTarget
        from .ledger import connect

        if _RESERVED.intersection(args):
            raise ValueError("実行情報・権限・承認は業務引数に指定できません。")
        with connect(org) as ledger:
            if (
                org.name != ctx.organization_id
                or ledger._job(ctx.job_id)["project"] != ctx.project_id
            ):
                raise ValueError("承認対象の組織・案件が異なります。")
            self.authorize(ctx, ctx.call_path[-1])
            target = ApprovalTarget.for_operation(ctx, args)
            if not ApprovalManager(ledger).consume(
                approval_id, target, use_id, actor=ctx.executor_id
            ):
                return None
        # An exception, cancellation or crash leaves an unresolved use for reconciliation.
        result = handler(ctx, **args)
        if isawaitable(result):
            result = await result
        state = result.get("state") if isinstance(result, dict) else None
        if state is not None and state not in ("completed", "failed", "cancelled"):
            raise OnHold("外部処理が未確定です。行使記録を照合してください。")
        with connect(org) as ledger:
            ApprovalManager(ledger)._finish(
                use_id, state in (None, "completed"), ctx.executor_id, state or "handler_returned"
            )
        return result
