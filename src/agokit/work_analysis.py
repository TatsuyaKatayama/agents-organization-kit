"""DACUM-derived input checks and atomic storage in the existing analysis ledger."""

from graphlib import CycleError, TopologicalSorter

from .execution import ExecutionContext, TaskRef, VersionRef
from .ledger import connect
from .planning import OrganizationManager, canonical


def text(value):
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def validate_work_analysis(data):
    if not isinstance(data, dict):
        return ["analysis: object required"]
    errors = []

    def fields(row, path, names):
        for key in names.split():
            if not text(row.get(key)):
                errors.append(path + key + ": 必須文字列")

    fields(data, "", "analysis version job")

    def group(name, required):
        result = {}
        items = data.get(name)
        if not isinstance(items, list) or not items:
            errors.append(name + ": 空または配列でない")
            return result
        for i, row in enumerate(items):
            path = f"{name}[{i}]."
            if not isinstance(row, dict):
                errors.append(path + "形式不正")
                continue
            fields(row, path, required)
            key = row.get("id")
            if not text(key):
                continue
            if key in result:
                errors.append(path + "id: 重複")
            result[key] = row
        return result

    duties = group("duties", "id name")
    tasks = group("tasks", "id name duty criteria basis")
    assigned = set()
    graph = {}
    for key, row in tasks.items():
        if text(row.get("duty")) and row["duty"] in duties:
            assigned.add(row["duty"])
        else:
            errors.append(key + ".duty: 未所属")
        for attr in ("skills", "dependencies"):
            values = row.get(attr)
            if (
                not isinstance(values, list)
                or (attr == "skills" and not values)
                or not all(text(v) for v in values)
                or len(values) != len(set(values))
            ):
                errors.append(key + "." + attr + ": 配列の欠落・空欄・重複")
            elif attr == "dependencies":
                graph[key] = values
                for ref in values:
                    if ref not in tasks:
                        errors.append(key + ".dependencies: 参照先なし " + ref)
    errors.extend(key + ": タスクなし" for key in sorted(duties.keys() - assigned))
    try:
        tuple(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        errors.append("循環 " + " → ".join(exc.args[1]))
    return errors


def record(org, data):
    errors = validate_work_analysis(data)
    if errors:
        raise ValueError(" / ".join(errors))
    a, v = data["analysis"], data["version"]
    duties = {d["id"]: d for d in data["duties"]}
    with connect(org) as db:
        manager = OrganizationManager(db, None)
        if db.db.execute(
            "SELECT 1 FROM task_analysis WHERE analysis=? AND version=?", (a, v)
        ).fetchone():
            raise ValueError("登録済みの分析版です")
        for task in data["tasks"]:
            body = canonical({"job": data["job"], "duty": duties[task["duty"]], "task": task})
            manager.analyze(
                TaskRef(a, v, task["id"]),
                body,
                task["basis"],
                [VersionRef("task", t, v) for t in task["dependencies"]],
            )
    return {"analysis": a, "version": v, "count": len(data["tasks"])}


def analysis_tools(version):
    from .registry import Binding, ToolRegistry

    async def validate(ctx: ExecutionContext, document: str) -> dict:
        import json

        errors = validate_work_analysis(json.loads(document))
        return {"ok": not errors, "errors": errors}

    key = "validate_work_analysis"
    return ToolRegistry.build(
        version,
        '[{"name":"validate_work_analysis","handler":"validate_work_analysis","type":"basic","permissions":["analysis.validate"]}]',
        {key: Binding(validate, ("analysis.validate",), readonly=True)},
    )
