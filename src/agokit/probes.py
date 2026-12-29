"""Explicit ACP tests for a single staged deployment. Never use a production session."""

import asyncio
import hashlib
import re
import shlex
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from acp import PROTOCOL_VERSION, spawn_agent_process

from . import hosts, models, wsl
from .dispatch import ActivityClient
from .harness import codex_notifications, launch_at, new_session
from .metering import bounded_prompt
from .planning import fingerprint

ANSWER = "AGOKIT_OK"


class ProbeClient(ActivityClient):
    def record(self, kind):
        self.previous = kind


def executable_hash(target):
    argv = target.command
    if target.remote:
        ssh, _ = hosts.launch(target.remote, argv, "probe")
        ssh[-1] = "sha256sum -- " + shlex.quote(argv[0])
        try:
            result = subprocess.run(
                ssh, capture_output=True, text=True, timeout=15, check=True
            ).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("接続先で実行ファイルを確認できません。") from exc
    elif wsl.distribution(argv):
        result = wsl._query(argv, "/usr/bin/sha256sum", "--", argv[4])
    else:
        # Also bind scripts passed to an interpreter by absolute path.
        digests = []
        for arg in argv:
            path = Path(arg)
            if path.is_absolute() and path.is_file():
                with path.open("rb") as stream:
                    digests.append(hashlib.file_digest(stream, "sha256").hexdigest())
        if not digests:
            raise ValueError("実行ファイルを確認できません。")
        return fingerprint(digests)
    if not re.match(r"^[a-f0-9]{64} ", result):
        raise ValueError("実行ファイルのハッシュを確認できません。")
    return result[:64]


def launch_test(target, folder):
    argv = target.command
    if target.remote:
        argv, cwd = hosts.launch(target.remote, argv, "agokit-test-" + uuid4().hex)
        # Create only a fresh, private directory beneath the physical registered root.
        root = shlex.quote(target.remote["root"])
        argv[-1] = (
            f'umask 077 && cd -P {root} && test "$(pwd -P)" = {root} && mkdir {shlex.quote(cwd)} || exit 1; '
            + "( "
            + argv[-1]
            + " ); rc=$?; rmdir -- "
            + shlex.quote(cwd)
            + ' 2>/dev/null || true; exit "$rc"'
        )
        return argv, cwd
    if wsl.distribution(argv):
        return wsl.launch(argv, folder)
    return argv, str(folder)


async def probe(target, mode, mark_prompt, *, requested=None, setup_text=None, asset_path=None):
    client = ProbeClient(None, None, None)
    with TemporaryDirectory(prefix="agokit-test-") as directory, codex_notifications():
        cwd = Path(directory).resolve()
        if asset_path and target.native:
            argv, remote = await asyncio.to_thread(launch_at, target, asset_path), asset_path
            if not target.remote and not wsl.distribution(target.command):
                cwd = Path(remote)
        else:
            argv, remote = await asyncio.to_thread(launch_test, target, cwd)
        async with (
            asyncio.timeout(600 if setup_text else 60),
            spawn_agent_process(
                client,
                *argv,
                # WSL uses --cd. Its Windows launcher may retain its own cwd after exit.
                cwd=cwd.parent if wsl.distribution(target.command) else cwd,
                use_unstable_protocol=True,
                transport_kwargs={"stderr": asyncio.subprocess.DEVNULL, "limit": 4194304},
            ) as (conn, _),
        ):
            info = await conn.initialize(protocol_version=PROTOCOL_VERSION)
            if info.protocol_version != PROTOCOL_VERSION:
                raise ValueError("ACP バージョン不一致")
            session = await new_session(
                conn, remote, target, native=target.native if asset_path else None
            )
            client.external_id = session.session_id
            result = await models.select(
                conn, info, session, client, target, listing=mode == "models", requested=requested
            )
            if mode == "models":
                return result
            if client.usage["model"].get("mismatch"):
                return False
            if mode == "connect":
                return True
            text = setup_text or f"Reply with only {ANSWER}"
            org, event = mark_prompt(client, text)
            response = await bounded_prompt(client, conn, text, org, event)
            return (
                not client.usage["model"].get("mismatch")
                and not client.permission_ambiguous
                and response.stop_reason == "end_turn"
                and "".join(client.chunks).strip() == ANSWER
            )


class WorkspaceClient(ProbeClient):
    denied = False

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        response = await super().request_permission(session_id, tool_call, options, **kwargs)
        if session_id == self.external_id and response.outcome.outcome != "selected":
            self.denied = True
        return response


async def probe_workspace(org, target, project, trial, *, read_only=False, asset_path=None):
    """Both turns use a single real session, with the normal permission and metering rules."""
    from .ledger import connect
    from .metering import Meter
    from .organization import validate_id
    from .setup import SetupService

    validate_id(trial)
    root = org.workspace(project)
    argv, remote = target.command, str(root)
    cwd = root
    if target.native:
        from .harness import project_path

        if not asset_path:
            raise ValueError("ハーネスの配置定義を準備してください。")
        remote = str(await asyncio.to_thread(project_path, target, root))
        argv = await asyncio.to_thread(launch_at, target, asset_path)
        if not target.remote and not wsl.distribution(target.command):
            cwd = Path(asset_path)
    elif target.remote:
        argv, remote = await asyncio.to_thread(hosts.launch, target.remote, argv, project)
    elif wsl.distribution(argv):
        argv, remote = await asyncio.to_thread(wsl.launch, argv, root)
    client = WorkspaceClient(None, None, None)
    client.name, client.cwd = target.name, remote
    with codex_notifications():
        async with (
            asyncio.timeout(600),
            spawn_agent_process(
                client,
                *argv,
                cwd=cwd,
                use_unstable_protocol=True,
                transport_kwargs={"stderr": asyncio.subprocess.DEVNULL, "limit": 4194304},
            ) as (conn, _),
        ):
            info = await conn.initialize(protocol_version=PROTOCOL_VERSION)
            if info.protocol_version != PROTOCOL_VERSION:
                raise ValueError("ACP バージョン不一致")
            if target.native:
                session = await new_session(
                    conn, asset_path, target, native=target.native, project=remote
                )
            else:
                session = await conn.new_session(cwd=remote, mcp_servers=[])
            client.external_id = session.session_id
            await models.select(conn, info, session, client, target)
            if client.usage["model"].get("mismatch"):
                raise ValueError("モデル不一致")

            async def turn(text):
                client.chunks.clear()
                client.meter = Meter()
                event = "workspace:" + uuid4().hex
                with connect(org) as db:
                    client.usage["characters"] = client.meter.begin(
                        db, target.name, event, project, text
                    )
                result = await bounded_prompt(client, conn, text, org, event)
                if client.denied:
                    raise PermissionError
                if result.stop_reason != "end_turn" or client.usage["model"].get("mismatch"):
                    raise ValueError("疎通試験未完了")
                return "".join(client.chunks)

            client.turn = turn
            path = f"setup-trials/{target.name}/{trial}"
            dest = root / path
            if dest.resolve() != dest:
                raise ValueError("試験先リンク")
            dest.mkdir(parents=True, exist_ok=False)
            return await SetupService.workspace_trial(
                root,
                path + "/request.md",
                [],
                path + "/result.md",
                {"actor": target.name, "project": project, "id": trial, "read_only": read_only},
                client,
            )
