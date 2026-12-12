"""One ACP turn per CLI invocation. No transaction spans a network or process wait."""

import asyncio
import logging
from contextlib import contextmanager
from pathlib import Path

from acp import PROTOCOL_VERSION, spawn_agent_process
from acp.exceptions import RequestError
from acp.schema import (
    AgentMessageChunk,
    DeniedOutcome,
    RequestPermissionResponse,
    TextContentBlock,
)

from .deployment import Deployment
from .environments import require_environment
from .ledger import connect
from .organization import Organization


@contextmanager
def codex_notifications():
    # Python SDK 1.1 has no route for this optional Codex status notification.
    # Only ignore its method-not-found log. Never ignore request failures.
    def supported(record):
        return not (
            record.args == ("quota/status_update",)
            and record.exc_info
            and isinstance(record.exc_info[1], RequestError)
            and record.exc_info[1].code == -32601
        )

    logger = logging.getLogger("acp.connection")
    logger.addFilter(supported)
    try:
        yield
    finally:
        logger.removeFilter(supported)


class ActivityClient:
    def __init__(self, org, session, job):
        self.org = org
        self.session = session
        self.job = job
        self.external_id = None
        self.chunks = []
        self.previous = None

    async def auth_status_update(self, state, **kwargs):
        self.record("auth_status_update")

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        if session_id == self.external_id:
            self.record("permission_cancelled")
        return RequestPermissionResponse(outcome=DeniedOutcome())

    def record(self, kind):
        with connect(self.org) as ledger:
            ledger.activity(self.job, self.session, kind)
        self.previous = kind

    async def session_update(self, session_id, update, **kwargs):
        if session_id != self.external_id:
            return
        if isinstance(update, AgentMessageChunk) and isinstance(update.content, TextContentBlock):
            self.chunks.append(update.content.text)
        # Keep update types, never raw reasoning, tool data or response text.
        kind = update.session_update
        if kind != self.previous or not kind.endswith("_chunk"):
            self.record(kind)


async def turn(client: ActivityClient, deployment: Deployment, cwd: Path, task: str):
    async with spawn_agent_process(
        client,
        *deployment.command,
        cwd=cwd,
        use_unstable_protocol=True,  # SDK 1.1 gates auth/status_update behind this flag.
        transport_kwargs={"stderr": asyncio.subprocess.DEVNULL, "limit": 4 * 1024 * 1024},
    ) as (conn, _process):
        info = await conn.initialize(protocol_version=PROTOCOL_VERSION)
        if info.protocol_version != PROTOCOL_VERSION:
            raise ValueError("ACP のバージョンが一致しません。")
        session = await conn.new_session(cwd=str(cwd), mcp_servers=[])
        client.external_id = session.session_id
        with connect(client.org) as ledger:
            ledger.bind_acp(client.session, client.external_id)
        result = await conn.prompt(
            session_id=session.session_id, prompt=[TextContentBlock(text=deployment.prompt(task))]
        )
        return result.stop_reason


async def ask(
    org: Organization,
    deployment: str,
    project: str,
    task: str,
    parent: int | None = None,
    timeout: int = 120,
):
    if timeout < 1:
        raise ValueError("タイムアウトは1秒以上で指定してください。")
    target = Deployment.load(org, deployment)
    require_environment(org, target)
    workspace = org.workspace(project)
    with connect(org) as ledger:
        session, job = ledger.begin_acp(project, target, task, parent)
    client = ActivityClient(org, session, job)
    state, reason = "unknown", "interrupted"
    try:
        with codex_notifications():
            async with asyncio.timeout(timeout):
                reason = await turn(client, target, workspace, task)
        state = {"end_turn": "approval", "cancelled": "cancelled"}.get(reason, "failed")
    except TimeoutError as exc:
        reason = "timeout"
        raise ValueError(f"ジョブ {job}: {timeout}秒で時間切れ。実行結果は未確認です。") from exc
    except Exception as exc:
        reason = type(exc).__name__
        state = "failed" if client.external_id is None else "unknown"
        raise ValueError(f"ジョブ {job}: ACP 通信に失敗しました ({reason})。") from exc
    finally:
        with connect(org) as ledger:
            row = ledger.end_acp(job, session, reason, state)
    return {
        "job": job,
        "session": session,
        "external_id": client.external_id,
        "state": row["state"],
        "stop_reason": reason,
        "response": "".join(client.chunks),
    }
