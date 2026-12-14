"""Explicit, one-turn management requests from approved ACP deployments."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from .execution import ExecutionContext, VersionRef
from .intake import gate
from .jobs import JobManager
from .ledger import connect, now
from .planning import fingerprint
from .runtime import DeploymentManager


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

    def prompt(self, deployment, request, task):
        if deployment not in self.grants:
            raise ValueError("管理要求に未対応の配置です。")
        choices = {op: sorted(targets) for op, targets in self.grants[deployment].items()}
        example = {
            "agokit_request": {
                "request_id": request,
                "operation": "<操作>",
                "target": "<対象>",
                "args": {},
            }
        }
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
