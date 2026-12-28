"""Prepare immutable, content-addressed organization definitions on the management PC."""

import hashlib
import re
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from .organization import Organization, validate_id
from .planning import fingerprint

FOLDERS = {
    "agents",
    "skills",
    "teams",
    "tools",
    "environments",
    "hosts",
    "runtimes",
    "deployments",
    "workflows",
    "tests",
    "packages",
    "souls",
    "licenses",
}


def active_root(base):
    path = base / ".agokit" / "management.db"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] < 8:
            return None
        row = db.execute("SELECT config FROM operation_state WHERE id=1").fetchone()
    return version_path(base, row[0]) if row else None


def version_path(base, digest):
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("構成 ID が不正です。")
    path = base / ".agokit" / "versions" / digest
    if path.resolve() != path:
        raise ValueError("構成の保存先を確認してください。")
    return path


def files(root):
    paths = [root / "organization.yaml"]
    if (root / "setup.yaml").exists():
        paths.append(root / "setup.yaml")
    for folder in sorted(FOLDERS):
        parent = root / folder
        if parent.resolve() != parent:
            raise ValueError("定義ディレクトリにリンクは使えません。")
        for path in parent.rglob("*"):
            if path.resolve() != path:
                raise ValueError("構成にリンクは使えません。")
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                paths.append(path)
    result = {}
    for path in paths:
        if path.resolve() != path:
            raise ValueError("構成にリンクは使えません。")
        result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


def hashes(data):
    return {k: hashlib.sha256(v).hexdigest() for k, v in data.items()}


def verify(root, digest):
    if fingerprint(hashes(files(root))) != digest:
        raise ValueError("構成の内容が保存時の版と異なります。")


def generate(data):
    """Translate optional KAS and logical assignment declarations to ordinary YAML."""
    spec = yaml.safe_load(data.get("setup.yaml", b"{}"))
    if (
        not isinstance(spec, dict)
        or spec.keys() - {"kas", "teams"}
        or not all(isinstance(v, dict) for v in spec.values())
    ):
        raise ValueError("setup.yaml には kas と teams を指定してください。")

    def put(folder, name, value):
        path = f"{folder}/{validate_id(name)}.yaml"
        if path in data:
            raise ValueError(f"定義が重複しています: {path}")
        data[path] = yaml.safe_dump(value, allow_unicode=True).encode()

    for name, entry in spec.get("kas", {}).items():
        if (
            not isinstance(entry, dict)
            or entry.keys()
            - {
                "agent",
                "executable",
                "host",
                "distribution",
                "model",
                "delivery",
                "tools",
                "harness",
            }
            or not isinstance(entry.get("executable"), str)
        ):
            raise ValueError("KAS の担当者と実行ファイルを確認してください。")
        host = validate_id(entry.get("host", "local"))
        command = [entry["executable"], "acp", "--agent-engine", "v3", "--auth-method", "cli"]
        if "distribution" in entry:
            if (
                host != "local"
                or not command[0].startswith("/")
                or not isinstance(entry["distribution"], str)
                or not entry["distribution"]
                or entry["distribution"].startswith("-")
            ):
                raise ValueError("WSL の配布名と絶対パスを指定してください。")
            command = ["wsl.exe", "--distribution", entry["distribution"], "--exec", *command]
        put("runtimes", name, {"command": command, "protocol": "acp", "transport": "stdio"})
        put(
            "deployments",
            name,
            {
                "agent": validate_id(entry.get("agent")),
                "runtime": name,
                "host": host,
                **{k: entry[k] for k in ("model", "delivery", "tools", "harness") if k in entry},
            },
        )
    by_agent = {}
    for filename, raw in data.items():
        if filename.startswith("deployments/") and filename.endswith(".yaml"):
            entry = yaml.safe_load(raw)
            if not isinstance(entry, dict):
                raise ValueError(f"{filename}: 配置定義を確認してください。")
            by_agent.setdefault(validate_id(entry.get("agent")), []).append(Path(filename).stem)
    held = {}
    for name, team in spec.get("teams", {}).items():
        validate_id(name)
        if (
            not isinstance(team, dict)
            or team.keys() - {"roles", "independent", "proposers", "approver"}
            or not isinstance(team.get("roles"), dict)
        ):
            raise ValueError("チームの roles を指定してください。")
        if f"teams/{name}.yaml" in data:
            raise ValueError("チームが重複しています。")
        members = {}
        agents = {}
        for role, agent in team["roles"].items():
            validate_id(role)
            validate_id(agent)
            matches = by_agent.get(agent, [])
            if len(matches) != 1:
                held[name] = f"{role} の配置を一意に決定できません。"
                break
            members[role] = matches[0]
            agents[role] = agent
        if name in held:
            continue
        independent = team.get("independent", [])
        if not isinstance(independent, list) or not all(
            isinstance(r, str) and r in agents for r in independent
        ):
            raise ValueError("独立検証の役割を確認してください。")
        if len({agents[r] for r in independent}) != len(independent):
            held[name] = "独立検証に別の担当者が必要です。"
            continue
        put(
            "teams",
            name,
            {
                "members": members,
                "proposers": team.get("proposers", ["secretary"]),
                "approver": team.get("approver", "secretary"),
            },
        )
    return held


def snapshot(org):
    data = files(org.base)
    held = generate(data)
    manifest = hashes(data)
    digest = fingerprint(manifest)
    target = version_path(org.base, digest)
    target.parent.mkdir(exist_ok=True, parents=True)
    if not target.exists():
        with TemporaryDirectory(dir=target.parent) as tmp:
            staging = Path(tmp) / "definitions"
            for name, body in data.items():
                path = staging / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(body)
            try:
                staging.rename(target)
            except OSError:
                if not target.is_dir():
                    raise
    candidate = load_version(org.base, digest)
    return candidate, manifest, held


def load_version(base, digest):
    root = version_path(base, digest)
    verify(root, digest)
    return replace(Organization.load(root, draft=True), home=base)
