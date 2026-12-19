"""Read-only evidence checks. External jobs own their workspace and completion markers."""

import asyncio
import hashlib
import json
import os
import re
import subprocess

from . import hosts
from .library import require


def relative(value):
    require(
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,240}", value)
        and all(x not in ("", ".", "..") for x in value.split("/")),
        "監視先の相対パスが不正です",
    )
    return value


def local_path(root, name):
    path = root / relative(name)
    require(path.resolve() == path, "監視先リンクを使用できません")
    return path


def process_exists(pid):
    require(type(pid) is int and 0 < pid < 2**31, "PIDが不正です")
    if os.name == "nt":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            capture_output=True,
            check=True,
            timeout=15,
        ).stdout
        return f'","{pid}",'.encode() in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def remote(profile, project, *argv):
    args, _ = hosts.launch(profile, list(argv), project)
    return subprocess.run(args, timeout=20, capture_output=True, check=True).stdout


def observe(org, project, job, monitor, attempt):
    path = relative(monitor["file"])
    host = monitor.get("host")
    root = org.workspace(project)
    delay = monitor.get("interval", min(600, 5 * 2 ** min(attempt, 7)))
    base = {"job": job, "status": "running", "after": delay, "evidence": path}
    try:
        if host:
            profile = hosts.profile(org, host)
            try:
                raw = remote(profile, project, "head", "-c", "65537", "--", path)
            except subprocess.CalledProcessError as exc:
                if exc.returncode != 1:
                    raise
                # Distinguish a not-yet-created marker from an unreadable existing one.
                remote(profile, project, "test", "!", "-e", path)
                if "pid" in monitor:
                    pid = monitor["pid"]
                    require(type(pid) is int and 0 < pid < 2**31, "PIDが不正です")
                    remote(profile, project, "kill", "-0", str(pid))
                return base
        else:
            target = local_path(root, path)
            if not target.is_file():
                if "pid" in monitor and not process_exists(monitor["pid"]):
                    return {**base, "status": "unknown", "reason": "終了証跡なし"}
                return base
            with target.open("rb") as f:
                raw = f.read(65537)
        require(len(raw) <= 65536, "監視記録が上限を超えました")
        data = json.loads(raw)
        require(isinstance(data, dict) and data.get("job") == job, "別ジョブの観測です")
        state = data.get("status")
        require(state in ("running", "failed", "finished", "stopped"), "状態が不明です")
        for name in ("progress", "estimated_remaining_seconds"):
            if name in data:
                v = data[name]
                require(
                    type(v) in (float, int) and 0 <= v <= (1 if name == "progress" else 1e10),
                    "観測値が不正です",
                )
                base[name] = v
        if state == "finished":
            artifact = relative(monitor["artifact"])
            if host:
                sha = remote(profile, project, "sha256sum", "--", artifact).split()[0].decode()
            else:
                with local_path(root, artifact).open("rb") as f:
                    sha = hashlib.file_digest(f, "sha256").hexdigest()
            require(sha == data.get("sha256"), "成果物のハッシュが不一致です")
            base.update(artifact=artifact, sha256=sha)
        return {**base, "status": state, "after": data.get("next_check_seconds", delay)}
    except (subprocess.SubprocessError, OSError) as exc:
        if isinstance(exc, subprocess.CalledProcessError) and exc.returncode != 255:
            return {**base, "status": "unknown", "reason": "監視先を確認できません"}
        return {**base, "issue": type(exc).__name__, "after": min(600, 5 * 2 ** min(attempt, 7))}
    except (ValueError, KeyError, TypeError) as exc:
        return {**base, "status": "unknown", "reason": str(exc)}


def file_operation(org, project, monitor, attempt):
    async def status(params, key):
        return await asyncio.to_thread(observe, org, project, params["job"], monitor, attempt)

    return status
