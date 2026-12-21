"""Portable team archives. Opening an archive never executes its contents."""

import hashlib
import io
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path

from .configuration import hashes as file_hashes
from .deployment import Deployment, definition
from .organization import Organization, validate_id
from .workflows import Team

ASSETS = {
    "teams",
    "agents",
    "deployments",
    "runtimes",
    "skills",
    "packages",
    "workflows",
    "tools",
    "environments",
    "tests",
    "licenses",
}
LIMIT = 64 * 1024 * 1024


def safe_path(root, name):
    parts = name.split("/")
    if len(parts) < 2 or parts[0] not in ASSETS:
        raise ValueError(f"配布対象外のパス: {name}")
    for part in parts:
        if (
            not re.fullmatch(r"[\w-]+(?:\.[\w-]+)*", part)
            or part == "__pycache__"
            or re.fullmatch(r"con|prn|aux|nul|(?:com|lpt)[0-9]", part.split(".")[0], re.IGNORECASE)
        ):
            raise ValueError(f"配布できないファイル名: {name}")
    path = root.joinpath(*parts)
    if path.resolve() != path:
        raise ValueError(f"リンクは配布対象外です: {name}")
    return path


def assets(org, team):
    group = Team.load(org, team)
    names = {f"teams/{team}.yaml"}
    for target in group.members.values():
        dep = Deployment.load(org, target, resolve=False)
        names.update(
            [f"deployments/{target}.yaml", f"runtimes/{dep.runtime}.yaml", f"agents/{dep.agent}.md"]
        )
        for skill in dep.skills:
            names.add(f"skills/{skill}/SKILL.md")
        if dep.environment:
            names.add(f"environments/{dep.environment['name']}.yaml")
            names.update(f"tools/{key}.yaml" for key in dep.environment["tools"])
    spec = f"packages/{team}.yaml"
    if (org.root / spec).is_file():
        names.add(spec)
        extra = definition(org, "packages", team, {"include"})["include"]
        if not isinstance(extra, list) or not all(isinstance(p, str) for p in extra):
            raise ValueError("include は個別の相対パスのリストで指定してください。")
        names.update(extra)
    return {name: safe_path(org.root, name).read_bytes() for name in sorted(names)}


def manifest(team, files):
    hashes = file_hashes(files)
    revision = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    return {"format": 1, "team": team, "revision": revision, "files": hashes}


def build(org, team, output):
    files = assets(org, team)
    info = manifest(team, files)
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        for name, data in [("manifest.json", json.dumps(info).encode()), *files.items()]:
            archive.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)
    raw = content.getvalue()
    unpack(raw)
    with output.open("xb") as out:
        out.write(raw)
    return info


def unpack(raw):
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) > 4096 or sum(e.file_size for e in entries) > LIMIT:
                raise ValueError("パッケージのサイズが上限を超えています。")
            names = archive.namelist()
            if len({p.casefold() for p in names}) != len(names) or "manifest.json" not in names:
                raise ValueError("ファイル名の重複またはマニフェストの欠落です。")
            info = json.loads(archive.read("manifest.json"))
            if not isinstance(info, dict) or not info:
                raise ValueError("マニフェストが不正です。")
            team = validate_id(info.get("team"))
            files = {p: archive.read(p) for p in names if p != "manifest.json"}
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise ValueError("パッケージを読み取れません。") from exc
    if info != manifest(team, files):
        raise ValueError("配布内容のハッシュが一致しません。")
    # Validate against only the supplied files, never the destination's dependencies.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        for name, data in files.items():
            path = safe_path(root, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        agent = next((Path(n).stem for n in files if n.startswith("agents/")), None)
        if not agent:
            raise ValueError("配布用エージェントがありません。")
        (root / "organization.yaml").write_text(
            json.dumps({"name": "check", "secretary": agent}), encoding="utf-8"
        )
        if files != assets(Organization.load(root), team):
            raise ValueError("定義と配布対象が一致しません。")
    return info, files


def replace_file(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def install(org, raw, update=False, restoring=False):
    info, files = unpack(raw)
    team = info["team"]
    folder = org.root / ".agokit" / "packages"
    current = folder / f"{team}.zip"
    old_raw = current.read_bytes() if current.is_file() else None
    prior, old = unpack(old_raw) if old_raw else (None, {})
    if old_raw and not update:
        raise ValueError("導入済みです。更新には --update を指定してください。")
    if update and not old_raw:
        raise ValueError("更新するパッケージがありません。")

    # Do not silently override another team, the secretary or local edits.
    shared = set()
    for other in folder.glob("*.zip"):
        if other != current:
            shared.update(unpack(other.read_bytes())[1])
    if f"agents/{org.secretary}.md".casefold() in {p.casefold() for p in files}:
        raise ValueError("組織の秘書は配布対象にできません。")
    for agent in org.agents:
        path = f"agents/{agent}.md"
        if path not in old:
            shared.update(f"skills/{skill}/SKILL.md" for skill in org.agents[agent])
    changes = {}
    for name in sorted(set(files) | set(old)):
        data = files.get(name)
        path = safe_path(org.root, name)
        previous = path.read_bytes() if path.exists() else None
        if data is None and name in shared:
            continue
        if previous == data:
            continue
        if name in shared or previous != old.get(name):
            raise ValueError(f"ローカル変更または共有資産との競合: {name}")
        changes[path] = (previous, data)

    if old_raw and not restoring and prior["revision"] != info["revision"]:
        replace_file(folder / "previous" / current.name, old_raw)
    written = []
    try:
        for path, (_, data) in changes.items():
            if data is None:
                path.unlink()
            else:
                replace_file(path, data)
            written.append(path)
        replace_file(current, raw)
    except BaseException:
        for path in reversed(written):
            before = changes[path][0]
            if before is None:
                path.unlink(missing_ok=True)
            else:
                replace_file(path, before)
        raise
    return info


def restore(org, team):
    backup = org.root / ".agokit" / "packages" / "previous" / f"{validate_id(team)}.zip"
    return install(org, backup.read_bytes(), update=True, restoring=True)
