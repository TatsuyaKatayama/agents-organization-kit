"""Grant the bridge one event per deployment and operation."""

import json

from .execution import ExecutionContext
from .registry import Binding, ToolRegistry
from .workflow_gate import interact, require


def registry(org):
    def invoke(ctx, operation, body="", choice=""):
        (ref,) = ctx.target_refs
        require(ref.kind == "workflow_gate" and ctx.executor_id and ctx.role_id and ctx.project_id)
        return interact(
            org,
            int(ref.object_id),
            ctx.role_id,
            operation,
            ref.version,
            body,
            choice,
            agent=ctx.executor_id,
            project=ctx.project_id,
        )

    async def route_actions(ctx: ExecutionContext) -> dict:
        return invoke(ctx, "actions")

    async def meeting(ctx: ExecutionContext, stage: str, body: str, choice: str = "") -> dict:
        require(stage in ("open", "opinions", "proposals", "minutes", "select"))
        return invoke(ctx, stage, body, choice)

    async def request_approval(ctx: ExecutionContext, reason: str) -> dict:
        return invoke(ctx, "request", reason)

    bindings = {
        fn.__name__: Binding(fn, ("route." + fn.__name__,), readonly=fn == route_actions)
        for fn in (route_actions, meeting, request_approval)
    }
    specs = [
        {"name": k, "type": "basic", "handler": k, "permissions": list(v.permissions)}
        for k, v in bindings.items()
    ]
    return ToolRegistry.build("1", json.dumps(specs), bindings)


def register(flows):
    from .checkpoints import control

    for action in ("pause", "unpause", "cancel"):
        parser = flows.add_parser(action)
        parser.add_argument("job", type=int)
        parser.add_argument("--by", dest="role", required=True)
        parser.set_defaults(action="extension", handler=control, command=action)
    for operation in ("actions", "meeting", "request", "judge"):
        parser = flows.add_parser(operation)
        parser.add_argument("job", type=int)
        parser.add_argument("--by", dest="role", required=True)
        parser.set_defaults(action="extension", handler=interact)
        if operation != "actions":
            parser.add_argument("event")
            parser.add_argument("body")
            if operation == "request":
                parser.set_defaults(operation="request")
            elif operation == "judge":
                parser.add_argument("operation", choices=["approved", "rejected", "returned"])
            else:
                parser.add_argument(
                    "operation", choices=["open", "opinions", "proposals", "minutes", "select"]
                )
                parser.add_argument("--choice", default="")
