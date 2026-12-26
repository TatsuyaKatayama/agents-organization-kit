"""Compact authoring hints and offline checks of the Python composition subset."""

import ast
import asyncio
import inspect

from .library import overrides
from .organization import Organization
from .service_runtime import CONTRACTS
from .workflows import Context, Team, workflow_path

PURPOSES = {
    "sequence": "順次実行",
    "distribute": "並列分担",
    "approval": "決裁 承認",
    "acceptance": "検収",
    "handoff": "引き渡し",
    "consult": "相談 質問",
    "meeting": "会議 意見集約 議事録",
    "instruction": "指示 作業依頼",
    "report": "報告",
    "review": "監査 審査 レビュー",
    "quality": "作成と審査を一巡",
    "wait": "進捗 待機",
    "recover": "照合 復旧",
    "budget": "予算見通し",
    "adjustment": "配分変更",
    "funded": "予約と精算",
    "machine": "マシン構築",
    "deploy": "並列配置 配布",
    "bootstrap": "初期セットアップ",
    "retrospective": "振り返り",
    "change": "変更適用",
    "improve": "改善",
    "external_job": "長時間ジョブ",
    "prepare_monitor": "監視準備",
    "user_workflow": "子ワークフロー",
    "review-organization": "組織設計レビュー",
}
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


def parts(org, query="", detail=None):
    if detail:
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
            return {**data, "example": "await " + example, "returns": fields}
        return {
            **data,
            "example": f'await ctx.standard("step", "{detail}", inputs, operations=ops, authorize=policy)',
            "operations": ops.split(),
            "returns": "state run",
            "dependency": detail,
        }
    return {k: PURPOSES[k] for k in CONTRACTS if query.lower() in k + " " + PURPOSES[k]}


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
_METHODS = {"instruct", "consult", "audit", "meeting", "run"}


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
