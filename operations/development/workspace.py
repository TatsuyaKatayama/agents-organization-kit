"""Single-writer development index. Call only after access and sharing checks."""

import hashlib
import re
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

FOLDERS = (
    "01_instructions",
    "02_receipts",
    "03_intermediate",
    "04_deliverables",
    "05_reviews",
    "06_retrospectives",
)


def inside(root, relative):
    path = (root / relative).resolve()
    path.relative_to(root)
    return path


def record(
    root: Path,
    work,
    section,
    agent,
    name,
    version,
    content: bytes,
    *,
    revision,
    artifact,
    state,
    pending="",
    omitted="",
    received=None,
):
    root = root.resolve(strict=True)
    if (
        not re.fullmatch(r"\d{8}_\d{3}_[\w-]+", work)
        or not all(re.fullmatch(r"[\w-]+", part) for part in (agent, name))
        or section not in FOLDERS
        or not re.fullmatch(r"v\d{3}", version)
    ):
        raise ValueError("命名規則を確認してください")
    datetime.strptime(work[:8], "%Y%m%d")
    if received is not None and received.utcoffset() is None:
        raise ValueError("受領日時にはタイムゾーンが必要です")
    now = datetime.now().astimezone()
    index = inside(root, "management/index.yaml")
    index.parent.mkdir(exist_ok=True)
    data = (
        yaml.safe_load(index.read_text(encoding="utf8"))
        if index.exists()
        else {"schema_version": 1, "case_id": root.name, "entries": []}
    )
    if data["case_id"] != root.name or data["schema_version"] != 1:
        raise ValueError("管理表の案件または版が違います")
    key = f"{work}/{section}/{agent}_{name}_{version}"
    if any(item["id"] == key for item in data["entries"]):
        raise ValueError("登録済みの版です")
    relative = f"{work}/{section}/{now:%Y%m%d_%H%M%S}_{agent}_{name}_{version}.md"
    path = inside(root, relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "id": key,
        "work_name": work,
        "section": section,
        "agent": agent,
        "state": state,
        "revision": revision,
        "artifact": artifact,
        "path": relative,
        "version": version,
        "sha256": hashlib.sha256(content).hexdigest(),
        "created_at": now.isoformat(),
        "received_at": received.isoformat() if received else None,
        "pending": pending,
        "omitted": omitted,
    }
    data["entries"].append(entry)
    data["updated_at"] = now.isoformat()
    with path.open("xb") as f:
        f.write(content)
    with NamedTemporaryFile("w", dir=index.parent, encoding="utf8", delete=False) as tmp:
        yaml.safe_dump(data, tmp, allow_unicode=True, sort_keys=False)
    Path(tmp.name).replace(index)
    return entry


def read_copy(root, entry, *, version, revision, digest):
    """The recipient uses the identifiers from the instruction, not the latest file."""
    if (entry["version"], entry["revision"], entry["sha256"]) != (version, revision, digest):
        raise ValueError("指示と登録情報が違います")
    content = inside(root.resolve(strict=True), entry["path"]).read_bytes()
    if hashlib.sha256(content).hexdigest() != digest:
        raise ValueError("成果物の内容が違います")
    return content
