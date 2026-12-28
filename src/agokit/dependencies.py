"""Read-only, bounded preflight for workflow definitions and declared child edges."""

import ast
import hashlib
from dataclasses import dataclass, field

import yaml

from .execution import OnHold
from .mediation import _scope
from .organization import validate_id
from .run_store import digest


class DependencyHold(OnHold):
    """The caller must not attempt another version automatically."""


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def check(ok, reason):
    if not ok:
        raise DependencyHold(reason)


def metadata(org, name):
    path = org.root.resolve() / "workflows" / name
    check(path.resolve() == path, "依存定義へのリンクは使用できません")
    if not path.exists():
        return {}, None
    raw = path.read_bytes()
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError:
        raise DependencyHold("依存定義のYAMLが不正です") from None
    check(isinstance(data, dict), "依存定義はマッピングで指定してください")
    return data, sha(raw)


def declarations(org, name, content):
    doc, signature = metadata(org, name + ".dependencies.yaml")
    children = doc.get("children", [])
    check(set(doc) <= {"children"} and isinstance(children, list), "children 一覧が必要です")
    for edge in children:
        check(
            isinstance(edge, dict)
            and set(edge) <= {"kind", "name", "role", "subtask", "from_scope", "inputs", "teams"},
            "依存定義の項目が不正です",
        )
        validate_id(edge.get("name"))
        check(edge.get("kind", "workflow") in ("workflow", "standard"), "依存種別が不正です")
        if "role" in edge:
            validate_id(edge["role"])
        if "teams" in edge:
            check(
                isinstance(edge["teams"], list)
                and edge["teams"]
                and all(validate_id(t) for t in edge["teams"]),
                "対象チームが不正です",
            )
        for key in ("from_scope", "subtask"):
            if key in edge:
                check(isinstance(edge[key], str) and edge[key].strip(), "タスク範囲が不正です")
        check(isinstance(edge.get("inputs", {}), dict), "inputs が不正です")
    try:
        tree = ast.parse(content)
        compile(tree, name, "exec")
    except (SyntaxError, ValueError):
        raise DependencyHold("Python構文エラー") from None
    entries = [f for f in tree.body if isinstance(f, ast.AsyncFunctionDef) and f.name == "run"]
    check(
        len(entries) == 1 and len(entries[0].args.args) == 2, "async def run(ctx, task) が必要です"
    )
    fn = entries[0]
    ctx = fn.args.args[0].arg
    warnings = []
    if any(
        isinstance(n, ast.Name) and n.id == ctx and isinstance(n.ctx, ast.Store)
        for n in ast.walk(fn)
    ):
        warnings.append("コンテキストの再代入。子呼出し時に照合します")
        return children, signature, warnings
    seen = set()
    for call in ast.walk(fn):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            continue
        op = call.func.attr
        if op not in ("run", "standard"):
            continue
        if not isinstance(call.func.value, ast.Name) or call.func.value.id != ctx:
            warnings.append(f"{call.lineno}: 間接呼出しは実行時に照合します")
            continue
        index = 0 if op == "run" else 1
        arg = (
            call.args[index]
            if len(call.args) > index
            else next((k.value for k in call.keywords if k.arg == "name"), None)
        )
        literal = arg.value if isinstance(arg, ast.Constant) else None
        kind = "workflow" if op == "run" else "standard"
        possible = [
            c
            for c in children
            if c.get("kind", "workflow") == kind and (literal is None or c["name"] == literal)
        ]
        for kw in call.keywords:
            if (
                kw.arg in ("role", "subtask")
                and isinstance(kw.value, ast.Constant)
                and isinstance(kw.value.value, str)
            ):
                possible = [
                    c
                    for c in possible
                    if c.get(kw.arg) == kw.value.value or (kw.arg == "role" and "role" not in c)
                ]
        seen.update((kind, c["name"]) for c in possible)
        check(
            possible, f"DEPENDENCY_UNDECLARED {name}:{call.lineno} {kind} 子手順を宣言してください"
        )
    for edge in children:
        if (edge.get("kind", "workflow"), edge["name"]) not in seen:
            warnings.append(f"{edge['name']}: 直接呼出しを検出できません。実行時に照合します")
    return children, signature, warnings


def shape(name, data, depth=0, budget=None):
    """Keep dependency structure only, never persist task text."""
    if budget is None:
        budget = [256]
    budget[0] -= 1
    check(
        budget[0] >= 0 and depth <= 32 and isinstance(data, dict),
        "標準手順の入力または階層が不正です",
    )
    if name == "user_workflow":
        return [name, validate_id(data["name"]), validate_id(data["team"])]
    items = []
    if name == "sequence":
        items = data["steps"]
    elif name == "distribute":
        items = list(data["assignments"].values())
    elif name == "funded":
        items = [data["work"]]
    return [name, [[c["version"], shape(c["name"], c["inputs"], depth + 1, budget)] for c in items]]


@dataclass
class Plan:
    org: object
    project: str | None
    team: object
    role: str
    root: str
    records: dict = field(default_factory=dict)
    files: dict = field(default_factory=dict)
    signatures: dict = field(default_factory=dict)
    edges: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)

    @property
    def pin(self):
        return digest(self.records)

    def allow(self, parent, kind, name, role, scope, inputs=None):
        try:
            signature = digest(shape(name, inputs)) if kind == "standard" else None
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise DependencyHold("CANDIDATE_OUTSIDE_PIN 標準手順の入力不正") from None
        target = (kind, name, role, scope, signature)
        check(
            target in self.edges.get(parent, ()),
            f"CANDIDATE_OUTSIDE_PIN {parent[0]} → {kind}/{name} 候補外です",
        )

    def refresh(self, db):
        from .workflows import Team, project_team

        group = project_team(db, Team.load(self.org, self.team.name), self.project)
        self.compare(build(db, self.org, self.root, group, self.project, self.role))

    def compare(self, other):
        if self.pin != other.pin:
            changed = next(
                (k for k in self.records if self.records[k] != other.records.get(k)), self.root
            )
            raise DependencyHold(
                f"DEPENDENCY_CHANGED {changed} 期待版 {self.pin[:12]} 現行版 {other.pin[:12]}。旧実行を照合してください"
            )


def build(
    db, org, name, team=None, project=None, role="secretary", *, candidate=None, standard=None
):
    from .compiler import release, verified
    from .library import DEFINITIONS, VERSION, library_version, overrides
    from .workflows import Team, _deployment, config_version, project_team, workflow_path

    limits, limit_hash = metadata(org, "dependency_limits.yaml")
    cap = limits.get("references", 256)
    width = limits.get("candidates", 32)
    check(
        set(limits) <= {"references", "candidates"}
        and type(cap) is int
        and 1 <= cap <= 256
        and type(width) is int
        and 1 <= width <= 32,
        "依存検査上限が不正です",
    )
    plan = Plan(org, project, team, role, name)
    plan.records["limits"] = limit_hash
    sources = overrides(org)
    library = library_version(sources)
    if sources:
        plan.records["standard_overrides"] = library
    stack = []
    done = {}
    count = 0

    def visit(kind, n, who, scope, group, data=None):
        nonlocal count
        count += 1
        path = " → ".join([k[1] for k in stack] + [n])
        check(count <= cap and len(stack) < 32, "DEPENDENCY_LIMIT " + path)
        if group:
            check(who == "secretary" or who in group.members, "担当が不明です " + path)
            actor, dep = _deployment(org, group, who)
            if db and dep and db.version >= 8:
                check(
                    not db.db.execute(
                        "SELECT 1 FROM invalid_versions WHERE kind='deployment' AND object_id=? AND version=?",
                        (dep.object_id, dep.version),
                    ).fetchone(),
                    "配置が失効しています " + path,
                )
            config = config_version(org, group)
        else:
            actor, dep, config = who, None, None
        key = (kind, n, actor, scope)
        if kind == "workflow":
            check(key not in stack, "DEPENDENCY_CYCLE 循環 " + path)
            check(sum(k[0] == "workflow" for k in stack) < 12, "階層上限 " + path)
        identity = (key, who, config)
        if kind == "workflow" and identity in done:
            # A shared subtree can be reached via a longer path.
            depth, total = done[identity]
            check(
                sum(k[0] == "workflow" for k in stack) + depth <= 12 and len(stack) + total <= 32,
                "階層上限 " + path,
            )
            return depth, total
        depth, total = int(kind == "workflow"), 1

        def descend(*args):
            nonlocal depth, total
            child_depth, child_total = visit(*args)
            depth = max(depth, int(kind == "workflow") + child_depth)
            total = max(total, 1 + child_total)

        stack.append(key)
        try:
            if kind == "standard":
                check(n in DEFINITIONS, "未登録の標準手順")
                plan.records[path] = library
                if n == "user_workflow":
                    child_team = Team.load(org, validate_id(data["team"]))
                    if project:
                        child_team = project_team(db, child_team, project)
                    descend("workflow", validate_id(data["name"]), who, scope, child_team)
                for ver, child in (
                    shape(n, data)[1] if n in ("sequence", "distribute", "funded") else []
                ):
                    check(ver == VERSION, "標準子手順の版が不一致")
                if n in ("sequence", "distribute", "funded"):
                    items = (
                        data["steps"]
                        if n == "sequence"
                        else list(data["assignments"].values())
                        if n == "distribute"
                        else [data["work"]]
                    )
                    check(items and len(items) <= cap, "標準手順の参照数が不正です")
                    for c in items:
                        descend("standard", validate_id(c["name"]), who, scope, group, c["inputs"])
                return depth, total
            validate_id(n)
            check(n != "service_bindings", "内部登録専用です")
            manifest = candidate if candidate and n == name else release(db, n) if db else None
            if manifest:
                if group:
                    check(
                        manifest["team"] == group.name and manifest["config"] == config,
                        "公開構成が不一致",
                    )
                if manifest is not candidate:
                    verified(org, manifest)
                h = manifest["python"]
                children = [
                    {"name": k, "role": manifest["contracts"][k]["role"]}
                    for k in manifest["children"]
                ]
                side = digest(manifest)
            else:
                from .workflows import source_path

                raw = (source_path(org, n) if db else workflow_path(org, n)).read_bytes()
                h = sha(raw)
                children, side, warnings = declarations(org, n, raw)
                plan.warnings.extend(f"{path}: {v}" for v in warnings)
            if db and db.version >= 8:
                check(
                    not db.db.execute(
                        "SELECT 1 FROM invalid_versions WHERE kind='workflow' AND object_id=? AND version=?",
                        (n, h),
                    ).fetchone(),
                    "失効した版",
                )
            signature = [h, side]
            check(plan.signatures.setdefault(n, signature) == signature, "検査中に変更 " + path)
            plan.files[n] = h
            plan.records["path:" + path + repr((who, scope))] = [h, side]
            plan.records[repr(identity)] = [h, side, repr(dep)]
            children = [
                c
                for c in children
                if (not group or "teams" not in c or group.name in c["teams"])
                and _scope(c.get("from_scope", scope)) == scope
            ]
            check(len(children) <= width, "候補数上限")
            edges = plan.edges.setdefault((n, who, scope), set())
            plan.records["edges:" + repr(identity)] = []
            for c in children:
                typ = c.get("kind", "workflow")
                child = c["name"]
                target = c.get("role", who)
                sub = scope
                if "subtask" in c:
                    sub = _scope(c["subtask"])
                    if project:
                        check(
                            db.db.execute(
                                "SELECT 1 FROM task_edges WHERE project=? AND parent=? AND child=?",
                                (project, scope, sub),
                            ).fetchone(),
                            "未登録の下位タスク",
                        )
                inputs = c.get("inputs", {})
                if typ == "standard":
                    check(target == who and sub == scope, "標準手順の担当指定は不正です")
                edges.add(
                    (
                        typ,
                        child,
                        target,
                        sub,
                        digest(shape(child, inputs)) if typ == "standard" else None,
                    )
                )
                plan.records["edges:" + repr(identity)].append([typ, child, target, sub])
                descend(typ, child, target, sub, group, inputs)
                if manifest:
                    check(
                        plan.files[child] == manifest["children"][child],
                        "承認後に委任先の手順が変更されています",
                    )
            if manifest and manifest is not candidate:
                check(
                    not children or "dependency_files" in manifest, "依存定義を再承認してください"
                )
                for child, h0 in manifest.get("dependency_files", {}).items():
                    check(plan.signatures.get(child) == h0, "承認後に依存定義が変更されています")
            done[identity] = depth, total
            return depth, total
        except DependencyHold as exc:
            if len(stack) == 1:
                raise
            raise DependencyHold(f"{n}: {exc}") from exc
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            raise DependencyHold(f"DEPENDENCY_INVALID {path} ({type(exc).__name__})") from exc
        finally:
            stack.pop()

    visit("workflow" if standard is None else "standard", name, role, "root", team, standard)
    if project and db and any(plan.edges.values()):
        from .configuration import verify
        from .operations import OperationService

        active = OperationService(db).row()
        if org.home or active:
            check(
                org.home
                and active
                and active["config"] == org.root.name
                and db.version >= 9
                and db.db.execute(
                    "SELECT 1 FROM setup_plans WHERE config=? AND approved IS NOT NULL AND actor='user'",
                    (org.root.name,),
                ).fetchone(),
                "DEPENDENCY_UNAPPROVED " + name + " 親手順と依存定義を含む構成を再承認してください",
            )
            try:
                verify(org.root, org.root.name)
            except (ValueError, OSError) as exc:
                raise DependencyHold(
                    "DEPENDENCY_CHANGED " + name + " 承認構成が変更されています"
                ) from exc
            plan.records["approved_config"] = org.root.name
    return plan


def inspect_plan(org, name, team=None, candidate=None, *, role="secretary"):
    from contextlib import nullcontext

    from .ledger import read_only

    with (
        read_only(org) if (org.base / ".agokit" / "management.db").exists() else nullcontext(None)
    ) as db:
        return build(db, org, name, team, candidate=candidate, role=role)
