"""Workspace observations. Do not copy document bodies or decide acceptance."""

import json
import re
import subprocess
from pathlib import Path

from . import hosts, output_probe


def snapshot(org, target, project, outputs):
    targets = {spec["path"]: "target_chars" in spec for spec in outputs}
    try:
        if not target.remote:
            # WSL runs against this same workspace through wslpath.
            return output_probe.snapshot(org.workspace(project), targets)
        argv, root = hosts.launch(
            target.remote,
            ["python3", "-I", "-c", Path(output_probe.__file__).read_text(encoding="utf8")],
            project,
        )
        result = subprocess.run(
            argv,
            input=json.dumps([root, targets]).encode(),
            capture_output=True,
            check=True,
            timeout=60,
        )
        rows = json.loads(result.stdout)
        if not isinstance(rows, dict) or rows.keys() != targets.keys():
            raise ValueError("不正な照合結果")
        for name, row in rows.items():
            if not isinstance(row, dict) or row.get("state") not in (
                "missing",
                "present",
                "invalid",
                "unavailable",
            ):
                raise ValueError("不正な照合結果")
            if row["state"] != "present":
                if set(row) != {"state"}:
                    raise ValueError("不正な照合結果")
                continue
            keys = {"state", "sha256", "bytes"}
            if targets[name]:
                keys.add("chars")
            chars = row.get("chars")
            if (
                row.keys() != keys
                or not isinstance(row["sha256"], str)
                or not re.fullmatch("[0-9a-f]{64}", row["sha256"])
                or type(row["bytes"]) is not int
                or row["bytes"] < 0
                or (
                    chars is not None and (type(chars) is not int or not 0 <= chars <= row["bytes"])
                )
            ):
                raise ValueError("不正な照合結果")
        return rows
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        return {name: {"state": "unavailable"} for name in targets}


def compare(outputs, before, after):
    records = []
    for spec in outputs:
        name = spec["path"]
        old, new = before[name], after[name]
        state = new["state"]
        if state == "present":
            if old["state"] == "missing":
                state = "created"
            elif old["state"] == "present":
                state = "unchanged" if old["sha256"] == new["sha256"] else "updated"
            else:
                state = "unavailable"
        record = {**spec, **new, "state": state}
        for unit in ("chars", "bytes"):
            goal = spec.get("target_" + unit)
            if goal and type(new.get(unit)) is int:
                record["over_target"] = new[unit] > goal
        records.append(record)
    return records
