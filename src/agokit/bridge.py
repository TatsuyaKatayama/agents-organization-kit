"""Explicit, one-turn management requests from approved ACP deployments."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from .execution import ExecutionContext, OnHold, VersionRef
from .intake import gate
from .jobs import JobManager
from .ledger import connect, now
from .planning import fingerprint
from .runtime import DeploymentManager


class GuidanceHold(OnHold):
    pass


def unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("管理要求の項目が重複しています。")
        result[k] = v
    return result


@dataclass(frozen=True)
class RequestBridge:
    registry: object
    executor: object
    grants: dict

    policy: object = None
    required: tuple[tuple[str, str], ...] = ()

    def permitted(self, ctx, name, ref):
        from .discovery import OPERATIONS

        tool = self.registry.tools.get(name)
        if not tool or tool.binding.internal or not isinstance(ref, VersionRef):
            return False
        if self.policy is None:
            return name not in {
                *OPERATIONS,
                "meeting",
                "request_approval",
                "route_actions",
            } and ref.kind not in ("workflow_gate", "discovery")
        return self.policy.allowed(ctx, name, ref)

    def present(self, client, target, task):
        from .discovery import OPERATIONS
        from .ledger import read_only

        client.shown = {}
        client.meeting_stages = {}
        with read_only(client.org) as db:
            job = db._job(client.job)
        choices = {}
        categories = set()
        for name, targets in self.grants.get(target.name, {}).items():
            for alias, ref in targets.items():
                ctx = ExecutionContext(
                    organization_id=client.org.name,
                    config_version=self.registry.version,
                    project_id=job["project"],
                    job_id=client.job,
                    attempt_id=1,
                    request_id=client.request,
                    root_job_id=job["root"],
                    parent_job_id=job["parent"],
                    session_id=client.session,
                    executor_id=target.agent,
                    requester_id=target.agent,
                    role_id=client.route_role,
                    deployment_ref=VersionRef(
                        "deployment", target.name, target.summary()["revision"]
                    ),
                    task_refs=(client.route.task,) if client.route else (),
                    target_refs=(ref,),
                    call_path=(name,),
                    deadline=client.deadline,
                )
                if not self.permitted(ctx, name, ref):
                    continue
                if name == "meeting":
                    actions = self.policy.actions(ctx, ref)
                    if len(actions) != 1 or actions[0] not in (
                        "open",
                        "opinions",
                        "proposals",
                        "minutes",
                        "select",
                    ):
                        continue
                    client.meeting_stages[alias] = actions[0]
                choices.setdefault(name, []).append(alias)
                client.shown[name, alias] = ref
                if name in OPERATIONS and name.startswith("search_"):
                    categories.update(self.policy.categories(ctx, name))
        if any(key not in client.shown for key in self.required):
            raise GuidanceHold("必須操作の権限と現在の工程を確認してください")
        if not choices:
            return task
        hint = self.prompt(target.name, client.request, "", choices)
        if client.meeting_stages:
            hint += " meeting.stage=" + json.dumps(client.meeting_stages, ensure_ascii=False)
        if "organization_lookup" in choices:
            hint += " organization_lookup args.query=contacts/member:役割"
        if self.policy and len(hint) > 400:
            raise GuidanceHold("管理要求の案内が400字を超えました")
        for extra in (
            [" args:検索=query, 詳細=name,version"]
            if choices.keys() & (OPERATIONS.keys() - {"organization_lookup"})
            else []
        ) + ([" 分類 " + json.dumps(sorted(categories), ensure_ascii=False)] if categories else []):
            if len(hint + extra) <= 400:
                hint += extra
        return task + hint

    def prompt(self, deployment, request, task, choices=None):
        if deployment not in self.grants:
            raise ValueError("管理要求に未対応の配置です。")
        if choices is None:
            choices = {
                op: sorted(
                    alias
                    for alias, ref in targets.items()
                    if self.policy is None and self.permitted(None, op, ref)
                )
                for op, targets in self.grants[deployment].items()
            }
            choices = {k: v for k, v in choices.items() if v}
        example = {
            "agokit_request": {
                "request_id": request,
                "operation": "<操作>",
                "target": "<対象>",
                "args": {},
            }
        }
        if "request_procedure" in choices:
            task += "\n標準手順は request_procedure の args.document に id、team、procedure、inputs を含むJSON文字列を指定。結果照会は request_result の args.run_id に受付IDを指定。"
        return (
            f"{task}\n管理要求を返す場合に限り、次の形式のJSONだけを返してください。"
            f"\n{json.dumps(example, ensure_ascii=False)}"
            f"\n許可された操作と対象 {json.dumps(choices, ensure_ascii=False)}"
        )

    async def handle(self, org, client, target, reply, deadline):
        from .registry import ToolResult

        try:
            data = json.loads(reply, object_pairs_hook=unique)
        except (ValueError, RecursionError):
            return None
        if not isinstance(data, dict) or "agokit_request" not in data:
            return None
        req = data["agokit_request"]
        if (
            len(data) != 1
            or not isinstance(req, dict)
            or set(req) != {"request_id", "operation", "target", "args"}
            or not isinstance(req["args"], dict)
            or not all(
                isinstance(req[k], str) and req[k] for k in ("request_id", "operation", "target")
            )
        ):
            return ToolResult("denied", error="malformed")
        name = req["operation"]
        request = req["request_id"]
        ref = self.grants.get(target.name, {}).get(name, {}).get(req["target"])
        tool = self.registry.tools.get(name)
        if not isinstance(ref, VersionRef) or not tool or tool.binding.internal:
            return ToolResult("denied", error="unavailable")
        try:
            digest = fingerprint(req)
            tool.validate_input(req["args"])
        except (ValueError, TypeError):
            return ToolResult("denied", error="invalid")
        with connect(org) as ledger:
            prior = ledger.db.execute(
                "SELECT digest,outcome FROM managed_requests WHERE request=? AND session=?",
                (request, client.session),
            ).fetchone()
            if prior:
                if prior[1] == "unknown":
                    return ToolResult("unknown", error="unresolved")
                return ToolResult("duplicate" if prior[0] == digest else "denied", error=prior[1])
            job = ledger._job(client.job)
            jobs = JobManager(ledger)
            n = job["current_attempt"]
            step = jobs.attempt(client.job, n)
            source = ledger.db.execute(
                """SELECT t.job,s.agent,s.project,s.external_id,r.deployment,r.revision,r.generation
                FROM sessions s JOIN acp_runs r ON s.id=r.session JOIN acp_turns t ON t.session=s.id
                WHERE s.id=? AND s.closed_at IS NULL AND r.stop_reason IS NULL""",
                (client.session,),
            ).fetchone()
            if (
                not source
                or tuple(source)
                != (
                    client.job,
                    target.agent,
                    job["project"],
                    client.external_id,
                    target.name,
                    target.summary()["revision"],
                    DeploymentManager(ledger).current(target),
                )
                or not client.external_id
                or request != step["request_id"]
                or step["agent"] != target.agent
                or step["state"] != "running"
                or step["stop_requested"]
                or deadline <= datetime.now(UTC)
            ):
                return ToolResult("denied", error="stale")
            gate(ledger)
            jobs._live(job)
            jobs.versions.check(client.job, n)
            if client.route:
                client.route.verify(ledger, client.route_role, target)
            ctx = ExecutionContext(
                organization_id=org.name,
                config_version=self.registry.version,
                project_id=job["project"],
                request_id=request,
                job_id=client.job,
                attempt_id=n,
                root_job_id=job["root"],
                parent_job_id=job["parent"],
                session_id=client.session,
                executor_id=target.agent,
                requester_id=target.agent,
                role_id=client.route_role,
                deployment_ref=VersionRef("deployment", target.name, source["revision"]),
                task_refs=(client.route.task,) if client.route else (),
                target_refs=(ref,),
                version_refs=tuple(
                    VersionRef(**v) for v in jobs.versions.get_snapshot(client.job, n)["refs"]
                ),
                deadline=deadline,
                call_path=(name,),
            )
            if (self.policy is not None or hasattr(client, "shown")) and getattr(
                client, "shown", {}
            ).get((name, req["target"])) != ref:
                return ToolResult("denied", error="unavailable")
            if name == "meeting" and getattr(client, "meeting_stages", {}).get(
                req["target"]
            ) != req["args"].get("stage"):
                return ToolResult("denied", error="stale")
            if not self.permitted(ctx, name, ref):
                return ToolResult("denied", error="unavailable")
            ledger.db.execute(
                "INSERT INTO managed_requests VALUES(?,?,?,?,?,?,?,?)",
                (request, client.job, n, client.session, name, digest, "unknown", now()),
            )
        result = await self.executor.invoke(
            self.registry, ctx, req["args"], org=org, token="acp:" + request
        )
        with connect(org) as ledger:
            ledger.db.execute(
                "UPDATE managed_requests SET outcome=? WHERE request=?", (result.status, request)
            )
        return result
