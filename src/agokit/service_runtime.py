"""Resolve only configured workflows, standard definitions and ACP deployments."""

import hashlib
import json
import runpy
import time

from . import coordination, dispatch
from .compiler import release
from .deployment import Deployment
from .execution import OnHold
from .ledger import read_only
from .library import WorkflowLibrary, dependencies, field, library_version, overrides, require
from .monitor import file_operation
from .operations import OperationService
from .organization_review import review_organization
from .run_store import digest, encode
from .scheduler import instant
from .workflows import Team, project_team, run_workflow

# Inputs and external operations (child requirements are resolved independently).
CONTRACTS = {
    "sequence": ("steps", ""),
    "distribute": ("assignments", ""),
    "approval": ("target sha256 approver", "decision"),
    "acceptance": ("target sha256 approver", "decision"),
    "handoff": ("target sha256 approver stage recipient", "decision instructions deliver"),
    "consult": ("role question", "consult"),
    "meeting": ("members chair organizer topic", "opinion proposal chair minutes"),
    "instruction": ("recipient instruction", "issue report_status"),
    "report": ("recipient instruction result", "report"),
    "review": ("author reviewer conditions artifact", "review"),
    "quality": ("task author reviewer inspector conditions", "create review decision"),
    "wait": ("job", "status"),
    "recover": ("request task", "lookup"),
    "budget": ("needs", "forecast"),
    "adjustment": ("request approver", "decision"),
    "funded": ("needs work", "reserve usage settle"),
    "machine": ("plan machine agents", "diagnose base connect definitions common individual test"),
    "deploy": ("plan machines", "diagnose base connect definitions common individual test apply"),
    "bootstrap": ("plan", "bootstrap"),
    "retrospective": ("period meeting", "actuals opinion proposal chair minutes draft"),
    "change": ("proposal approver", "decision change"),
    "improve": (
        "retrospective approver",
        "actuals opinion proposal chair minutes draft decision change measure",
    ),
    "external_job": ("job task", "submit status"),
    "prepare_monitor": (
        "tool role requirements",
        "inspect_monitor build_monitor test_monitor register_monitor",
    ),
    "user_workflow": ("name team task", "workflow"),
    "review-organization": (
        "design secretary reviewer designer expected_version expected_sha256",
        "",
    ),
}


def inventory(org, name=None):
    from .procedures import CUSTOM, category

    rows = []
    sources = overrides(org)
    for key, (inputs, ops) in CONTRACTS.items():
        rows.append(
            {
                "procedure": "standard/" + key,
                "source": "user" if key in sources else "builtin",
                "version": "1",
                "category": category(key),
                "request_bindings": sorted(CUSTOM.get(key, ())),
                "request_inputs": {
                    "meeting": "topic organizer chair members recorder [decision_maker] [materials]",
                    "funded": "needs operation",
                    "user_workflow": "name task",
                }.get(key, inputs).split()
                if category(key) == "entry"
                else [],
                "inputs": inputs.split(),
                "operations": ops.split(),
                "requires_binding": sorted(set(ops.split()) - {"workflow", "consult", "status"}),
                "monitor_required": "status" in ops.split(),
                "permission": "local manager + operation policy",
            }
        )
    for path in sorted((org.root / "workflows").glob("*.py")):
        if path.stem != "service_bindings" and not path.stem.startswith("_"):
            rows.append(
                {
                    "procedure": "workflow/" + path.stem,
                    "version": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "inputs": ["team", "task"],
                    "permission": "team proposer",
                }
            )
    with read_only(org) as db:
        if db.db.execute("SELECT 1 FROM sqlite_master WHERE name='workflow_releases'").fetchone():
            for r in db.db.execute("SELECT DISTINCT name FROM workflow_releases WHERE active=1"):
                item = release(db, r[0])
                rows.append(
                    {
                        "procedure": "workflow/" + r[0],
                        "version": item["version"],
                        "inputs": ["team", "task"],
                        "permission": "team proposer",
                    }
                )
    return {"items": [r for r in rows if not name or name == r["procedure"]]}


def context_policy(ctx):
    def check(actor, op, data):
        ctx._current()
        if actor == ctx.execution.executor_id:
            return op in (
                "run",
                "consult",
                "history",
                "status",
                "issue",
                "review",
                "opinion",
                "proposal",
                "chair",
                "minutes",
            )
        return actor in ctx.team.members and op in ("report", "review", "chair")

    return check


def pinned(db, spec):
    from .dependencies import build
    from .library import VERSION

    versions = {"library": library_version(overrides(db.org)), "config": db.org.root.name}
    kind, name = spec["procedure"].split("/")
    data = spec["inputs"]
    project = spec["project"]
    if kind == "workflow":
        team = project_team(db, Team.load(db.org, data["team"]), project)
        versions["graph"] = build(db, db.org, name, team, project).records
    elif kind == "agent":
        versions["agent"] = Deployment.load(db.org, name, resolve=False).summary()["revision"]
    elif name != "review-organization":
        dependencies(name, spec["inputs"], spec.get("version", VERSION))
        versions["graph"] = build(
            db,
            db.org,
            name,
            project=project,
            role=spec.get("initiator", "secretary"),
            standard=data,
        ).records
    return encode(versions)


def verify_pin(db, row, spec):
    actual = pinned(db, spec)
    if actual != row["pin"]:
        before = json.loads(row["pin"]) if row["pin"].startswith("{") else {}
        previous = before.get("graph", {})
        current = json.loads(actual).get("graph", {})
        changed = next(
            (k for k in previous if k.startswith("path:") and previous[k] != current.get(k)),
            spec["procedure"],
        )
        raise OnHold(
            f"手順版の変更 {changed} 期待版 {digest(row['pin'])[:12]} 現行版 {digest(actual)[:12]} 再受付が必要です"
        )


def guard(org, row, spec):
    with read_only(org) as db:
        OperationService(db).require_open(row["generation"])
        verify_pin(db, row, spec)
    if "deadline" in spec and not row["cancel"]:
        require(instant(spec["deadline"]) > time.time(), "期限切れ")


async def execute(org, row):
    from . import continuity
    from .ledger import connect

    spec = json.loads(row["request"])
    guard(org, row, spec)
    if spec["procedure"].startswith("agent/"):
        return await _execute(org, row, spec)
    scope = "service:" + row["id"]
    with connect(org) as db:
        continuity.prepare(
            db,
            row["project"],
            scope,
            spec.get("inherit"),
            spec.get("sources"),
            schedule=dict(row).get("schedule"),
        )
    with continuity.activate(scope):
        result = await _execute(org, row, spec)
    with read_only(org) as db:
        sessions = continuity.latest(db, row["project"], scope)
    if sessions:
        result = {**result, "sessions": sessions}
    return result


async def _execute(org, row, spec):
    project = row["project"]
    key = row["id"]
    kind, name = spec["procedure"].split("/")
    data = spec["inputs"]
    directory = org.base / ".agokit" / "service-library" / project
    if row["cancel"] and (kind != "standard" or name == "review-organization"):
        raise OnHold("委託先の停止を確認してください")
    options = {}
    path = org.root / "workflows" / "service_bindings.py"
    if path.is_file():
        options = runpy.run_path(str(path))["bindings"](org, project)
    from .procedures import lookup, verify

    with read_only(org) as db:
        subject = lookup(db, key)
        if key.startswith("req:"):
            require(subject, "revoked")
        group = verify(db, row, subject) if subject else None
    actor_id = subject["actor"] if subject else org.secretary
    initiator = subject["role"] if subject else "secretary"
    policy = options.get("authorize")

    def authorize(actor, op, scope):
        guard(org, row, spec)
        if subject:
            with read_only(org) as db:
                verify(db, row, subject)
            require(
                not policy or policy(actor, op, {**scope, "subject": subject}) is True, "revoked"
            )
            return True
        if policy:
            return policy(actor, op, scope) is True
        return actor == org.secretary and op in (
            "run",
            "history",
            "status",
            "cancel",
            "consult",
            "workflow",
            "agent",
            "organization_review",
            "workflow_status",
        )

    def workflow_args(d):
        args = {
            "team": field(d, "team"),
            "task": field(d, "task"),
            "_verify_pin": lambda db: verify_pin(db, row, spec),
        }
        if "event" in d:
            args["task"] = encode({"task": args["task"], "event": d["event"]})
        if "task_id" in d:
            args.update(
                task_id=d["task_id"],
                check=options.get("check"),
                artifacts=tuple(d.get("artifacts", ())),
            )
        if subject:
            args["role"] = initiator
            args.update(route_args(initiator))
        return args

    if kind == "workflow":
        if spec.get("sources"):
            with read_only(org) as db:
                team = project_team(db, Team.load(org, field(data, "team")), project)
            require(
                not (set(spec["sources"]) - set(team.members)), "継続先の役割がチームにありません"
            )
        require(authorize(org.secretary, "workflow", spec), "手順の権限不足")
        if row["resume"]:
            with read_only(org) as db:
                j = db._job(row["resume"])
                if j["state"] in ("completed", "failed", "cancelled"):
                    return {"state": j["state"], "job": j["id"]}
                require(j["state"] in ("suspended", "waiting"), "ジョブの判定待ち")
        return await run_workflow(
            org, name, project, **workflow_args(data), resume=row["resume"], _service_id=key
        )
    if kind == "agent":
        require(authorize(org.secretary, "agent", spec), "担当依頼の権限不足")
        if row["resume"]:
            with read_only(org) as db:
                j = db._job(row["resume"])
                require(j["state"] in ("completed", "failed", "cancelled"), "担当の受領待ち")
                return {"state": j["state"], "job": j["id"]}
        task = field(data, "task")
        if "event" in data:
            task = encode({"task": task, "event": data["event"]})
        from .dialogue import ask

        return await ask(
            org, name, project, task, run=key, command_id=digest(["service", project, key])
        )
    if name == "review-organization":
        require(authorize(org.secretary, "organization_review", spec), "審査権限不足")
        return await review_organization(
            org,
            project,
            digest(key),
            data["design"],
            data["secretary"],
            data["reviewer"],
            designer=data["designer"],
            expected_version=data["expected_version"],
            expected_sha256=data["expected_sha256"],
            previous=digest(data["previous"]) if data.get("previous") else None,
            diff=data.get("diff"),
            impact=data.get("impact"),
        )

    async def consult(params, opid):
        from .directory import participants

        group = Team.load(org, field(spec, "team"))
        with read_only(org) as db:
            group = project_team(db, group, project)
        role = field(params, "role")
        require(
            initiator in group.proposers and role in group.members, "相談先・起案権がありません"
        )
        coordination.allow(group, "consult", initiator, role)
        try:
            reply = await dispatch.ask(
                org,
                group.members[role],
                project,
                field(params, "question"),
                command_id=opid,
                route_role=role,
                contacts=participants(org, group, initiator, role, "consult", params),
            )
        except OnHold:
            raise
        except Exception as exc:
            raise RuntimeError("相談の送信を照合してください") from exc
        return {k: reply[k] for k in ("job", "response", "state", "session") if k in reply}

    async def workflow(params, opid):
        try:
            return await run_workflow(org, params["name"], project, **workflow_args(params))
        except OnHold:
            raise
        except Exception as exc:
            raise RuntimeError("子手順を照合してください") from exc

    async def workflow_status(params, opid):
        with read_only(org) as db:
            j = db._job(params["job"])
            return {"job": j["id"], "state": j["state"]}

    operations = {"consult": consult, "workflow": workflow, "workflow_status": workflow_status}
    if "monitor" in spec:
        with read_only(org) as db:
            count = db.db.execute(
                "SELECT count(*) FROM service_events WHERE run=? AND kind='waiting'", (key,)
            ).fetchone()[0]
        operations["status"] = file_operation(org, project, spec["monitor"], count)
    if policy:
        operations.update(options.get("operations", {}))
    if subject:
        from .procedure_operations import build

        operations, route_args = build(
            org, project, group, subject, name, data, options, authorize, workflow, workflow_status
        )
    lib = WorkflowLibrary(
        directory,
        org=org,
        journal=(org, project),
        actor=actor_id,
        authorize=authorize,
        operations=operations,
    )
    if row["cancel"]:
        if name in ("wait", "external_job") and "stop" not in operations:
            raise OnHold("停止先未登録。外部処理を確認してください")
        result = await lib.cancel(key)
        if result["state"] == "cancel_requested":
            return {**result, "state": "waiting", "due": time.time() + 10}
        return result
    return await lib.run(key, name, data, version=spec.get("version", "1"))
