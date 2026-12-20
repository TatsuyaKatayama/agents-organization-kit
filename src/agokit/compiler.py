"""Build and release trusted workflows from validated YAML."""

import ast
import hashlib
import json
import sys
from pathlib import Path

from .ledger import connect, read_only
from .organization import validate_id
from .route_definition import validate
from .workflows import Team, config_version

GENERATOR = "1"
TABLE = """CREATE TABLE IF NOT EXISTS workflow_releases(
    name TEXT COLLATE NOCASE, version TEXT, manifest TEXT NOT NULL,
    source BLOB NOT NULL, approval TEXT NOT NULL, tests TEXT NOT NULL,
    active INTEGER NOT NULL, PRIMARY KEY(name, version))"""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def artifact(org, key):
    return org.base / ".agokit" / "compiled" / (key + ".py")


def candidate(org, name, source, team):
    from .emitter import emit

    group = Team.load(org, team)
    raw = Path(source).read_bytes()
    spec = validate(raw.decode("utf-8-sig"), set(group.members) | {"secretary"})
    if validate_id(name) != spec["name"]:
        raise ValueError("YAMLの手順名が一致しません")
    if (org.root / "workflows" / f"{name}.py").exists():
        raise ValueError("既存のPythonと同名です")
    children = {}
    for key, step in spec["steps"].items():
        if step["kind"] in ("meeting", "approval") and "policy" in step:
            from .workflow_gate import assignments

            assignments(org, group, step)
            continue
        if step["kind"] not in ("work", "consult", "order"):
            raise ValueError(f"専用処理が未接続です: {key}")
        if step["kind"] == "order":
            from .authoring import workflow_check

            if key.lower() == name.lower():
                raise ValueError("自己委任できません")
            child = workflow_check(org, key)
            children[key] = digest(Path(child["file"]).read_bytes())
    output = emit(spec)
    tree = checked_tree(output)
    functions = [node for node in tree.body if node.name != "run"]
    if len(functions) != len(spec["steps"]):
        raise ValueError("工程と生成関数の数が違います")
    lines = {key: fn.lineno for key, fn in zip(spec["steps"], functions, strict=True)}
    manifest = {
        "name": name,
        "version": spec["version"],
        "team": team,
        "config": config_version(org, group),
        "yaml": digest(raw),
        "python": digest(output),
        "generator": GENERATOR,
        "runtime": sys.implementation.cache_tag,
        "lines": lines,
        "children": children,
        "contracts": {
            k: {"options": list(v["choices"]), **{x: y for x, y in v.items() if x != "choices"}}
            for k, v in spec["steps"].items()
        },
    }
    from .dependencies import inspect_plan

    plan = inspect_plan(org, name, group, manifest)
    manifest["dependency_files"] = {k: v for k, v in plan.signatures.items() if k != name}
    manifest["candidate"] = digest(json.dumps(manifest, sort_keys=True).encode())
    return manifest, raw, output


def generate(org, name, source, team):
    manifest, _, output = candidate(org, name, source, team)
    path = artifact(org, manifest["candidate"])
    path.parent.mkdir(exist_ok=True, parents=True)
    try:
        with path.open("xb") as f:
            f.write(output)
    except FileExistsError:
        if path.read_bytes() != output:
            raise ValueError("生成物が変更されています") from None
    return dict(manifest, file=str(path))


def authorize(org, team, role):
    group = Team.load(org, team)
    voters = group.coordination.get("decision", {}).get("voters", [group.approver])
    if group.approver != role or voters != [role]:
        raise ValueError("単独決裁できる担当者が必要です")
    return group


def publish(org, name, source, team, by, tested, approval, tests):
    manifest, raw, output = candidate(org, name, source, team)
    if tested != manifest["candidate"] or not approval.strip() or not tests.strip():
        raise ValueError("試験対象・試験結果・承認根拠が必要です")
    with connect(org) as ledger:
        group = authorize(org, team, by)
        from .dependencies import build

        plan = build(ledger, org, name, group, candidate=manifest)
        if {k: v for k, v in plan.signatures.items() if k != name} != manifest["dependency_files"]:
            raise ValueError("承認時に依存先が変更されています")
        if (
            config_version(org, group) != manifest["config"]
            or artifact(org, tested).read_bytes() != output
        ):
            raise ValueError("構成または生成物が変更されています")
        db = ledger.db
        db.execute(TABLE)
        old = db.execute(
            "SELECT manifest FROM workflow_releases WHERE name=? LIMIT 1", (name,)
        ).fetchone()
        if old:
            previous = json.loads(old[0])
            if (previous["team"], previous["name"]) != (team, name):
                raise ValueError("所有チームまたは手順名が一致しません")
        db.execute(
            "INSERT INTO workflow_releases VALUES(?,?,?,?,?,?,1)",
            (
                name,
                manifest["version"],
                json.dumps(manifest),
                raw,
                json.dumps([by, group.agent(org, by), approval]),
                tests,
            ),
        )
    return manifest


def release(ledger, name):
    db = ledger.db
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflow_releases'"
    ).fetchone():
        return None
    row = db.execute(
        "SELECT * FROM workflow_releases WHERE name=? ORDER BY rowid DESC LIMIT 1", (name,)
    ).fetchone()
    if not row:
        return None
    manifest = json.loads(row["manifest"])
    if (
        not row["active"]
        or manifest["name"] != name
        or manifest["runtime"] != sys.implementation.cache_tag
    ):
        raise ValueError("公開版が失効または実行環境が変更されています")
    return manifest


def withdraw(org, name, by):
    with connect(org) as ledger:
        manifest = release(ledger, name)
        if not manifest:
            raise ValueError("生成手順がありません")
        authorize(org, manifest["team"], by)
        ledger.db.execute(
            "UPDATE workflow_releases SET active=0 WHERE name=? AND version=?",
            (name, manifest["version"]),
        )
    return {"name": name, "withdrawn": manifest["version"]}


def verified(org, manifest):
    path = artifact(org, manifest["candidate"])
    data = path.read_bytes()
    if digest(data) != manifest["python"]:
        raise ValueError("承認済み生成物と一致しません")
    return path, data


def published_path(org, name):
    if (org.base / ".agokit" / "management.db").exists():
        with read_only(org) as ledger:
            manifest = release(ledger, name)
            if manifest:
                return verified(org, manifest)[0]
    return None


def checked_tree(data):
    tree = ast.parse(data)
    allowed = (
        ast.Module,
        ast.AsyncFunctionDef,
        ast.arguments,
        ast.arg,
        ast.Assign,
        ast.Name,
        ast.Load,
        ast.Store,
        ast.Constant,
        ast.If,
        ast.While,
        ast.Return,
        ast.Compare,
        ast.Eq,
        ast.NotEq,
        ast.Is,
        ast.IsNot,
        ast.Gt,
        ast.GtE,
        ast.Lt,
        ast.LtE,
        ast.Raise,
        ast.Tuple,
        ast.Await,
        ast.Call,
        ast.Attribute,
        ast.Continue,
        ast.Break,
        ast.AugAssign,
        ast.Add,
        ast.Sub,
        ast.BinOp,
        ast.Dict,
        ast.Subscript,
    )
    names = {fn.name for fn in tree.body if isinstance(fn, ast.AsyncFunctionDef)}
    if "run" not in names or len(names) != len(tree.body):
        raise ValueError("生成関数が不正です")
    for node in ast.walk(tree):
        if not isinstance(node, allowed):
            raise ValueError(f"禁止構文: {type(node).__name__}")  # noqa: TRY004
        if isinstance(node, ast.Attribute) and not (
            isinstance(node.value, ast.Name)
            and node.value.id == "ctx"
            and node.attr in {"consult", "run", "extend"}
        ):
            raise ValueError("禁止された属性")
        if isinstance(node, ast.Call) and not (
            isinstance(node.func, ast.Attribute)
            or (isinstance(node.func, ast.Name) and node.func.id in names | {"ValueError"})
        ):
            raise ValueError("禁止された呼び出し")
        if isinstance(node, ast.AsyncFunctionDef) and (
            node.decorator_list or node.args.defaults or node.args.kwonlyargs
        ):
            raise ValueError("禁止された関数定義")
    compile(data, "<generated>", "exec")
    return tree


def load_entry(ledger, ctx, name):
    from .workflows import workflow_path

    manifest = release(ledger, name)
    if manifest is None:
        path = workflow_path(ctx.org, name)
        return None, None, path, path.read_bytes()
    if manifest["team"] != ctx.team.name or manifest["config"] != config_version(ctx.org, ctx.team):
        raise ValueError("承認時の構成と一致しません")
    path, data = verified(ctx.org, manifest)
    checked_tree(data)
    namespace = {"__builtins__": {"ValueError": ValueError}}
    exec(compile(data, str(path), "exec"), namespace)  # noqa: S102 - verified generated bytes only
    return manifest, namespace["run"], path, data
