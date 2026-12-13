"""Translate the ACP workspace only for explicit wsl.exe stdio commands."""

import subprocess
from pathlib import Path, PurePosixPath, PureWindowsPath


class WslError(ValueError):
    pass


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
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise WslError(
            f"WSL {argv[2]} の {args[0]} に失敗しました。配布名とパスを確認してください。"
        ) from exc


def probe(argv):
    """Check the Linux executable without running the ACP agent."""
    _query(argv, "/usr/bin/test", "-f", argv[4], "-a", "-x", argv[4])


def launch(argv, workspace: Path):
    remote = _query(argv, "/usr/bin/wslpath", "-a", "-u", str(workspace))
    if not remote.startswith("/") or any(ch in remote for ch in "\r\n\0"):
        raise WslError("WSL 案件パスを変換できません。")
    return [*argv[:3], "--cd", remote, *argv[3:]], remote
