"""One ACP turn per CLI invocation. No transaction spans a network or process wait."""

import asyncio
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic

from acp import PROTOCOL_VERSION, spawn_agent_process
from acp.schema import (
    AgentMessageChunk,
    AllowedOutcome,
    DeniedOutcome,
    RequestPermissionResponse,
    TextContentBlock,
    UsageUpdate,
)

from . import conversation, harness, models, progress, usage, wsl
from .continuity import ContinuationError
from .deployment import Deployment
from .environments import require_environment
from .ledger import connect
from .metering import BeforeSend, Meter, ResponseOverflow, bounded_prompt
from .organization import Organization
from .tool_usage import Calls


@asynccontextmanager
async def _turn_process(client, *args, **kwargs):
    """Only separate teardown errors after the turn body returned normally."""
    finished = False
    try:
        async with spawn_agent_process(client, *args, **kwargs) as (conn, process):
            yield conn
            finished = True
    except Exception as exc:
        if not finished:
            raise
        if isinstance(exc, ProcessLookupError) and process.returncode is not None:
            return
        client.usage["shutdown_warning"] = type(exc).__name__


class ActivityClient:
    def __init__(self, org, session, job):
        self.org = org
        self.session = session
        self.job = job
        self.external_id = None
        self.meter = Meter()
        self.chunks = []
        self.messages = {}
        self.phases = {}
        self.tool_count = 0
        self.last_tool = {}
        self.progress = []
        self.selection = {}
        self.business_task = None
        self.attempted = False
        self.restricted = False
        self.deadline = None
        self.previous = None
        self.last_sample = monotonic()
        self.usage = {}
        self.mode = "new"
        self.restore_id = None
        self.bridge = None
        self.check = None
        self.route = None
        self.calls = Calls()
        self.permission_ambiguous = False
        self.connection = None
        self.contacts = None

    async def auth_status_update(self, state, **kwargs):
        self.record("auth_status_update")

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        if session_id and session_id == self.external_id and not self.permission_ambiguous:
            once = [opt.option_id for opt in options if opt.kind == "allow_once"]
            # KAS also transports questions (cancel / keep-iterating) as allow_once.
            if len(once) > 1 or any(key in ("cancel", "keep-iterating") for key in once):
                self.calls.question(tool_call)
                self.permission_ambiguous = True
                self.record("permission_ambiguous")
                if self.connection is not None:
                    await self.connection.cancel(session_id=session_id)
            elif once:
                self.record("permission_allowed_once")
                return RequestPermissionResponse(outcome=AllowedOutcome(option_id=once[0]))
            else:
                self.record("permission_cancelled")
        return RequestPermissionResponse(outcome=DeniedOutcome())

    def record(self, kind):
        with connect(self.org) as ledger:
            ledger.activity(self.job, self.session, kind)
        self.previous = kind
        self.last_sample = monotonic()

    async def prompt(self, conn, text, org, event):
        # Business calls and multi-turn probes share the same turn boundaries.
        self.chunks.clear()
        self.messages.clear()
        self.phases.clear()
        self.last_tool.clear()
        self.progress.clear()
        self.selection.clear()
        self.tool_count = 0
        self.attempted = True
        result = await bounded_prompt(self, conn, text, org, event)
        self.select_answer()
        return result

    def receive_text(self, update):
        before = len(self.chunks)
        self.meter.accept(update.content.text, self.chunks)
        if len(self.chunks) <= before:
            return
        phase = harness.message_phase(update.field_meta or {})
        # With no message ID, a new tool invocation closes the current text.
        key = (update.message_id, None) if update.message_id else (None, (self.tool_count, phase))
        self.messages.setdefault(key, []).append(self.chunks[-1])
        self.last_tool[key] = self.tool_count
        if phase:
            self.phases[key] = phase

    def select_answer(self):
        if self.meter.overflow.is_set():
            self.messages.clear()
            self.phases.clear()
            return
        # Prefer an explicit final, then an identified message, then plain text.
        # A tool status update alone never ends a message.
        answer = None
        method = "missing"
        for key in reversed(self.messages):
            phase = self.phases.get(key)
            if phase == "final_answer":
                answer, method = key, "final_answer"
                break
            if phase == "commentary" or self.last_tool[key] != self.tool_count:
                continue
            if key[0] and method != "message_id":
                answer, method = key, "message_id"
            elif answer is None:
                answer, method = key, "tool_boundary" if self.tool_count else "stream"
        self.progress = ["".join(parts) for key, parts in self.messages.items() if key != answer]
        self.chunks = self.messages.get(answer, [])
        self.selection = {
            "method": method,
            "tool_calls": self.tool_count,
            "messages": len(self.messages),
            "answer_chars": sum(map(len, self.chunks)),
            "progress_chars": sum(map(len, self.progress)),
        }
        self.messages.clear()
        self.phases.clear()
        self.last_tool.clear()

    async def session_update(self, session_id, update, **kwargs):
        if session_id != self.external_id:
            return
        if self.attempted and update.session_update in ("tool_call", "tool_call_update"):
            if update.session_update == "tool_call" and not self.meter.closed:
                self.tool_count += 1
            self.calls.observe(update)
        models.observe(self, update)
        meta = getattr(update, "field_meta", None) or {}
        self.meter.metadata(meta.get("kiro"), self.usage)
        if isinstance(update, UsageUpdate):
            self.usage["context"] = {"used": update.used, "size": update.size}
            self.usage["context_remaining"] = max(0, update.size - update.used)
            if update.cost is not None:
                self.usage["cost"] = update.cost.model_dump(include={"amount", "currency"})
        if (
            self.attempted
            and isinstance(update, AgentMessageChunk)
            and isinstance(update.content, TextContentBlock)
        ):
            self.receive_text(update)
        # Keep update types, never raw reasoning, tool data or response text.
        # Sample a continuous stream without a database transaction per token.
        kind = update.session_update
        if (
            kind != self.previous
            or not kind.endswith("_chunk")
            or monotonic() - self.last_sample >= 1
        ):
            self.record(kind)


async def turn(client: ActivityClient, deployment: Deployment, cwd: Path, task: str):
    client.connection_stage = "wait"
    try:
        async with wsl.connecting(client.org, deployment) as connected:
            return await _turn(client, deployment, cwd, task, connected)
    except (Exception, asyncio.CancelledError) as exc:
        if client.connection_stage:
            stage = getattr(exc, "stage", None) or client.connection_stage
            client.usage["connection_failure"] = harness.failure(stage, exc)
        raise


async def _turn(client, deployment, cwd, task, connected):
    native = deployment.native
    if deployment.delivery:
        from .delivery import ensure, preflight

        client.connection_stage = "preflight"
        try:
            path, workspace = await asyncio.to_thread(preflight, client.org, deployment, cwd.name)
        except harness.HarnessError:
            raise
        except ValueError as exc:
            raise harness.HarnessError(str(exc)) from exc
    client.connection_stage = "workspace"
    argv, agent_cwd = deployment.command, str(cwd)
    project = None
    if native:
        argv, agent_cwd = await asyncio.to_thread(harness.launch_role, deployment, workspace, path)
        project = str(workspace)
        if not deployment.remote and not wsl.distribution(deployment.command):
            cwd = Path(agent_cwd)
    elif deployment.remote:
        from .hosts import launch

        argv, agent_cwd = await asyncio.to_thread(launch, deployment.remote, argv, cwd.name)
    elif wsl.distribution(argv):
        if deployment.delivery:
            agent_cwd = str(workspace)
            argv = harness.launch_at(deployment, agent_cwd)
        else:
            argv, agent_cwd = await asyncio.to_thread(wsl.launch, argv, cwd)
    client.connection_stage = "spawn"
    async with _turn_process(
        client,
        *argv,
        cwd=cwd,
        use_unstable_protocol=True,  # SDK 1.1 gates auth/status_update behind this flag.
        transport_kwargs={"stderr": asyncio.subprocess.DEVNULL, "limit": 4 * 1024 * 1024},
    ) as conn:
        client.connection_stage = "initialize"
        info = await conn.initialize(protocol_version=PROTOCOL_VERSION)
        if info.protocol_version != PROTOCOL_VERSION:
            raise ValueError("ACP のバージョンが一致しません。")
        with connect(client.org) as ledger:
            usage.verify_turn(ledger, client.session, deployment, client.check)
            if client.route:
                client.route.verify(ledger, client.route_role, deployment)
        client.connection_stage = "restore" if client.restore_id else "new_session"
        if client.restore_id:
            caps = info.agent_capabilities
            args = {"cwd": agent_cwd, "session_id": client.restore_id, "mcp_servers": []}
            if native:
                args["additional_directories"] = [project]
            # Replay notifications from load_session must not become the answer.
            if caps.session_capabilities and caps.session_capabilities.resume is not None:
                client.mode = "resume"
                session = await conn.resume_session(**args)
            elif caps.load_session:
                client.mode = "load"
                session = await conn.load_session(**args)
            else:
                raise RestoreUnsupported(
                    "この接続先は履歴復元に未対応です。--handoff で要約を渡せます。"
                )
            harness.verify_role(session, deployment, native)
            client.external_id = client.restore_id
            prompt = task
        else:
            session = await harness.new_session(
                conn, agent_cwd, deployment, native=native, project=project
            )
            client.external_id = session.session_id
            prompt = deployment.prompt(task, contacts=client.contacts)
        client.connection_stage = "model"
        await models.select(conn, info, session, client, deployment)
        connected()
        client.connection_stage = None
        if deployment.delivery:
            if native:
                prompt = f"案件作業場所: {project}\n{prompt}"
            else:
                prompt = f"配布済み定義の参照先: {path}\n{prompt}"
        if client.usage["model"].get("mismatch"):
            raise models.ModelError("送信前にモデル設定が変更されました。")
        if client.bridge:
            prompt = client.bridge.present(client, deployment, prompt)
        with connect(client.org) as ledger:
            usage.verify_turn(ledger, client.session, deployment, client.check)
            if client.route:
                client.route.verify(ledger, client.route_role, deployment)
            if deployment.delivery:
                ensure(ledger, deployment, path)
            event = f"acp:{client.session}"
            project = ledger._job(client.job)["project"]
            try:
                client.usage["characters"] = client.meter.begin(
                    ledger, deployment.name, event, project, prompt
                )
            except ValueError as exc:
                raise BeforeSend(str(exc)) from exc
            if client.deadline and datetime.now(UTC) >= client.deadline:
                raise TimeoutError
            ledger.bind_acp(client.session, client.external_id)
            conversation.turn(
                ledger,
                project,
                client.session,
                "request",
                client.business_task,
                restricted=client.restricted,
                role=client.route_role,
            )
        result = await client.prompt(conn, prompt, client.org, event)
        if client.usage["model"].get("mismatch"):
            client.chunks.clear()
            return "model_changed"
        if client.permission_ambiguous:
            client.chunks.clear()
            return "permission_ambiguous"
        return result.stop_reason


class RestoreUnsupported(ContinuationError):
    def __init__(self, reason):
        super().__init__("restore_unsupported", reason)


async def resume_session(
    org, source, task, timeout=progress.DEFAULT_TIMEOUT, handoff=None, *, check=None, refs=()
):
    with connect(org) as ledger:
        old = usage.source_info(ledger, source)
    return await ask(
        org,
        old["deployment"],
        old["project"],
        task,
        timeout=timeout,
        source=source,
        handoff=handoff,
        check=check,
        refs=refs,
    )


async def ask(
    org: Organization,
    deployment: str,
    project: str,
    task: str,
    parent: int | None = None,
    timeout: int = progress.DEFAULT_TIMEOUT,
    *,
    parent_deadline=None,
    source: int | None = None,
    handoff: str | None = None,
    check=None,
    refs=(),
    command_id=None,
    route=None,
    route_role=None,
    bridge=None,
    contacts=None,
):
    progress.effective_timeout(timeout, parent_deadline, datetime.now(UTC))
    from .bridge import GuidanceHold
    from .intake import activity, bind

    with activity(
        org, "ask", [deployment, project, task, parent, source, handoff], token=command_id
    ):
        target = Deployment.load(org, deployment)
        require_environment(org, target)
        workspace = org.workspace(project)
        business_task = task
        with connect(org) as ledger:
            from .designs import require_route

            require_route(ledger, project, route)
            if route:
                route.verify(ledger, route_role, target)
            from . import continuity

            source = continuity.resolve(ledger, project, route_role, source)
            session, job, external, mode = usage.begin(
                ledger,
                target,
                project,
                task,
                parent,
                source,
                handoff,
                check=check,
                refs=refs,
                route=route,
            )
            progress.start(ledger, job, target, route, route_role)
            bind(ledger, job)
            if bridge:
                from .jobs import JobManager

                request = JobManager(ledger).attempt(job, 1)["request_id"]
                if bridge.policy is None:
                    task = bridge.prompt(target.name, request, task)
                elif external:
                    raise ValueError("役割別案内は新規セッションが必要です")
                else:
                    ledger.db.execute(
                        "CREATE TABLE IF NOT EXISTS scoped_sessions(session INTEGER PRIMARY KEY REFERENCES sessions)"
                    )
                    ledger.db.execute("INSERT INTO scoped_sessions VALUES(?)", (session,))
            now = datetime.now(UTC)
            timeout = progress.effective_timeout(timeout, parent_deadline, now)
        client = ActivityClient(org, session, job)
        client.contacts = contacts
        client.business_task = business_task
        client.restricted = bool(bridge and bridge.policy is not None)
        client.check = check
        client.route = route
        client.route_role = route_role
        client.restore_id = external
        client.bridge = bridge if bridge and bridge.policy is not None else None
        if bridge:
            client.request = request
        client.mode = mode
        if handoff:
            task = f"引き継ぎ要約\n{handoff}\n\n依頼\n{task}"
        state, reason = "unknown", "interrupted"
        management = None
        business_result = "unknown"
        deadline = client.deadline = now + timedelta(seconds=timeout)
        try:
            with harness.codex_notifications():
                async with asyncio.timeout((deadline - datetime.now(UTC)).total_seconds()):
                    reason = await turn(client, target, workspace, task)
                    response = "".join(client.chunks)
                    if reason == "end_turn":
                        from .dialogue import work_result

                        business_result, response = work_result(response)
                    if reason == "end_turn" and bridge:
                        management = await bridge.handle(
                            org, client, target, "".join(client.chunks), deadline
                        )
            state = {
                "end_turn": "approval",
                "cancelled": "cancelled",
                "permission_ambiguous": "cancelled",
            }.get(reason, "failed")
            if management is not None and management.status == "unknown":
                state = "unknown"
            if state == "approval" and route:
                with connect(org) as ledger:
                    route.verify(ledger, route_role, target)
        except harness.HarnessError:
            state, reason = "failed", "deployment_blocked"
            raise
        except GuidanceHold:
            state, reason = "failed", "guidance_blocked"
            raise
        except models.ModelError:
            state, reason = "failed", "model_blocked"
            raise
        except BeforeSend:
            state, reason = "failed", "budget_blocked"
            raise
        except ResponseOverflow:
            state, reason = "unknown", "character_limit"
            raise
        except wsl.WslError:
            state, reason = "failed", "wsl_workspace"
            raise
        except RestoreUnsupported:
            state, reason = "failed", "unsupported"
            raise
        except TimeoutError as exc:
            reason = "timeout"
            raise ValueError(
                f"ジョブ {job}: {timeout}秒で時間切れ。実行結果は未確認です。"
            ) from exc
        except Exception as exc:
            reason = type(exc).__name__
            state = "failed" if client.external_id is None else "unknown"
            tip = (
                " 復元できない場合は --handoff で要約を渡せます。"
                if external and not client.external_id
                else ""
            )
            if external and not client.external_id:
                raise ContinuationError(
                    "restore_failed", f"ジョブ {job}: ACP履歴の復元失敗 ({reason})。{tip}"
                ) from exc
            raise ValueError(f"ジョブ {job}: ACP 通信に失敗しました ({reason})。{tip}") from exc
        finally:
            with connect(org) as ledger:
                if reason != "end_turn" and (failure := sys.exception()) is not None:
                    from .diagnostics import record

                    record(ledger, failure, "acp", job=job)
                calls = client.calls.summary(state == "cancelled")
                usage.save(
                    ledger,
                    session,
                    client.mode,
                    {
                        **client.usage,
                        "observed_tools": calls,
                        "tool_role": route_role,
                        "work_result": business_result if reason == "end_turn" else "unknown",
                    },
                )
                row = ledger.end_acp(job, session, reason, state)
                if reason == "end_turn":
                    continuity.remember(ledger, project, route_role, session)
                    for index, body in enumerate(client.progress, 1):
                        conversation.turn(
                            ledger,
                            project,
                            session,
                            "progress",
                            body,
                            restricted=client.restricted,
                            role=route_role,
                            sequence=index,
                        )
                conversation.turn(
                    ledger,
                    project,
                    session,
                    "response" if client.attempted else "not_sent",
                    "".join(client.chunks) if reason == "end_turn" and client.chunks else None,
                    **({"selection": client.selection} if reason == "end_turn" else {}),
                    restricted=client.restricted,
                    role=route_role,
                    state=row["state"],
                    reason=reason,
                )
        return {
            "job": job,
            "session": session,
            "source": source,
            "mode": client.mode,
            "usage": client.usage,
            "external_id": client.external_id,
            "state": row["state"],
            "stop_reason": reason,
            "response": response,
            "work_result": business_result,
            **({"management": management} if management is not None else {}),
        }
