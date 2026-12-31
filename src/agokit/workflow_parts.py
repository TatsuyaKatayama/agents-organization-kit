"""Compact authoring hints and offline checks of the Python composition subset."""

import ast
import asyncio
import inspect
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from . import coordination
from .dialogue import PURPOSES
from .library import overrides
from .mediation import _scope
from .mock_operations import MockOperations
from .mock_paths import InjectedError, Interrupted, PathTrace
from .organization import Organization
from .service_runtime import CONTRACTS
from .workflows import STARTUP_REMOVED, Context, Team, workflow_path

EXAMPLES = {
    "consult": ('ctx.consult("peer", task)', "job state response work_result"),
    "instruction": ('ctx.instruct("author", task)', "job state response work_result ref"),
    "review": (
        'ctx.audit("author", "auditor", text, ["要求一致"])',
        "branch(pass/revise) review.checks",
    ),
    "meeting": (
        'ctx.meeting("chair", ["a","b"], task, recorder="clerk")',
        "minutes.text record branch",
    ),
}


CONTEXT = {
    "organization_lookup": {
        "purpose": "組織照会 上司 部下 相談先",
        "example": 'ctx.organization_lookup("consult")',
        "returns": "チーム内の照会結果",
    },
    "workspace": {
        "purpose": "作業場所 パス",
        "example": 'ctx.workspace / "outline.json"',
        "returns": "pathlib.Path 属性。呼出し不可",
        "failure": "未作成のファイルは読み取れない",
    },
    "run": {
        "purpose": "子手順の実行",
        "example": 'await ctx.run("verify", task)',
        "inputs": ["name: str", "task: str"],
        "returns": "dict。state を確認し、完了時に response を参照",
        "failure": "依存未宣言や委任権限不足は実行不可。待機時は子の状態を確認",
    },
}
TYPES = {
    "consult": "role: str, question: str → dict (response: str)",
    "instruction": "recipient: str, instruction: str → dict (response: str)",
    "review": "author: str, reviewer: str, artifact: str, conditions: list[str] → dict (review.checks: dict[str, str])",
    "meeting": "chair: str, members: list[str], topic: str, recorder: str → dict (minutes.text: str)",
}


def parts(org, query="", detail=None):
    if detail == "startup":
        raise ValueError(STARTUP_REMOVED)
    if detail:
        if detail in CONTEXT:
            return {"name": detail, "source": "context", **CONTEXT[detail]}
        if detail == "review-organization":
            return {
                "name": detail,
                "purpose": PURPOSES[detail],
                "inputs": CONTRACTS[detail][0].split(),
                "procedure": "standard/review-organization",
            }
        if detail not in CONTRACTS:
            raise ValueError("標準手順がありません")
        args, ops = CONTRACTS[detail]
        data = {
            "source": "user" if detail in overrides(org) else "builtin",
            "name": detail,
            "purpose": PURPOSES[detail],
            "inputs": args.split(),
        }
        if detail in EXAMPLES:
            example, fields = EXAMPLES[detail]
            return {
                **data,
                "example": "await " + example,
                "returns": fields,
                "types": TYPES[detail],
                "optional": "inputs: 参照パス配列、outputs: 提出パス配列（path と target_chars または target_bytes も可）",
                "session": "担当別に継続。source に内部IDまたは new（会議は役割別辞書も可）。回答・報告・review・minutes の session が最新ID",
                "submission": "指定時は "
                + {
                    "consult": "回答",
                    "instruction": "報告",
                    "review": "review",
                    "meeting": "minutes",
                }[detail]
                + " に outputs（新規・更新）/ uncollected_outputs / collection。resubmit=False で再提出依頼なし",
                "failure": "未完了は保留または例外。権限拒否時は再送しない",
            }
        return {
            **data,
            "example": f'await ctx.standard("step", "{detail}", inputs, operations=ops, authorize=policy)',
            "operations": ops.split(),
            "returns": "state run",
            "dependency": detail,
        }
    found = {k: PURPOSES[k] for k in CONTRACTS if query.lower() in k + " " + PURPOSES[k]}
    if query:
        found.update(
            {k: v["purpose"] for k, v in CONTEXT.items() if query.lower() in k + " " + v["purpose"]}
        )
    return found


# No imports, unbounded loops, object traversal, decorators or arbitrary calls.
_ALLOWED = (
    ast.Module,
    ast.With,
    ast.withitem,
    ast.AsyncFunctionDef,
    ast.arguments,
    ast.arg,
    ast.Assign,
    ast.Name,
    ast.Store,
    ast.Load,
    ast.Constant,
    ast.If,
    ast.For,
    ast.Break,
    ast.Continue,
    ast.Return,
    ast.Await,
    ast.Call,
    ast.Attribute,
    ast.keyword,
    ast.List,
    ast.Tuple,
    ast.Dict,
    ast.Compare,
    ast.Eq,
    ast.NotEq,
    ast.Subscript,
    ast.Raise,
    ast.Try,
    ast.ExceptHandler,
    ast.Pass,
    ast.Expr,
    ast.Not,
    ast.UnaryOp,
)
_METHODS = {"instruct", "consult", "audit", "meeting", "run", "standard"}


def checked(data):
    tree = ast.parse(data)
    # Recognize the spelling, but never load a module from the workflow directory.
    has_json = False
    for stmt in tree.body[:]:
        if (
            isinstance(stmt, ast.Import)
            and len(stmt.names) == 1
            and stmt.names[0].name == "json"
            and not stmt.names[0].asname
        ):
            tree.body.remove(stmt)
            has_json = True
    functions = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)]
    if len(functions) != 1 or functions[0].name != "run":
        raise ValueError("run が必要です")
    fn = functions[0]
    if (
        [a.arg for a in fn.args.args] != ["ctx", "task"]
        or fn.decorator_list
        or fn.args.defaults
        or fn.returns
        or fn.args.kwonlyargs
        or fn.args.posonlyargs
        or fn.args.vararg
        or fn.args.kwarg
        or any(a.annotation for a in fn.args.args)
    ):
        raise ValueError("模擬対象は async def run(ctx, task) のみです")
    bound = 1
    awaited = {n.value for n in ast.walk(fn) if isinstance(n, ast.Await)}
    stages = {n.context_expr for n in ast.walk(fn) if isinstance(n, ast.withitem)}
    for node in ast.walk(tree):
        ok = isinstance(node, _ALLOWED)
        if isinstance(node, ast.withitem):
            call = node.context_expr
            ok = (
                node.optional_vars is None
                and isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "stage"
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "ctx"
            )
        if isinstance(node, ast.ExceptHandler):
            ok = (
                isinstance(node.type, ast.Name)
                and node.type.id == "ValueError"
                and node.name is None
            )
            if ok:
                node.type.id = "_InjectedError"
        if isinstance(node, ast.Attribute):
            ok = isinstance(node.value, ast.Name) and (
                (
                    node.value.id == "ctx"
                    and node.attr in _METHODS | {"stage"}
                    and isinstance(node.ctx, ast.Load)
                )
                or (
                    has_json
                    and node.value.id == "json"
                    and node.attr == "dumps"
                    and isinstance(node.ctx, ast.Load)
                )
            )
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            ok = node.id not in (
                "ctx",
                "range",
                "ValueError",
                "str",
                "run",
                "_InjectedError",
                "json",
            )
        if isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "stage"
                and node not in stages
            ):
                raise ValueError("ctx.stage は with で使用してください")
            ok = isinstance(node.func, ast.Attribute) or (
                isinstance(node.func, ast.Name) and node.func.id in ("range", "ValueError", "str")
            )
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in _METHODS
                and node not in awaited
            ):
                raise ValueError(f"行{node.lineno} ctx.{node.func.attr} には await が必要です")
            if isinstance(node.func, ast.Attribute) and node.func.attr == "dumps":
                ok = len(node.args) == 1 and all(
                    k.arg in ("ensure_ascii", "sort_keys")
                    and isinstance(k.value, ast.Constant)
                    and type(k.value.value) is bool
                    for k in node.keywords
                )
        if isinstance(node, ast.For):
            r = node.iter
            ok = (
                isinstance(r, ast.Call)
                and isinstance(r.func, ast.Name)
                and r.func.id == "range"
                and len(r.args) == 1
                and isinstance(r.args[0], ast.Constant)
                and type(r.args[0].value) is int
                and 1 <= r.args[0].value <= 20
            )
            if ok:
                bound *= r.args[0].value
                ok = bound <= 100
        if not ok:
            raise ValueError(
                f"模擬対象外 {type(node).__name__} 行{getattr(node, 'lineno', 0)}。許可された構文・呼出しに絞るか隔離試験を使ってください"
            )
    # Only the validated function, never module statements or user imports.
    space = {
        "json": SimpleNamespace(dumps=json.dumps),
        "_InjectedError": InjectedError,
        "__builtins__": {"range": range, "str": str, "ValueError": ValueError},
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<mock>", "exec"), space)  # noqa: S102
    return space["run"], {n.lineno for n in ast.walk(fn) if isinstance(n, ast.Await)}


class Fixture:
    stage = staticmethod(Context.stage)

    def __init__(self, group, branch, role="secretary", case=None, plan=None):
        self.plan = plan
        self.trace = PathTrace(branch, case or {})
        self.group = group
        self.role = role
        self.branch = branch
        self.calls = []
        self.children = set()

    def validate(self, name, data):
        roles = [
            data[k]
            for k in (
                "recipient",
                "role",
                "chair",
                "recorder",
                "reviewer",
                "author",
                "organizer",
                "inspector",
            )
            if k in data and data[k] is not None
        ]
        if name == "meeting":
            roles.extend(data["members"])
        for role in roles:
            if role not in self.group.members and role != "secretary":
                raise ValueError(f"未登録の役割 {role}")
        if name == "run" and data.get("role") and data["role"] != self.role:
            coordination.allow(self.group, "delegate", self.role, data["role"])
        if name == "instruction":
            self.contact("delegate", data["recipient"])
        if name == "consult":
            self.contact("consult", data["role"])
        if name == "review":
            self.contact("consult", data["reviewer"])
        if name == "meeting":
            for person in [
                *data["members"],
                data["chair"],
                data.get("recorder") or data["organizer"],
            ]:
                self.contact("consult", person)
        if name == "instruction" and (
            not isinstance(data["instruction"], str) or not data["instruction"].strip()
        ):
            raise ValueError("依頼文が必要です")

    def contact(self, relation, recipient):
        coordination.allow(self.group, relation, self.role, recipient)
        if recipient not in self.group.members:
            raise ValueError(f"依頼先がチームにありません: {recipient}")

    async def _simple(self, name, inputs, key, **options):
        return await self._standard(key or f"step-{len(self.calls)}", name, inputs)

    async def _standard(self, key, name, inputs, **options):
        options.pop("source", None)
        if any(value is not None for value in options.values()):
            raise ValueError("外部の操作・権限関数は模擬対象外です")
        ops = MockOperations(self.role, self.branch, len(self.calls), self.children, self.validate)
        return await ops.run(key, name, inputs)

    def __getattr__(self, method):
        async def answer(*args, **kwargs):
            fn = getattr(Context, method)
            params = inspect.signature(fn).bind(self, *args, **kwargs).arguments
            line = sys._getframe(1).f_lineno

            async def execute(choice):
                self.branch = choice
                self.calls.append(method)
                if self.plan and method in ("run", "standard"):
                    self.plan.allow(
                        (self.plan.root, self.role, "root"),
                        "workflow" if method == "run" else "standard",
                        params["name"],
                        params.get("role") or self.role,
                        _scope(params.get("subtask") or "root"),
                        params.get("inputs"),
                    )
                if method == "run":
                    self.validate(method, params)
                    if not isinstance(params["task"], str) or not params["task"].strip():
                        raise ValueError("依頼文が必要です")
                    self.children.add(params["name"])
                    return {"job": len(self.calls), "state": "completed", "response": "mock"}
                if method == "standard":
                    return await self._standard(*args, **kwargs)
                return await fn(self, *args, **kwargs)

            return await self.trace.call(line, method, params, execute)

        return answer


async def simulate(fn, ctx, lines):
    task = ctx.trace.case.get("task", "task")
    try:
        try:
            output = await fn(ctx, task)
        except Interrupted:
            output = await fn(ctx, task)
    except InjectedError:
        output = "exception"
    except (TypeError, KeyError, IndexError, NameError, AttributeError) as exc:
        raise ValueError(f"{ctx.trace.mode} 模擬入出力の不一致 {exc}") from exc
    return ctx.trace.finish(output, lines)


def mock(org, name, team, draft=False, scenario=None, role="secretary"):
    from .authoring import workflow_plan

    if draft:
        org = Organization.load(org.base, draft=True)
    group = Team.load(org, team)
    if role != "secretary" and role not in group.members:
        raise ValueError(f"実行元がチームにありません: {role}")
    if scenario is not None:
        scenario = json.loads(Path(scenario).read_text(encoding="utf-8-sig"))
        if not isinstance(scenario, dict):
            raise ValueError("scenario は JSON オブジェクトで指定してください")
    info, plan = workflow_plan(org, name, group, role)
    fn, lines = checked(workflow_path(org, name).read_bytes())
    paths = {}
    cases = {}
    children = set()
    modes = ["pass", "revise"]
    if scenario is not None:
        modes.append("custom")
    for mode in modes:
        ctx = Fixture(group, mode, role, case=scenario if mode == "custom" else None, plan=plan)
        cases[mode] = asyncio.run(simulate(fn, ctx, lines))
        if mode in ("pass", "revise"):
            paths[mode] = ctx.calls
        if mode == "revise" and any(s["branch"] == "revise" for s in ctx.trace.steps):
            modes.append("revise_then_pass")
        children.update(ctx.children)
    return {
        **info,
        "paths": paths,
        "cases": cases,
        "unexecuted_children": sorted(children),
        "acp_calls": 0,
        "unexecuted_overrides": sorted(overrides(org)),
    }
