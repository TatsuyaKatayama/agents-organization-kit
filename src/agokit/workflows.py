"""Trusted Python workflows with team-scoped requests, reviews and child jobs."""

import json
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import checkpoints, continuity, coordination, diagnostics, directory
from .dependencies import DependencyHold, build, sha
from .dependencies import check as dependency_check
from .deployment import Deployment, definition
from .designs import ProjectRoute, require_route
from .dispatch import ask
from .execution import ExecutionContext, ToolExecutor, VersionRef
from .history import VersionManager
from .ledger import connect, read_only
from .mediation import WorkflowManager
from .organization import Organization, validate_id
from .permissions import PermissionManager
from .progress import DEFAULT_TIMEOUT

STARTUP_REMOVED = (
    "ctx.startup は廃止しました。配属確認とその結果分岐を外し、"
    "配置は setup、関係者は ctx.organization_lookup で確認してください。"
)


@dataclass(frozen=True)
class Team:
    name: str
    members: dict[str, str]
    proposers: list[str]
    approver: str
    coordination: dict = field(default_factory=dict)
    requests: dict = field(default_factory=dict)

    @classmethod
    def load(cls, org, name):
        data = definition(
            org, "teams", name, {"members", "proposers", "approver"}, {"coordination", "requests"}
        )
        members = data["members"]
        if not isinstance(members, dict) or not members or "secretary" in members:
            raise ValueError("members に役割と配置を指定してください。secretary は予約済みです。")
        for role, target in members.items():
            validate_id(role)
            Deployment.load(org, target, resolve=False)
        roles = {*members, "secretary"}
        proposers = data["proposers"]
        if (
            not isinstance(proposers, list)
            or not proposers
            or any(validate_id(role) not in roles for role in proposers)
        ):
            raise ValueError("起案できる役割を proposers に指定してください。")
        if validate_id(data["approver"]) not in roles:
            raise ValueError("決裁者がチームに存在しません。")
        team = cls(name, **data)
        coordination.validate(org, team)
        return team

    def agent(self, org, role):
        if role == "secretary":
            return org.secretary
        if role not in self.members:
            raise ValueError(f"チームに含まれない役割です: {role}")
        return Deployment.load(org, self.members[role], resolve=False).agent


def project_team(ledger, team, project):
    if ledger.version < 11:
        return team
    row = ledger.db.execute(
        """SELECT d.body FROM adoptions a JOIN organization_designs d
       ON a.name=d.name AND a.revision=d.revision WHERE a.project=? ORDER BY a.id DESC LIMIT 1""",
        (project,),
    ).fetchone()
    if not row:
        return team
    roles = json.loads(row[0])["roles"]
    members = {k: roles.get(k, {}).get("deployment", v) for k, v in team.members.items()}
    effective = replace(team, members=members)
    coordination.validate(ledger.org, effective)
    return effective


def workflow_path(org: Organization, name: str) -> Path:
    from .compiler import published_path

    path = published_path(org, validate_id(name))
    if path:
        return path
    return source_path(org, name)


def source_path(org, name):
    path = org.root / "workflows" / f"{validate_id(name)}.py"
    if not path.is_file() or not path.resolve().is_relative_to(org.root / "workflows"):
        raise ValueError(f"ワークフローがありません: {name}")
    return path


def _deployment(org, team, role):
    if role == "secretary":
        return org.secretary, None
    dep = Deployment.load(org, team.members[role], resolve=False)
    return dep.agent, VersionRef("deployment", dep.name, dep.summary()["revision"])


def _current_team(org, execution):
    """Look up the current assignment without silently switching an active job to a new one."""
    current = Organization.load(org.root)
    team = Team.load(current, execution.team_id)
    if execution.task_refs:
        with read_only(org) as ledger:
            team = project_team(ledger, team, execution.project_id)
    role = execution.role_id
    if current.name != execution.organization_id or (
        role != "secretary" and role not in team.members
    ):
        raise ValueError("組織または担当が変更されています。")
    if _deployment(current, team, role) != (execution.executor_id, execution.deployment_ref):
        raise ValueError("担当者または配置が変更されています。")
    return team


def config_version(org, team):
    fields = vars(team).copy()
    if not team.requests:
        fields.pop("requests")
    config = json.dumps([org.name, org.secretary, fields], sort_keys=True)
    return sha(config.encode())


def _workflow_context(ctx, identity, job, deployment, pinned, attempt):
    def check(execution, operation):
        return PermissionManager.evaluate(execution, operation, org=ctx.org, parent=ctx.execution)

    executor = ToolExecutor(check)
    name, agent = identity["name"], identity["agent"]
    resolved = {
        "job_id": job,
        "request_id": f"workflow-{job}",
        "attempt_id": attempt,
        "session_id": ctx.session,
        "executor_id": agent,
        "role_id": ctx.role,
        "team_id": ctx.team.name,
        "deployment_ref": deployment,
        "workspace_id": ctx.project,
        "timeout": None,
        "task_refs": (ctx.route.task,) if ctx.route else (),
        "version_refs": (
            *pinned,
            VersionRef("workflow", name, identity["version"]),
        ),
    }
    if ctx.execution is not None:
        return executor, executor.child(ctx.execution, name, **resolved)
    return executor, executor.start(
        name,
        organization_id=ctx.org.name,
        requester_id=agent,
        project_id=ctx.project,
        config_version=identity["config"],
        **resolved,
    )


def _files(inputs, outputs, resubmit):
    return {
        k: v
        for k, v in (("inputs", inputs), ("outputs", outputs), ("resubmit", resubmit))
        if v is not None
    }


@dataclass(frozen=True)
class Context:
    org: Organization
    team: Team
    project: str
    role: str
    session: int
    job: int | None
    stack: tuple[str, ...]
    execution: ExecutionContext | None = None
    route: ProjectRoute | None = None

    release: str = ""
    cursor: dict = field(default_factory=dict, compare=False)

    plan: object = None
    node: tuple = ()
    verify_pin: object = None
    service_id: str | None = None
    retry: bool = False
    interrupted: bool = False
    inherit: int | str | None = None
    sources: dict | None = None

    stage = staticmethod(diagnostics.stage)

    def _current(self):
        current = _current_team(self.org, self.execution) if self.execution else self.team
        if self.plan:
            from .ledger import read_only

            with read_only(self.org) as db:
                self.plan.refresh(db)
        return current

    @property
    def workspace(self):
        return self.org.workspace(self.project)

    @property
    def output_workspace(self):
        from .artifacts import WorkspaceManager

        self._current()
        with connect(self.org) as ledger:
            return WorkspaceManager(ledger).resolve_workspace(
                self.job, self.execution.attempt_id, create=True
            )

    def _slot(self):
        index = self.cursor.get("operation", 0) + 1
        self.cursor["operation"] = index
        return f"auto:{index}"

    def organization_lookup(self, query="contacts"):
        """Current role only. Contact discovery never grants permission."""
        from .directory import lookup

        team = self._current()
        with read_only(self.org) as db:
            return lookup(db, team, self.role, query)

    async def startup(self, *args, **kwargs):
        raise ValueError(STARTUP_REMOVED)

    async def consult(
        self,
        role,
        question,
        timeout=DEFAULT_TIMEOUT,
        *,
        source=None,
        refs=(),
        check=None,
        bridge=None,
        inputs=None,
        outputs=None,
        resubmit=None,
        key=None,
    ):
        """Same journal as standard consult, preserving the ACP response envelope."""
        data = {"role": role, "question": question}
        data.update(_files(inputs, outputs, resubmit))
        if source is not None or refs or bridge is not None or timeout != DEFAULT_TIMEOUT:
            data.update(timeout=timeout, source=source, refs=repr(refs), bridge=bridge is not None)
        result = await self._simple(
            "consult",
            data,
            key,
            check=check,
            transport={"timeout": timeout, "source": source, "refs": refs, "bridge": bridge},
        )
        answer = result["answer"]
        if isinstance(answer.get("management"), dict):
            from .registry import ToolResult

            answer["management"] = ToolResult(**answer["management"])
        return answer

    async def instruct(
        self,
        recipient,
        instruction,
        *,
        source=None,
        inputs=None,
        outputs=None,
        resubmit=None,
        key=None,
    ):
        data = {
            "recipient": recipient,
            "instruction": instruction,
            **_files(inputs, outputs, resubmit),
        }
        result = await self._simple("instruction", data, key, source=source)
        return result["report"]

    async def audit(
        self,
        author,
        reviewer,
        artifact,
        conditions,
        *,
        source=None,
        inputs=None,
        outputs=None,
        resubmit=None,
        key=None,
    ):
        return await self._simple(
            "review",
            {
                "author": author,
                "reviewer": reviewer,
                "artifact": artifact,
                "conditions": conditions,
                **_files(inputs, outputs, resubmit),
            },
            key,
            source=source,
        )

    async def meeting(
        self,
        chair,
        members,
        topic,
        *,
        organizer=None,
        recorder=None,
        source=None,
        inputs=None,
        outputs=None,
        resubmit=None,
        key=None,
    ):
        return await self._simple(
            "meeting",
            {
                "chair": chair,
                "members": members,
                "topic": topic,
                "organizer": organizer or self.role,
                "recorder": recorder or chair,
                **_files(inputs, outputs, resubmit),
            },
            key,
            source=source,
        )

    async def _simple(self, name, inputs, key, **options):
        return await self._standard(key or self._slot(), name, inputs, simple=True, **options)

    async def _ask(
        self,
        role,
        question,
        timeout=DEFAULT_TIMEOUT,
        *,
        source=None,
        refs=(),
        check=None,
        bridge=None,
        relation="consult",
        operation="consult",
        participants=None,
    ):
        current = self._current()
        coordination.allow(current, relation, self.role, role)
        if role not in self.team.members:
            raise ValueError(f"依頼先がチームにありません: {role}")
        if current.members.get(role) != self.team.members[role]:
            raise ValueError("相談先の配置が変更されています。")

        def authorize(actor, operation, scope):
            from .execution import Access
            from .mediation import require

            sender = self.execution.executor_id
            if operation == "read":
                project, ref = scope
                require(check, sender, "consult", (project, actor, "consult"))
                require(check, sender, "read", scope)
                require(check, sender, "share", (project, ref, actor, "consult"))
            require(check, actor, operation, scope)
            return Access.ALLOW

        if self.route:
            with connect(self.org) as ledger:
                self.route.resolve(ledger, role, self.team.members[role])
        return await ask(
            self.org,
            self.team.members[role],
            self.project,
            question,
            parent=self.job,
            parent_deadline=self.execution.deadline if self.execution else None,
            timeout=timeout,
            source=source,
            refs=refs,
            check=authorize,
            route=self.route,
            route_role=role,
            contacts=directory.participants(
                self.org, current, self.role, role, operation, participants or {}
            ),
            bridge=bridge,
        )

    def gate(self, key, contract, text):
        from .workflow_gate import enter

        self._current()
        return enter(self, key, contract, text)

    async def run(self, name, task, *, role=None, subtask=None, resume=None):
        current = self._current()
        if role is None or role == self.role:
            return await _execute(self, name, task, subtask, resume, self.release)
        coordination.allow(current, "delegate", self.role, role)
        agent = self.team.agent(self.org, role)
        with connect(self.org) as db:
            sid = db.open_session(self.project, agent)["id"]
        try:
            return await _execute(
                replace(self, role=role, session=sid), name, task, subtask, resume, self.release
            )
        finally:
            with connect(self.org) as db:
                db.close_session(sid)

    async def standard(
        self, key, name, inputs, *, operations=None, authorize=None, check=None, source=None
    ):
        if self.plan:
            self.plan.allow(self.node, "standard", name, self.role, self.node[2], inputs)
        return await self._standard(
            key,
            name,
            inputs,
            operations=operations,
            authorize=authorize,
            check=check,
            source=source,
        )

    async def _standard(
        self,
        key,
        name,
        inputs,
        *,
        operations=None,
        authorize=None,
        check=None,
        transport=None,
        source=None,
        simple=False,
    ):
        from .library_adapters import for_context
        from .service_runtime import context_policy

        self._current()
        checkpoints.boundary(self, f"before:{key}")
        policy = authorize or context_policy(self)

        def guarded(actor, op, data):
            if authorize:
                self._current()
            return policy(actor, op, data)

        lib = for_context(
            self,
            authorize=guarded,
            operations=operations or {},
            check=check,
            transport=transport,
            inputs=inputs,
        )
        run_key = f"{self.job}:{key}"
        with continuity.select(run_key, source):
            result = await lib.run(run_key, name, inputs)
        if continuity.current():
            with read_only(self.org) as db:
                result = {
                    **result,
                    "sessions": continuity.latest(db, self.project, continuity.current()),
                }
        if lib.dispatch_error is not None:
            raise lib.dispatch_error
        checkpoints.boundary(self, f"after:{key}")
        if simple and result["state"] != "completed":
            from .execution import OnHold

            if result.get("code"):
                code = result["code"]
                raise continuity.ContinuationError(
                    code, result["reason"].removeprefix(code + ": ")
                ) from lib.failure
            raise OnHold(
                result.get("reason") or f"{name} {result['state']} {result.get('step', '')}"
            ) from lib.failure
        return result

    def note(self, text, artifact=None):
        self._current()
        with connect(self.org) as db:
            db.update_job(self.job, self.session, "running", note=text, artifact=artifact)

    def tool(self, name, timeout=120):
        from .environments import run_tool

        self._current()
        if self.role not in self.team.members:
            raise ValueError("業務ツールには配置済みの担当者が必要です。")
        return run_tool(
            self.org,
            self.team.members[self.role],
            name,
            self.project,
            timeout,
            self.job,
            route=self.route,
            route_role=self.role,
        )

    def review(self, child, accepted, reason):
        """Record a decision by the current role, never by the requested worker."""
        self._current()
        return decide(self.org, child, self.role, accepted, reason, parent=self.job)


decide = coordination.vote


async def _execute(ctx, name, task, subtask=None, resume=None, release="", *, builtin=False):
    from .intake import activity

    with activity(
        ctx.org, "workflow", [ctx.project, ctx.role, ctx.team.name, ctx.job, name, task, subtask]
    ):
        return await _run_step(ctx, name, task, subtask, resume, release, builtin)


async def _run_step(ctx, name, task, subtask, resume=None, release="", builtin=False):
    from .compiler import load_entry
    from .generated import GeneratedContext

    validate_id(name)
    with connect(ctx.org) as db:
        if builtin:
            from . import workflow_gate

            path = Path(workflow_gate.__file__)
            manifest, entry, content = None, workflow_gate.standard_entry, path.read_bytes()

        agent = db._active(ctx.session)["agent"]
        scope = WorkflowManager(db).check_path(
            ctx.project,
            ctx.job,
            ctx.execution.attempt_id if ctx.execution else None,
            agent,
            name,
            subtask,
        )
        plan = ctx.plan
        if not builtin:
            if plan:
                plan.allow(ctx.node, "workflow", name, ctx.role, scope)
                plan.refresh(db)
            else:
                plan = build(db, ctx.org, name, ctx.team, ctx.project, ctx.role)
            manifest, entry, path, content = load_entry(db, ctx, name)
            if manifest:
                from .run_store import digest

                dependency_check(
                    plan.signatures[name][1] == digest(manifest), "公開版の変更 " + name
                )
        version = sha(content)
        if not builtin:
            dependency_check(plan.files.get(name) == version, "DEPENDENCY_CHANGED " + name)
        if ctx.verify_pin:
            ctx.verify_pin(db)
        from .intake import bind

        if ctx.org.home and ctx.role != "secretary":
            from .runtime import DeploymentManager

            DeploymentManager(db).current(Deployment.load(ctx.org, ctx.team.members[ctx.role]))

        require_route(db, ctx.project, ctx.route)
        pinned = ctx.route.refs(db) if ctx.route else ()
        if ctx.route:
            ctx.route.verify_approver(db, ctx.team)
        if ctx.route and ctx.role != "secretary":
            ctx.route.verify(db, ctx.role, Deployment.load(ctx.org, ctx.team.members[ctx.role]))
        # Link nested calls before execution so a process interruption never
        # allocates a second child for the same slot.
        child_key = None
        if ctx.job is not None and not builtin:
            from .run_store import digest

            child_key = "child-run:" + ctx._slot()
            signature = digest([name, ctx.role, scope, version, task])
            cached = json.loads(checkpoints.get(db, ctx.job)["history"]).get(child_key)
            if cached:
                dependency_check(
                    cached["signature"] == signature and resume in (None, cached["job"]),
                    "子手順の再開条件不一致",
                )
                resume = cached["job"]
                child = checkpoints.get(db, resume)
                finished = json.loads(child["history"]).get("workflow-result")
                if finished:
                    return finished
                if not child["pending"]:
                    raise ValueError("子手順の状態を確認してください")
        job = (
            resume
            if resume is not None
            else db.create_job(
                name,
                ctx.session,
                ctx.job,
                workflow=True,
                tasks=(ctx.route.task,) if ctx.route else (),
            )["id"]
        )
        if child_key and resume is None:
            checkpoints.remember(db, ctx.job, child_key, {"job": job, "signature": signature})
        checkpoints.schema(db.db)
        deployment = _deployment(ctx.org, ctx.team, ctx.role)
        identity = {
            **({"dependencies": plan.pin, "graph": plan.records} if plan else {}),
            "name": name,
            "team": ctx.team.name,
            "project": ctx.project,
            "role": ctx.role,
            "parent": ctx.job,
            "scope": scope,
            "agent": agent,
            "config": config_version(ctx.org, ctx.team),
            "version": version,
            "candidate": manifest["candidate"] if manifest else None,
            "task": sha(task.encode()),
            "refs": repr(pinned),
            "deployment": repr(deployment),
        }
        if builtin:
            identity["builtin"] = True
        interrupted = False
        if resume is not None:
            interrupted = (
                json.loads(checkpoints.get(db, job)["pending"] or "{}").get("kind") == "process"
            )
            if ctx.retry and ctx.job is None:
                checkpoints.retry(db, job, identity)
            else:
                checkpoints.restore(db, job, identity, release)
            db.attach(job, ctx.session)
        else:
            db.db.execute(
                "INSERT INTO workflow_boundaries(job,identity) VALUES(?,?)",
                (job, json.dumps(identity)),
            )
            if ctx.job is None and not builtin:
                checkpoints.remember(
                    db, job, "retry-config", ctx.org.root.name if ctx.org.home else "local"
                )
            if manifest:
                db.db.execute("""CREATE TABLE IF NOT EXISTS generated_runs(
                    job INTEGER PRIMARY KEY REFERENCES jobs, candidate TEXT NOT NULL)""")
                db.db.execute(
                    "INSERT INTO generated_runs VALUES (?,?)", (job, manifest["candidate"])
                )
            db.db.execute("INSERT INTO workflow_scopes VALUES (?,?,?,?)", (job, scope, agent, name))
        bind(db, job)
        attempt = db._job(job)["current_attempt"]
        scope_id = continuity.current() or f"job:{job}"
        if attempt > 1:
            prior = db.db.execute(
                "SELECT scope FROM workflow_sessions WHERE job=? AND project=?", (job, ctx.project)
            ).fetchone()
            if prior:
                scope_id = prior[0]
        continuity.prepare(db, ctx.project, scope_id, ctx.inherit, ctx.sources)
        if ctx.service_id and ctx.job is None:
            db.db.execute("UPDATE workflow_sessions SET job=? WHERE scope=?", (job, scope_id))
        executor, execution = _workflow_context(ctx, identity, job, deployment[1], pinned, attempt)
        if resume is None:
            refs = [
                *execution.version_refs,
                VersionRef("config", ctx.team.name, execution.config_version),
                VersionRef("input", name, identity["task"]),
            ]
            if execution.deployment_ref:
                refs.append(execution.deployment_ref)
            VersionManager(db).capture_snapshot(job, execution.attempt_id, refs)
            db.db.execute(
                "UPDATE attempts SET call_path=? WHERE job=? AND attempt=?",
                (json.dumps(execution.call_path), job, execution.attempt_id),
            )
            db.db.execute(
                "INSERT INTO workflow_runs VALUES (?,?,?,?,?,?)",
                (
                    job,
                    name,
                    ctx.team.name,
                    ctx.role,
                    ctx.team.approver,
                    ctx.team.agent(ctx.org, ctx.team.approver),
                ),
            )
            if ctx.job is None:
                coordination.snapshot(db, ctx.team, job)
        if (
            ctx.service_id
            and ctx.job is None
            and not db.db.execute(
                "UPDATE service_runs SET resume=? WHERE id=? AND state='running' AND (resume IS NULL OR resume=?)",
                (job, ctx.service_id, job),
            ).rowcount
        ):
            raise ValueError("委託先が変更されています")
        db.update_job(job, ctx.session, "running")
    try:
        if manifest is None and not builtin:
            namespace = {"__file__": str(path), "__name__": "<run_path>", "__package__": ""}
            exec(compile(content, str(path), "exec"), namespace)  # noqa: S102
            entry = namespace.get("run")
        if not callable(entry):
            raise TypeError("async def run(ctx, task) を定義してください。")

        def invoke(metadata, task):
            inner = replace(
                ctx,
                job=job,
                stack=metadata.call_path,
                execution=metadata,
                release=release,
                cursor={},
                interrupted=interrupted,
                plan=plan,
                node=(name, ctx.role, scope),
            )
            return entry(GeneratedContext(inner, manifest) if manifest else inner, task)

        with continuity.activate(scope_id), diagnostics.target(job=job):
            result = await executor.execute(execution, invoke, task=task)
        if not isinstance(result, str):
            raise TypeError("ワークフローの戻り値は文字列にしてください。")
        executor.authorize(execution, name)
        with connect(ctx.org) as db:
            require_route(db, ctx.project, ctx.route)
            if ctx.route:
                ctx.route.verify_approver(db, ctx.team)
            db.update_job(job, ctx.session, "completed" if builtin else "approval")
            sessions = continuity.latest(db, ctx.project, scope_id)
            if child_key:
                checkpoints.remember(
                    db,
                    job,
                    "workflow-result",
                    {"job": job, "state": "approval", "response": result},
                )
    except checkpoints.Parked:
        with connect(ctx.org) as db:
            event = json.loads(checkpoints.get(db, job)["pending"])
            return {
                "job": job,
                "state": "suspended" if db._job(job)["state"] == "suspended" else "waiting",
                "response": event["kind"],
                "event": event["id"],
            }
    except BaseException as exc:
        with connect(ctx.org) as db:
            diagnostics.record(db, exc, "workflow", job=job)
            from .reconciliation import has_unresolved_effects

            uncertain = not isinstance(exc, Exception) or has_unresolved_effects(db, job)
            state = "unknown" if uncertain else "waiting" if db.has_open_children(job) else "failed"
            db._record(
                job,
                ctx.session,
                "workflow_unknown" if uncertain else "workflow_error",
                state,
                note=type(exc).__name__,
            )
        if isinstance(exc, (DependencyHold, continuity.ContinuationError)) or not isinstance(
            exc, Exception
        ):
            raise
        raise ValueError(f"ジョブ {job} ({name}) の実行エラー: {exc}") from exc
    return {
        "job": job,
        "state": "completed" if builtin else "approval",
        "response": result,
        **({"sessions": sessions} if sessions else {}),
    }


async def run_workflow(
    org,
    name,
    project,
    team,
    task,
    role="secretary",
    *,
    task_id=None,
    check=None,
    artifacts=(),
    purpose="execute",
    resume=None,
    release="",
    retry=None,
    _builtin=False,
    _verify_pin=None,
    _service_id=None,
    inherit=None,
    sources=None,
):
    if retry is not None:
        if resume is not None or _builtin or _service_id or release:
            raise ValueError("再試行と再開は併用できません")
        resume = retry
    group = Team.load(org, team)
    if role not in group.proposers:
        raise ValueError(f"{role} に起案権がありません。")
    with connect(org) as db:
        from .intake import gate

        gate(db)
        route = ProjectRoute.current(db, project, task_id, check, artifacts, purpose)
        if task_id and not route:
            raise ValueError("タスクの設計案が採用されていません。")
        group = project_team(db, group, project)
        if resume is not None and (inherit is not None or sources):
            raise ValueError("再開時は保存済みの継続先を使用します")
        if set(continuity.mapping(sources)) - set(group.members):
            raise ValueError("継続先の役割がチームにありません")
        sid = db.open_session(project, group.agent(org, role))["id"]
    try:
        return await _execute(
            Context(
                org,
                group,
                project,
                role,
                sid,
                None,
                (),
                route=route,
                verify_pin=_verify_pin,
                service_id=_service_id,
                retry=retry is not None,
                inherit=inherit,
                sources=sources,
            ),
            name,
            task,
            resume=resume,
            release=release,
            builtin=_builtin,
        )
    finally:
        with connect(org) as db:
            db.close_session(sid)
