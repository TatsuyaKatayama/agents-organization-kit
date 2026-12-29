"""Resolve public procedure requests from authenticated team roles only."""

import json
from datetime import UTC, datetime

from . import coordination
from .bridge import unique
from .library import field, members, require
from .organization import validate_id
from .run_store import digest, encode
from .service_queue import Queue
from .service_worker import alive, status
from .workflows import Team, config_version, project_team

PUBLIC = frozenset(
    [
        "approval",
        "acceptance",
        "consult",
        "meeting",
        "instruction",
        "report",
        "review",
        "quality",
        "budget",
        "funded",
        "retrospective",
        "improve",
        "external_job",
        "user_workflow",
    ]
)
ADMIN = frozenset(["machine", "deploy", "bootstrap", "prepare_monitor"])
CUSTOM = {
    "quality": {"create"},
    "retrospective": {"actuals", "draft"},
    "improve": {"actuals", "draft", "change", "measure"},
    "external_job": {"submit", "status", "stop"},
    "budget": {"forecast"},
    "funded": {"reserve", "usage", "settle"},
}


def category(name):
    if name == "review-organization":
        return "organization_review"
    if name in ADMIN:
        return "management"
    return "entry" if name in PUBLIC else "internal"


def team_for(db, team, project):
    return project_team(db, Team.load(db.org, team), project)


def identity(db, ctx, team):
    require(
        not ctx.delegation_refs
        and ctx.requester_id == ctx.executor_id
        and ctx.project_id
        and ctx.organization_id == db.org.name
        and ctx.config_version == db.org.root.name
        and ctx.deadline > datetime.now(UTC),
        "unauthorized",
    )
    require(not ctx.team_id or ctx.team_id == team.name, "unauthorized")
    if ctx.target_refs:
        require(
            len(ctx.target_refs) == 1
            and ctx.target_refs[0].kind == "team"
            and ctx.target_refs[0].object_id == team.name
            and ctx.target_refs[0].version == config_version(db.org, team),
            "unauthorized",
        )
    from .deployment import Deployment

    ref = ctx.deployment_ref
    require(
        ref and ref.kind == "deployment" and ref.object_id in team.members.values(), "unauthorized"
    )
    target = Deployment.load(db.org, ref.object_id)
    require(
        target.agent == ctx.executor_id and target.summary()["revision"] == ref.version,
        "unauthorized",
    )
    roles = [
        role
        for role, dep in team.members.items()
        if dep == ref.object_id and (not ctx.role_id or role == ctx.role_id)
    ]
    require(len(roles) == 1 and roles[0] in team.proposers, "unauthorized")
    return roles[0]


def policy(team, name, role):
    rule = team.requests.get(name, {})
    allowed = rule.get("proposers", [])
    require(
        name in PUBLIC and isinstance(allowed, list) and role in allowed and role in team.proposers,
        "unauthorized",
    )
    coordination.allow(team, "procedures", role, name)
    return rule


def resolve(org, team, name, role, inputs):
    from .service_runtime import CONTRACTS

    rule = policy(team, name, role)
    keys = set(CONTRACTS[name][0].split())
    if name in ("instruction", "meeting", "consult", "review"):
        keys.update(("inputs", "outputs", "resubmit"))
    if name == "meeting":
        keys.update(("recorder", "decision_maker", "materials"))
    if name == "funded":
        keys = (keys - {"work"}) | {"operation"}
    if name == "user_workflow":
        keys.discard("team")
    require(isinstance(inputs, dict) and set(inputs) <= keys, "unauthorized")
    d = {**rule.get("defaults", {}), **inputs}
    if name == "user_workflow":
        require(
            field(d, "name") in rule.get("workflows", []) and d["name"] != "service_bindings",
            "unauthorized",
        )
        d["team"] = team.name
    if name == "funded":
        work = rule.get("operations", {}).get(field(d, "operation"))
        require(work and work["name"] in PUBLIC - {"funded"}, "unconnected")
        d["work"] = {
            "name": work["name"],
            "version": "1",
            "inputs": resolve(org, team, work["name"], role, work["inputs"]),
        }
    if name == "retrospective":
        d["meeting"] = resolve(org, team, "meeting", role, d.get("meeting", {}))
    if name == "improve":
        d["retrospective"] = resolve(org, team, "retrospective", role, d.get("retrospective", {}))
    if name in ("approval", "acceptance", "improve"):
        d.setdefault("approver", team.approver)
    require(set(CONTRACTS[name][0].split()) <= d.keys(), "clarification_required")

    def agent(r):
        require(r in team.members, "unconnected")
        coordination.allow(team, "consult" if name == "consult" else "delegate", role, r)
        return team.agent(org, r)

    def decision(r):
        require(
            r == team.approver
            and team.coordination.get("decision", {}).get("rule", "single") == "single"
            and agent(r) != team.agent(org, role),
            "unauthorized",
        )

    if "approver" in d:
        decision(d["approver"])
    if name == "meeting":
        people = members(d, "members")
        roles = [field(d, k) for k in ("organizer", "chair", "recorder")]
        required = rule.get("approval_required", False)
        require(type(required) is bool, "invalid_approval_policy")
        if required or "decision_maker" in d:
            d.setdefault("decision_maker", team.approver)
            decision(d["decision_maker"])
            require(
                agent(d["decision_maker"]) not in {agent(r) for r in people + roles}, "unauthorized"
            )
        require(len({agent(r) for r in people}) == len(people), "unauthorized")
        ids = [agent(r) for r in people + roles]
        require(rule.get("allow_combined") is True or len(set(ids)) == len(ids), "unauthorized")
        d["combined"] = rule.get("allow_combined") is True
    if name in ("review", "quality"):
        roles = [d["author"], d["reviewer"]]
        if name == "quality":
            decision(d["inspector"])
            roles.append(d["inspector"])
        require(len({agent(r) for r in roles}) == len(roles), "unauthorized")
    for k in ("recipient", "role"):
        if k in d:
            agent(d[k])
    return d


def routes(name, data):
    """Allowed ACP recipients per operation, derived from validated inputs."""
    if name == "funded":
        work = data["work"]
        return routes(work["name"], work["inputs"])
    if name == "improve":
        return {**routes("retrospective", data["retrospective"]), "decision": [data["approver"]]}
    if name == "retrospective":
        return routes("meeting", data["meeting"])
    if name == "meeting":
        result = {
            "opinions": data["members"],
            "proposals": data["members"],
            "chair_decision": [data["chair"]],
            "minutes": [data["recorder"]],
            "select": [data["organizer"]],
        }
        if "decision_maker" in data:
            result["decision"] = [data["decision_maker"]]
        return result
    keys = {
        "consult": {"consult": "role"},
        "instruction": {"issue": "recipient"},
        "report": {"report": "recipient"},
        "review": {"review": "reviewer"},
        "quality": {"review": "reviewer", "decision": "inspector"},
        "approval": {"decision": "approver"},
        "acceptance": {"decision": "approver"},
    }
    return {op: [data[k]] for op, k in keys.get(name, {}).items()}


def submit(db, ctx, document):
    raw = json.loads(document, object_pairs_hook=unique)
    require(
        isinstance(raw, dict) and set(raw) == {"id", "team", "procedure", "inputs"}, "unauthorized"
    )
    name = validate_id(raw["procedure"])
    team = team_for(db, validate_id(raw["team"]), ctx.project_id)
    role = identity(db, ctx, team)
    data = resolve(db.org, team, name, role, raw["inputs"])
    key = "req:" + digest([db.org.name, ctx.project_id, ctx.executor_id, validate_id(raw["id"])])
    from .deployment import Deployment

    allowed = routes(name, data)
    targets = {
        r: Deployment.load(db.org, team.members[r]).summary()["revision"]
        for r in sorted({r for group in allowed.values() for r in group})
    }
    subject = {
        "routes": allowed,
        "targets": targets,
        "actor": ctx.executor_id,
        "deployment": ctx.deployment_ref.version,
        "role": role,
        "requester": ctx.requester_id,
        "team": team.name,
        "parent": ctx.job_id,
        "attempt": ctx.attempt_id,
        "delegation": list(ctx.delegation_refs),
        "config": config_version(db.org, team),
        "input": digest(raw),
    }
    q = Queue(db)
    gen = q.ops.require_open()
    require(alive(db.org) and status(q.db, gen)["state"] == "ready", "unconnected")
    old = lookup(db, key)
    if old:
        require(
            all(old[k] == subject[k] for k in subject if k not in ("parent", "attempt")),
            "依頼IDの競合",
        )
    else:
        spec = {
            "schema": 1,
            "id": raw["id"],
            "project": ctx.project_id,
            "procedure": "standard/" + name,
            "initiator": subject["role"],
            "inputs": data,
            "team": team.name,
        }
        q.enqueue(spec, internal=key)
        db.db.execute("INSERT INTO procedure_subjects VALUES(?,?)", (key, encode(subject)))
    return {"id": key, "state": q.get(key)["state"]}


def lookup(db, key):
    row = db.db.execute("SELECT body FROM procedure_subjects WHERE run=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def verify(db, row, subject):
    team = team_for(db, subject["team"], row["project"])
    require(not subject["delegation"] and subject["actor"] == subject["requester"], "revoked")
    spec = json.loads(row["request"])
    require(
        subject.get("routes") == routes(spec["procedure"].split("/")[1], spec["inputs"]), "revoked"
    )
    role = subject["role"]
    require(
        config_version(db.org, team) == subject["config"]
        and team.agent(db.org, role) == subject["actor"],
        "revoked",
    )
    policy(team, json.loads(row["request"])["procedure"].split("/")[1], role)
    from .deployment import Deployment
    from .runtime import DeploymentManager

    target = Deployment.load(db.org, team.members[role])
    require(target.summary()["revision"] == subject["deployment"], "revoked")
    DeploymentManager(db).current(target)
    for name, revision in subject["targets"].items():
        recipient = Deployment.load(db.org, team.members[name])
        require(recipient.summary()["revision"] == revision, "revoked")
        DeploymentManager(db).current(recipient)
    if subject["parent"]:
        parent = db._job(subject["parent"])
        require(
            parent["project"] == row["project"]
            and parent["current_attempt"] == subject["attempt"]
            and parent["state"] not in ("failed", "cancelled", "unknown"),
            "revoked",
        )
    return team


def result(db, ctx, key):
    q = Queue(db)
    row = q.get(key)
    subject = lookup(db, key)
    require(
        subject and subject["actor"] == ctx.executor_id and row["project"] == ctx.project_id,
        "unauthorized",
    )
    require(identity(db, ctx, verify(db, row, subject)) == subject["role"], "unauthorized")
    return q.show(key)


def procedure_bridge(org, project, team_name, deployment, role=None):
    """Grant only the authenticated team's two public procedure tools."""
    from .bridge import RequestBridge
    from .execution import Access, ToolExecutor, VersionRef
    from .ledger import read_only
    from .service_cli import service_tools

    require(org.home, "管理構成を適用してください")
    with read_only(org) as db:
        team = team_for(db, team_name, project)
    slots = [r for r, d in team.members.items() if d == deployment and (role is None or r == role)]
    require(len(slots) == 1 and slots[0] in team.proposers, "unauthorized")
    actor = team.agent(org, slots[0])
    ref = VersionRef("team", team.name, config_version(org, team))
    names = ("request_procedure", "request_result")
    grants = {deployment: {n: {team.name: ref} for n in names}}

    def allowed(ctx, op):
        return (
            ctx.project_id == project
            and ctx.executor_id == actor
            and ctx.target_refs == (ref,)
            and op in (*names, *("service." + n for n in names))
        )

    tools = service_tools(org, org.root.name, lambda ctx, op, scope: allowed(ctx, op))
    return RequestBridge(
        tools,
        ToolExecutor(lambda ctx, op: Access.ALLOW if allowed(ctx, op) else Access.DENY),
        grants,
    )
