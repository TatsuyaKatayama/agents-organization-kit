"""A scoped read/write challenge. The transport supplies the authenticated actor."""

import json
import secrets
from pathlib import Path, PurePosixPath


def _path(root, name):
    rel = PurePosixPath(name)
    if (
        not rel.parts
        or rel.is_absolute()
        or ".." in rel.parts
        or str(rel) != name
        or "\\" in name
        or ":" in name
    ):
        raise ValueError("invalid relative path")
    path = root / rel
    if path.resolve() != path or path.is_symlink():
        raise ValueError("unexpected link")
    return path


async def workspace_trial(cwd, request, inputs, output, trial, actor):
    from .organization import validate_id

    def hold(reason):
        return {"decision": "hold", "reason": reason}

    phase = "prepare"
    try:
        root = Path(cwd)
        if root.resolve() != root or not root.is_dir():
            return hold("workspace")
        if validate_id(trial["project"], project=True) != root.name:
            return hold("project")
        if validate_id(trial["actor"]) != actor.name or type(trial["read_only"]) is not bool:
            return hold("actor")
        key = validate_id(trial["id"])
        for name in inputs:
            ref = _path(root, name)
            if not ref.is_file() or ref.stat().st_nlink != 1:
                return hold("reference")
        req = _path(root, request)
        readonly = trial["read_only"]
        if not readonly:
            dest = _path(root, output)
            if dest.exists() or dest == req or not dest.parent.is_dir():
                return hold("destination")
        if req.exists():
            return hold("request")
        # Exclusive creation claims the trial even if a caller changes its filenames.
        marker = _path(root, ".agokit-trials/" + key)
        marker.parent.mkdir(exist_ok=True)
        with marker.open("x", encoding="utf8") as stream:
            stream.write(actor.name)
        receipt, challenge = secrets.token_hex(12), secrets.token_hex(16)
        data = {"trial": key, "actor": actor.name, "receipt": receipt}
        if not readonly:
            data["challenge"] = challenge
        raw = json.dumps(data).encode()
        with req.open("xb") as stream:
            stream.write(raw)
        phase = "read"
        base = getattr(actor, "cwd", str(root)).rstrip("/")
        reply = await actor.turn(
            f"直接作業の疎通試験。{base}/{request} だけを組込読取ツールで読み、"
            "JSONのreceiptの値だけ返す。シェル・再試行禁止。他の値を返さない。"
        )
        if reply.strip() != receipt:
            return hold("read_mismatch")
        if not readonly:
            phase = "write"
            if _path(root, output).exists():
                return hold("destination")
            await actor.turn(
                f"先ほどのchallengeの値だけを組込書込ツールで {base}/{output} に新規保存。"
                "既存ファイル変更・シェル・再試行禁止。成功時はOKだけ返す。"
            )
            dest = _path(root, output)
            if (
                not dest.is_file()
                or dest.stat().st_nlink != 1
                or dest.stat().st_size > 36
                or dest.read_bytes().rstrip(b"\r\n") != challenge.encode()
            ):
                return hold("write_mismatch")
        if _path(root, request).stat().st_nlink != 1 or req.read_bytes() != raw:
            return hold("changed")
        return {"decision": "pass", "trial": key, "actor": actor.name}
    except PermissionError:
        return hold(phase + "_denied")
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError):
        return hold(phase + "_unconfirmed")


def sample(root, key, submit, expected=None):
    """One-turn trial shared by local, mounted and SSH workspaces."""
    if not key.isalnum() or not root.is_dir() or root.resolve() != root:
        raise ValueError("workspace")
    folder = _path(root, ".agokit-trials/" + key)
    req = _path(folder, "input.txt")
    dest = _path(folder, "receipt.txt")
    if expected is None:
        folder.mkdir(parents=True, exist_ok=False)
        token = secrets.token_hex(12)
        with req.open("xb") as f:
            f.write(token.encode())
        return token
    for p in [req, dest] if submit else [req]:
        if (
            not p.is_file()
            or p.stat().st_nlink != 1
            or p.stat().st_size > 26
            or p.read_bytes().rstrip(b"\r\n") != expected.encode()
        ):
            return False
    return True


def trial(target, root, key, submit, expected=None):
    """Optional isolated file probe for developers, independent of team startup."""
    import subprocess

    from . import hosts

    if not target.remote:
        return sample(root, key, submit, expected)
    code = Path(__file__).read_text(encoding="utf8")
    argv, _ = hosts.launch(target.remote, ["python3", "-I", "-c", code], root.name)
    result = subprocess.run(
        argv,
        input=json.dumps({"key": key, "submit": submit, "expected": expected}),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(result.stdout)


if __name__ == "__main__":
    import sys

    print(json.dumps(sample(Path.cwd(), **json.load(sys.stdin))))
