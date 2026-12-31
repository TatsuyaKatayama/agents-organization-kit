"""Version one of the local management interface."""

import json
from pathlib import Path

from .execution import ExecutionContext
from .ledger import connect
from .scheduler import check
from .service_queue import Queue
from .service_runtime import inventory
from .service_worker import alive, status


def register(commands):
    sub = commands.add_parser("service", help="常駐サービスへの委託と進捗").add_subparsers(
        required=True
    )

    def command(name):
        p = sub.add_parser(name)
        p.set_defaults(action="extension", handler=manage, operation=name)
        return p

    p = command("initial-setup-stage")
    p.add_argument("phase", choices=("diagnose", "base", "connect", "definitions", "common"))
    p.add_argument("document", type=Path)
    p.add_argument("--plan")
    p.add_argument("--machine")
    p = command("setup-stage")
    p.add_argument(
        "phase",
        choices=("diagnose", "base", "connect", "definitions", "common", "individual", "test"),
    )
    p.add_argument("--plan", required=True)
    p.add_argument("--machine")
    command("library").add_argument("name", nargs="?")
    command("submit").add_argument("document", type=Path)
    p = command("show")
    p.add_argument("key")
    p.add_argument("--detail", action="store_true", help="直近の障害の保護済み例外文と呼び出し経路")
    p = command("events")
    p.add_argument("project")
    p.add_argument("--after", type=int, default=0)
    p.add_argument("--notifications", action="store_true")
    for name in ("pause", "resume", "cancel"):
        command(name).add_argument("key")
    p = command("sync")
    p.add_argument("key")
    p.add_argument("--apply", action="store_true", help="決裁済みの旧形式保留を再実行せず確定する")
    p = command("reconcile")
    p.add_argument("key")
    p.add_argument("outcome", choices=("absent", "confirmed", "stopped"))
    p.add_argument("--evidence", required=True)
    p.add_argument("--result", type=Path)
    p = command("schedule")
    p.add_argument("verb", choices=("create", "list", "update", "pause", "resume", "delete"))
    p.add_argument("key", nargs="?")
    p.add_argument("document", type=Path, nargs="?")
    command("trigger").add_argument("document", type=Path)
    command("untrigger").add_argument("key")


def manage(org, operation, **args):
    if operation == "initial-setup-stage":
        from .organization import Organization
        from .templates.initial_setup import build

        draft = Organization.load(org.base, draft=True)
        data = json.loads(args["document"].read_text(encoding="utf8"))
        try:
            parent = build(draft, data)
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError("初期構築の設定が不足しています") from exc
        if not args.get("plan"):
            return {"plan": parent.digest, "applied": False}
        return parent.stage(
            args["plan"],
            args["phase"],
            machine=args.get("machine"),
            finish=args["phase"] == "common" and not args.get("machine"),
        )
    if operation == "setup-stage":
        import runpy

        from .bootstrap import Bootstrap
        from .operations import OperationService

        with connect(org) as db:
            ops = OperationService(db)
            row = ops.row()
            check(row and row["state"] == "closed", "受付を閉じてください")
            ops._verify(row)
        factory = runpy.run_path(str(org.root / "workflows/service_bindings.py")).get("bootstrap")
        check(callable(factory), "bootstrap が未登録です")
        parent = factory(org)
        check(isinstance(parent, Bootstrap) and parent.org.base == org.base, "対象組織が異なります")
        return parent.stage(args["plan"], args["phase"], machine=args.get("machine"))
    if operation == "library":
        return inventory(org, args.get("name"))

    def read(p):
        return json.loads(p.read_text(encoding="utf-8-sig"))

    data = read(args["document"]) if args.get("document") else None
    key = args.get("key")
    with connect(org) as db:
        q = Queue(db)
        try:
            if operation == "submit":
                gen = q.ops.require_open()
                check(
                    alive(org) and status(q.db, gen)["state"] == "ready", "常駐プロセスが未起動です"
                )
                return q.enqueue(data)
            if operation == "events":
                return q.events(**args)
            if operation == "show":
                return q.show(key, detail=args.get("detail", False))
            if operation == "schedule":
                if args["verb"] == "list":
                    return q.schedules()
                return q.schedule(key, args["verb"], data)
            if operation == "trigger":
                return q.trigger(data)
            if operation == "untrigger":
                check(
                    q.db.execute(
                        "UPDATE service_triggers SET enabled=0 WHERE id=?", (key,)
                    ).rowcount,
                    "購読がありません",
                )
                return {"id": key, "enabled": False}
            if operation == "sync":
                return q.sync(key, apply=args["apply"])
            if operation == "reconcile":
                return q.control(
                    key,
                    args["outcome"],
                    args["evidence"],
                    read(args["result"]) if args["result"] else None,
                )
            return q.control(key, operation)
        except (KeyError, AttributeError, TypeError, OverflowError) as exc:
            raise ValueError("依頼の必須項目と型を確認してください") from exc


def service_tools(org, version, authorize):
    from .registry import Binding, ToolRegistry

    def scope(ctx, action, request):
        check(
            ctx.organization_id == org.name
            and ctx.config_version == org.root.name
            and ctx.project_id
            and authorize(ctx, action, request) is True,
            "案件の権限がありません",
        )
        return ctx.project_id

    async def service_events(
        ctx: ExecutionContext, after: int = 0, notifications: bool = False
    ) -> dict:
        project = scope(ctx, "events", {})
        return manage(org, "events", project=project, after=after, notifications=notifications)

    async def service_progress(ctx: ExecutionContext, run_id: str) -> dict:
        project = scope(ctx, "show", {"id": run_id})
        with connect(org) as db:
            q = Queue(db)
            check(q.get(run_id)["project"] == project, "対象案件が異なります")
            return q.show(run_id)

    async def service_submit(ctx: ExecutionContext, document: str) -> dict:
        spec = json.loads(document)
        check(
            ctx.executor_id == org.secretary
            and ctx.project_id == spec["project"]
            and scope(ctx, "submit", spec) == spec["project"],
            "秘書の委託権限がありません",
        )
        with connect(org) as db:
            q = Queue(db)
            gen = q.ops.require_open()
            check(alive(org) and status(q.db, gen)["state"] == "ready", "常駐プロセスが未起動です")
            return q.enqueue(spec)

    async def request_procedure(ctx: ExecutionContext, document: str) -> dict:
        from .procedures import submit

        try:
            scope(ctx, "request_procedure", json.loads(document))
            with connect(org) as db:
                return submit(db, ctx, document)
        except (TypeError, ValueError, KeyError) as exc:
            # The transaction has rolled back. A refused request is not an uncertain dispatch.
            reason = str(exc)
            if reason in ("unconnected", "clarification_required"):
                return {"state": "held", "reason": reason}
            return {
                "state": "denied",
                "reason": "unauthorized" if reason == "unauthorized" else "invalid_request",
            }

    async def request_result(ctx: ExecutionContext, run_id: str) -> dict:
        from .procedures import result

        scope(ctx, "request_result", {"id": run_id})
        with connect(org) as db:
            return result(db, ctx, run_id)

    bindings = {}
    definitions = []
    for fn in (service_events, service_progress, service_submit, request_procedure, request_result):
        key = fn.__name__
        permission = "service.submit" if fn is service_submit else "service.read"
        if fn in (request_procedure, request_result):
            permission = "service." + key
        bindings[key] = Binding(
            fn, (permission,), readonly=fn not in (service_submit, request_procedure)
        )
        definitions.append(
            {"name": key, "type": "basic", "handler": key, "permissions": [permission]}
        )
    return ToolRegistry.build(version, json.dumps(definitions), bindings)
