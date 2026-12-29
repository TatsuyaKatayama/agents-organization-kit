"""Standalone receiver. Run once on the target using only Python's standard library."""

import base64
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def role_directory(workspace, key):
    # Keep Windows paths short. The full manifest is always verified.
    return workspace / ".agokit-roles" / key[:24]


def check(folder, manifest):
    found = set()
    for path in folder.rglob("*"):
        if path.is_symlink() or path.resolve() != path:
            raise ValueError("link")
        if path.is_dir():
            continue
        key = path.relative_to(folder).as_posix()
        if (
            key not in manifest
            or not path.is_file()
            or path.stat().st_size != manifest[key]["size"]
        ):
            raise ValueError("file")
        if hashlib.sha256(path.read_bytes()).hexdigest() != manifest[key]["sha256"]:
            raise ValueError("digest")
        found.add(key)
    if found != set(manifest):
        raise ValueError("missing")


def receive(data):
    root = Path(data["root"]) if data["root"] else Path.home()
    if not root.is_absolute() or not root.is_dir() or root.resolve() != root:
        raise ValueError("root")
    key = data["key"]
    if not re.fullmatch("[a-f0-9]{64}", key):
        raise ValueError("key")
    stage = data.get("stage") is True
    parent = root / (".agokit-staging" if stage else ".agokit-assets")
    dest = parent / key
    if parent.is_symlink() or dest.is_symlink() or dest.resolve() != dest:
        raise ValueError("link")
    manifest = data["manifest"]
    for name in manifest:
        if not re.fullmatch(
            r"(?:AGENTS\.md|CLAUDE\.md|\.kiro/agents/[\w-]+\.json|\.(?:agents|claude)/skills/[\w-]+/SKILL\.md|agents/[\w-]+\.md|skills/[\w-]+/SKILL\.md|(?:\.(?:agents|claude)/)?skills/agokit-management/references/[a-z]+\.md|(?:tools|environments)/[\w-]+\.yaml)",
            name,
        ):
            raise ValueError("path")
    for tool in () if stage else data["commands"]:
        if not shutil.which(tool):
            raise ValueError("tool")
    if not dest.exists() and "payload" in data:
        parent.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(dir=parent) as tmp:
            staging = Path(tmp) / "candidate"
            for name in manifest:
                path = staging / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(base64.b64decode(data["payload"][name], validate=True))
            check(staging, manifest)
            staging.rename(dest)
    check(dest, manifest)
    if "workspace" in data:
        workspace = Path(data["workspace"])
        if (
            not workspace.is_absolute()
            or not workspace.is_dir()
            or workspace.resolve() != workspace
        ):
            raise ValueError("workspace")
        role = role_directory(workspace, key)
        roles = role.parent
        if roles.is_symlink() or role.is_symlink() or role.resolve() != role:
            raise ValueError("role link")
        if not role.exists():
            roles.mkdir(mode=0o700, exist_ok=True)
            with TemporaryDirectory(dir=roles) as tmp:
                copy = Path(tmp) / "candidate"
                shutil.copytree(dest, copy, symlinks=True)
                check(copy, manifest)
                try:
                    copy.rename(role)
                except OSError:
                    if not role.is_dir():
                        raise
        check(role, manifest)
    return str(dest)


if __name__ == "__main__":
    print(json.dumps(receive(json.load(sys.stdin.buffer))))
