"""Explicit Python bindings for typed basic and workflow tools."""

import asyncio
import hashlib
import inspect
import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, get_type_hints

import yaml
from pydantic import ConfigDict, TypeAdapter, ValidationError, create_model

from .execution import _RESERVED, Access, ExecutionContext, OnHold
from .history import VersionManager
from .ledger import connect, now
from .organization import validate_id

INTERNAL = frozenset(
    [
        "send_request",
        "get_response",
        "get_activity",
        "cancel_request",
        "resolve_workspace",
        "transfer_artifact",
        "reserve_resources",
        "release_resources",
        "capture_snapshot",
        "append_event",
    ]
)
CONTROL = frozenset(
    ["cancel_request", "release_resources", "append_event", "reconcile_job", "cancel_job"]
)


@dataclass(frozen=True)
class ToolResult:
    status: str
    value: object = None
    error: str | None = None


@dataclass(frozen=True)
class Binding:
    function: Callable
    permissions: tuple[str, ...]
    internal: bool = False
    readonly: bool = False


@dataclass(frozen=True)
class BaseTool:
    name: str
    description: str
    binding: Binding
    permissions: frozenset
    inputs: type
    output: TypeAdapter
    timeout: int

    def get_schema(self):
        return {
            "name": self.name,
            "description": self.description,
            "input": self.inputs.model_json_schema(),
            "output": self.output.json_schema(),
        }

    def validate_input(self, args):
        if not isinstance(args, dict) or _RESERVED.intersection(args):
            raise ValueError("業務引数のみ指定してください。")
        result = self.inputs.model_validate(deepcopy(args), strict=True)
        return {key: getattr(result, key) for key in type(result).model_fields}


class BasicTool(BaseTool):
    pass


class WorkflowTool(BaseTool):
    pass


def _compile(spec, bindings):
    name = validate_id(spec["name"])
    kind = spec["type"]
    cls, key = {"basic": (BasicTool, "handler"), "workflow": (WorkflowTool, "workflow")}[kind]
    if set(spec) - {"name", "type", "description", key, "permissions", "visibility", "timeout"}:
        raise ValueError("ツール定義に未知の項目があります。")
    binding = bindings[spec[key]]
    permissions = spec["permissions"]
    if not isinstance(permissions, list) or not all(
        isinstance(p, str) and p.strip() for p in permissions
    ):
        raise ValueError("権限の一覧が必要です。")
    visible = spec.get("visibility", "public")
    if (
        visible not in ("public", "internal")
        or (visible == "internal") != binding.internal
        or (name in INTERNAL and not binding.internal)
        or not set(binding.permissions) <= set(permissions)
        or not permissions
    ):
        raise ValueError("公開範囲または必要権限が不正です。")
    timeout = spec.get("timeout", 120)
    fn = binding.function
    hints = get_type_hints(fn)
    parameters = list(inspect.signature(fn).parameters.values())
    if (
        not inspect.iscoroutinefunction(fn)
        or not parameters
        or parameters[0].name != "ctx"
        or hints.get("ctx") is not ExecutionContext
        or type(timeout) is not int
        or timeout < 1
    ):
        raise ValueError("非同期関数と実行情報、正の期限が必要です。")
    fields = {}
    for p in parameters[1:]:
        if (
            p.name in _RESERVED
            or p.kind not in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
            or hints.get(p.name, Any) is Any
        ):
            raise ValueError("引数の型と名前を確認してください。")
        fields[p.name] = (hints[p.name], ... if p.default is p.empty else p.default)
    if hints.get("return", Any) is Any:
        raise ValueError("戻り値の型が必要です。")
    model = create_model(
        name + "Input", __config__=ConfigDict(extra="forbid", validate_default=True), **fields
    )
    tool = cls(
        name,
        spec.get("description", ""),
        binding,
        frozenset(permissions),
        model,
        TypeAdapter(hints["return"]),
        timeout,
    )
    tool.get_schema()
    return tool


@dataclass(frozen=True)
class ToolRegistry:
    version: str
    tools: MappingProxyType

    @classmethod
    def build(cls, version, definitions, implementations, *, previous=None):
        raw = yaml.safe_load(definitions)
        tools = {}
        for spec in raw if isinstance(raw, list) else [raw]:
            try:
                tool = _compile(spec, implementations)
            except (KeyError, NameError, TypeError) as exc:
                raise ValueError("未登録の実装または未解決の型です。") from exc
            if tool.name in tools:
                raise ValueError("ツール名が重複しています。")
            old = previous.tools.get(tool.name) if previous else None
            if old and (
                type(old) != type(tool)
                or tool.binding.internal != old.binding.internal
                or old.binding.readonly != tool.binding.readonly
                or not old.permissions <= tool.permissions
                or tool.timeout > old.timeout
                or any(old.get_schema()[k] != tool.get_schema()[k] for k in ("input", "output"))
            ):
                raise ValueError("互換性または必須条件を維持できません。")
            tools[tool.name] = tool
        return cls(version, MappingProxyType(tools))

    def resolve(self, name):
        if name not in self.tools:
            raise ValueError("未登録の操作です。")
        return self.tools[name]

    def list_available(self, ctx, check):
        if ctx.config_version != self.version:
            return []
        return [
            t.get_schema()
            for t in self.tools.values()
            if not t.binding.internal and all(check(ctx, p) is Access.ALLOW for p in t.permissions)
        ]


def reconcile_call(ledger, token, actor, evidence, *, completed):
    if not actor or not evidence.strip() or type(completed) is not bool:
        raise ValueError("照合者と根拠が必要です。")
    row = ledger.db.execute(
        """UPDATE invocations SET state=?,evidence=? WHERE token=?
        AND state='unknown' RETURNING job""",
        ("completed" if completed else "failed", evidence, token),
    ).fetchone()
    if not row:
        raise ValueError("未照合の呼び出しがありません。")
    ledger._record(row[0], None, "tool_reconciled", ledger._job(row[0])["state"], actor=actor)


async def invoke(executor, registry, ctx, args, *, org, token, internal, available):
    name = ctx.call_path[-1]
    tool = registry.tools.get(name)
    if (
        not tool
        or registry.version != ctx.config_version
        or (tool.binding.internal and not internal)
    ):
        return ToolResult("denied", error="unavailable")
    if org and org.home and not (internal and name in CONTROL):
        from .intake import activity

        try:
            with activity(
                org, "registry", [ctx.job_id, ctx.attempt_id, name, token], job=ctx.job_id
            ):
                return await _invoke(
                    executor, tool, name, ctx, args, org, token, internal, available
                )
        except OnHold:
            return ToolResult("hold", error="intake")
    return await _invoke(executor, tool, name, ctx, args, org, token, internal, available)


async def _invoke(executor, tool, name, ctx, args, org, token, internal, available):
    try:
        values = tool.validate_input(args)
    except (TypeError, ValueError):
        return ToolResult("error", error="input")
    try:
        for permission in sorted(tool.permissions):
            executor.authorize(ctx, permission)
        executor.authorize(ctx, name)
        if not (internal and name in CONTROL) and not available():
            return ToolResult("hold", error="resource")
        if not tool.binding.readonly:
            if not org or not ctx.job_id or not token or org.name != ctx.organization_id:
                return ToolResult("denied", error="missing_identity")
            identity = ctx.history()
            for key in ("deadline", "session_id"):
                del identity[key]
            digest = hashlib.sha256(
                json.dumps([identity, args], sort_keys=True, allow_nan=False).encode()
            ).hexdigest()
            with connect(org) as db:
                prior = db.db.execute(
                    "SELECT digest,state FROM invocations WHERE token=?", (token,)
                ).fetchone()
                if prior:
                    if prior["digest"] != digest:
                        return ToolResult("denied", error="token_collision")
                    return ToolResult("unknown" if prior["state"] == "unknown" else "duplicate")
                job = db._job(ctx.job_id)
                if job["current_attempt"] != ctx.attempt_id or job["project"] != ctx.project_id:
                    return ToolResult("denied", error="stale")
                if not (internal and name in CONTROL):
                    from .intake import gate

                    gate(db)
                    VersionManager(db).check(ctx.job_id, ctx.attempt_id)
                    if (
                        job["state"] != "running"
                        or db.db.execute(
                            "SELECT 1 FROM invocations WHERE job=? AND state='unknown'",
                            (ctx.job_id,),
                        ).fetchone()
                    ):
                        return ToolResult("hold", error="unresolved")
                for permission in sorted(tool.permissions):
                    executor.authorize(ctx, permission)
                executor.authorize(ctx, name)
                if db.db.execute(
                    "SELECT 1 FROM invocations WHERE job=? AND operation=? AND state='unknown'",
                    (ctx.job_id, name),
                ).fetchone():
                    return ToolResult("hold", error="unresolved")
                db.db.execute(
                    "INSERT INTO invocations VALUES (?,?,?,?,?,'unknown',?,NULL)",
                    (token, ctx.job_id, ctx.attempt_id, name, digest, now()),
                )
        seconds = min(tool.timeout, (ctx.deadline - executor._clock()).total_seconds())
    except OnHold:
        return ToolResult("hold", error="permission")
    except (ValueError, TimeoutError):
        return ToolResult("denied", error="permission")
    try:
        if seconds <= 0:
            raise TimeoutError
        async with asyncio.timeout(seconds):
            value = await tool.binding.function(ctx, **values)
        value = tool.output.validate_python(value, strict=True)
        if not tool.binding.readonly:
            with connect(org) as db:
                db.db.execute(
                    "UPDATE invocations SET state='completed' WHERE token=? AND state='unknown'",
                    (token,),
                )
        return ToolResult("success", value)
    except Exception as exc:  # noqa: BLE001 - plugin failures must not leak payloads
        code = "output" if isinstance(exc, ValidationError) else type(exc).__name__
        return ToolResult("error" if tool.binding.readonly else "unknown", error=code)
