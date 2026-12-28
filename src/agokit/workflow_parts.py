"""Compact authoring hints and offline checks of the Python composition subset."""

import ast
import asyncio
import inspect

from .dialogue import PURPOSES
from .library import overrides
from .organization import Organization
from .service_runtime import CONTRACTS
from .workflows import Context, Team, workflow_path

EXAMPLES = {
    "consult": ('ctx.consult("peer", task)', "job state response"),
    "instruction": ('ctx.instruct("author", task)', "job state response ref"),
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
    "startup": {
        "purpose": "組織立ち上げ Mintzberg 関係者 能力確認",
        "example": 'await ctx.startup({"reviewer":"read"})',
        "inputs": [
            "checks: 役割→role/read/submit",
            "key: 手順内の一意な名前",
            "probes: 役割→ツール名→確認指示",
        ],
        "returns": "役割別の報告、操作試験、確認理由",
        "failure": "未確認部分は秘書が判断。無断で再送しない",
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
    ast.Expr,
    ast.Not,
    ast.UnaryOp,
)
_METHODS = {"startup", "instruct", "consult", "audit", "meeting", "run"}


def checked(data):
    tree = ast.parse(data)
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
    for node in ast.walk(tree):
        ok = isinstance(node, _ALLOWED)
        if isinstance(node, ast.Attribute):
            ok = (
                isinstance(node.value, ast.Name)
                and node.value.id == "ctx"
                and node.attr in _METHODS
            )
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            ok = node.id not in ("ctx", "range", "ValueError", "str", "run")
        if isinstance(node, ast.Call):
            ok = isinstance(node.func, ast.Attribute) or (
                isinstance(node.func, ast.Name) and node.func.id in ("range", "ValueError", "str")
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
            raise ValueError(f"模擬対象外 {type(node).__name__} 行{getattr(node, 'lineno', 0)}")
    # Only the validated function, never module statements or user imports.
    space = {"__builtins__": {"range": range, "str": str, "ValueError": ValueError}}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<mock>", "exec"), space)  # noqa: S102
    return space["run"]


class Fixture:
    def __init__(self, group, branch):
        self.group = group
        self.branch = branch
        self.calls = []

    def __getattr__(self, method):
        async def answer(*args, **kwargs):
            params = (
                inspect.signature(getattr(Context, method)).bind(self, *args, **kwargs).arguments
            )
            self.calls.append(method)
            for field in (
                "recipient",
                "role",
                "chair",
                "recorder",
                "reviewer",
                "author",
                "organizer",
            ):
                if field in params and params[field] not in self.group.members:
                    raise ValueError(f"未登録の役割 {params[field]}")
            if method in ("consult", "instruct", "run"):
                text = params[
                    {"consult": "question", "instruct": "instruction", "run": "task"}[method]
                ]
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("依頼文が必要です")
            if method == "startup":
                from .startup import validate

                validate(self.group, params["checks"])
                return {
                    role: {"response": "mock", "capability": self.branch}
                    for role in params["checks"]
                }
            if method == "audit":
                items = params["conditions"]
                if (
                    params["author"] == params["reviewer"]
                    or not isinstance(items, list)
                    or not items
                    or not all(isinstance(i, str) and i.strip() for i in items)
                ):
                    raise ValueError("審査役または条件が不正です")
                return {
                    "branch": self.branch,
                    "review": {
                        "checks": dict.fromkeys(items, "pass" if self.branch == "pass" else "fail")
                    },
                }
            if method == "meeting":
                people = params["members"]
                if (
                    not people
                    or len(set(people)) != len(people)
                    or not isinstance(people, list)
                    or not set(people) <= self.group.members.keys()
                ):
                    raise ValueError("参加者が不正です")
                return {"branch": "report", "minutes": {"text": "mock", "ref": "1"}, "record": {}}
            reply = {"job": len(self.calls), "response": "mock", "state": "approval"}
            if method == "instruct":
                reply["ref"] = "1"
            return reply

        return answer


def mock(org, name, team, draft=False):
    from .authoring import workflow_check

    if draft:
        org = Organization.load(org.base, draft=True)
    group = Team.load(org, team)
    info = workflow_check(org, name)
    fn = checked(workflow_path(org, name).read_bytes())
    paths = {}
    for branch in ("pass", "revise"):
        ctx = Fixture(group, branch)
        try:
            output = asyncio.run(fn(ctx, "task"))
        except (TypeError, KeyError, IndexError, NameError, AttributeError) as exc:
            raise ValueError(f"{branch} 模擬入出力の不一致 {exc}") from exc
        if type(output) is not str:
            raise ValueError("戻り値には文字列が必要です")
        paths[branch] = ctx.calls
    return {**info, "paths": paths, "acp_calls": 0, "unexecuted_overrides": sorted(overrides(org))}
