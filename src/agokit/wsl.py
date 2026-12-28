"""Coordinate WSL connections and translate ACP workspaces."""

import asyncio
import subprocess
from concurrent.futures import Future
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from threading import Lock

_guard = Lock()
_startup_locks = {}
_pending = {}


class WslError(ValueError):
    pass


@asynccontextmanager
async def connecting(org, target):
    """One pending handshake per distribution across an organization's workers."""
    from .intake import claim_file

    distro = None if target.remote else distribution(target.command)
    with ExitStack() as locks:
        if distro:
            while True:
                try:
                    locks.enter_context(claim_file(org, ("wsl-connect", distro.casefold())))
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
        yield locks.close


def distribution(argv):
    if PureWindowsPath(argv[0]).name.casefold() != "wsl.exe":
        return None
    if (
        len(argv) < 5
        or argv[1] not in ("--distribution", "-d")
        or argv[2].startswith("-")
        or argv[3] not in ("--exec", "-e")
        or not PurePosixPath(argv[4]).is_absolute()
    ):
        raise WslError(
            "WSL には wsl.exe --distribution <名前> --exec <Linux 絶対パス> を指定してください。"
        )
    return argv[2]


def _query(argv, *args):
    try:
        result = subprocess.run(
            [*argv[:3], "--exec", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=15,
        )
        return result.stdout.decode("utf-8").rstrip("\r\n")
    except subprocess.TimeoutExpired as exc:
        raise WslError(
            f"WSL {argv[2]} の {args[0]} が {exc.timeout} 秒でタイムアウトしました。"
        ) from exc
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise WslError(
            f"WSL {argv[2]} の {args[0]} に失敗しました。配布名とパスを確認してください。"
        ) from exc


def probe(argv):
    """Check the Linux executable without running the ACP agent."""
    _query(argv, "/usr/bin/test", "-f", argv[4], "-a", "-x", argv[4])


def _workspace(argv, workspace):
    """wslpath also starts a stopped distribution. Only share in-flight translations."""
    distro = argv[2].casefold()
    key = distro, str(workspace)
    with _guard:
        startup = _startup_locks.setdefault(distro, Lock())
        pending = _pending.get(key)
        if pending is None:
            _pending[key] = result = Future()
    if pending is not None:
        return pending.result()
    try:
        with startup:
            remote = _query(argv, "/usr/bin/wslpath", "-a", "-u", str(workspace))
        if not remote.startswith("/") or any(ch in remote for ch in "\r\n\0"):
            raise WslError("WSL 案件パスを変換できません。")
        result.set_result(remote)
        return remote
    except BaseException as exc:
        result.set_exception(exc)
        raise
    finally:
        with _guard:
            del _pending[key]


def launch(argv, workspace: Path):
    remote = _workspace(argv, workspace)
    return [*argv[:3], "--cd", remote, *argv[3:]], remote
