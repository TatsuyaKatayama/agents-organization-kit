"""Meeting rounds and separate formal decisions at workflow boundaries."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from . import checkpoints as cp
from .decisions import ApprovalManager, ApprovalTarget
from .history import VersionManager
from .ledger import connect
from .workflows import Team, config_version, project_team


def digest(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def require(test):
    if not test:
        raise ValueError("対象・担当・段階・提出条件を確認してください")


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def consensus(members, proposals, quorum):
    require(1 <= quorum <= len(members) == len(set(members)) and set(members) == set(proposals))
    require(all(nonempty(v) for v in proposals.values()))
    values = set(proposals.values())
    return values.pop() if len(values) == 1 else None


def validate_policy(step, roles, steps=None):
    p = step["policy"]
    require(type(p["seconds"]) is int and 0 < p["seconds"] <= 31536000)
    options = set(step.get("choices", step.get("options")))
    if step["kind"] == "approval":
        require(set(p) == {"seconds", "owner_reserved"} and type(p["owner_reserved"]) is bool)
        require(options == {"approved", "rejected", "returned", "expired"})
        return
    require(
        step["kind"] == "meeting"
        and set(p) - ({"recorder", "decision_maker"} if step.get("gate_version") == 2 else set())
        == {
            "seconds",
            "members",
            "chair",
            "initiator",
            "topic",
            "materials",
            "quorum",
            "mode",
            "routes",
            "approval_required",
            "allow_combined",
        }
    )
    members = p["members"]
    require(isinstance(members, list) and type(p["quorum"]) is int)
    require(1 <= p["quorum"] <= len(members) == len(set(members)))
    require({*members, p["chair"], p["initiator"], step["role"]} <= roles)
    require(
        nonempty(p["topic"])
        and isinstance(p["materials"], list)
        and all(map(nonempty, p["materials"]))
    )
    require(
        p["mode"] in ("chair", "consensus")
        and type(p["approval_required"]) is bool
        and type(p["allow_combined"]) is bool
    )
    routes = p["routes"]
    require(
        set(routes) == {"concluded", "failed", "expired"}
        and all(isinstance(v, list) and v for v in routes.values())
    )
    require(set().union(*routes.values()) == options)
    if steps is not None and p["approval_required"]:
        for target in step["choices"].values():
            require(steps.get(target, {}).get("kind") == "approval")


def assignments(org, team, step):
    validate_policy(step, {*team.members, "secretary"})
    p = step["policy"]
    if step["kind"] == "approval":
        require(
            step["role"] == team.approver
            and team.coordination.get("decision", {}).get("rule", "single") == "single"
        )
        roles = [team.approver]
    else:
        agents = [team.agent(org, k) for k in p["members"]]
        require(len(set(agents)) == len(agents))
        if step.get("gate_version") == 2:
            roles = [step["role"], p["chair"], p["recorder"], *p["members"]]
            require(p["quorum"] == len(agents) and p["mode"] == "chair")
            if p["approval_required"]:
                require(
                    p["decision_maker"] == team.approver
                    and team.agent(org, team.approver) not in {team.agent(org, k) for k in roles}
                )
                roles.append(team.approver)
        else:
            roles = [p["initiator"], step["role"], p["chair"], team.approver]
        require(p["allow_combined"] or len({team.agent(org, k) for k in roles}) == len(roles))
        roles += [*p["members"], p["initiator"]]
    from .workflows import _deployment

    return {k: repr(_deployment(org, team, k)) for k in roles}


def enter(ctx, key, contract, text):
    people = assignments(ctx.org, ctx._current(), contract)
    key = "gate:" + key + ":" + digest([contract, text])
    old = cp.recall(ctx, key)
    if old:
        return old["choice"], old["value"]
    kind = contract["kind"]
    end = datetime.now(UTC) + timedelta(seconds=contract["policy"]["seconds"])
    cp.park(
        ctx,
        {
            "key": key,
            "kind": kind,
            "contract": contract,
            "people": people,
            "text": text,
            "end": end.isoformat(),
            "phase": "open" if kind == "meeting" else "request",
            "opinions": {},
            "proposals": {},
            "selections": {},
        },
    )


async def standard_entry(ctx, task):
    payload = json.loads(task)
    contract = payload["contract"]
    require(contract.get("gate_version") == 2)
    enter(ctx, "standard", contract, payload["text"])
    with connect(ctx.org) as db:
        history = json.loads(cp.get(db, ctx.job)["history"])
    require(len(history) == 1)
    return json.dumps(next(iter(history.values()))["record"], ensure_ascii=False)


def expired(event):
    return datetime.now(UTC) >= datetime.fromisoformat(event["end"])


def target(db, job, e):
    identity = cp.get(db, job)["identity"]
    return ApprovalTarget(
        job,
        "route.approve",
        digest(
            [
                identity,
                job,
                1,
                e["id"],
                e["key"],
                e["text"],
                e["contract"],
                cp.get(db, job)["history"],
            ]
        ),
        1,
    )


def current(db, job):
    row = cp.get(db, job)
    require(row["pending"] and db._job(job)["state"] in ("waiting", "approval"))
    e = json.loads(row["pending"])
    require(e["kind"] in ("meeting", "approval"))
    VersionManager(db).check(job, db._job(job)["current_attempt"])
    info = json.loads(row["identity"])
    org = db.org
    group = project_team(db, Team.load(org, info["team"]), info["project"])
    require(
        config_version(org, group) == info["config"]
        and assignments(org, group, e["contract"]) == e["people"]
    )
    if info.get("builtin"):
        from pathlib import Path

        require(sha256(Path(__file__).read_bytes()).hexdigest() == info["version"])
    elif info["candidate"]:
        from .compiler import release, verified

        manifest = release(db, info["name"])
        require(manifest and manifest["candidate"] == info["candidate"])
        verified(org, manifest)
    else:
        from .workflows import workflow_path

        require(
            sha256(workflow_path(org, info["name"]).read_bytes()).hexdigest() == info["version"]
        )
    return e, info, group


def active_actions(db, job, role, event, agent, project):
    from .compiler import release, verified

    info = json.loads(cp.get(db, job)["identity"])
    require(info["candidate"])
    VersionManager(db).check(job, db._job(job)["current_attempt"])
    group = project_team(db, Team.load(db.org, info["team"]), info["project"])
    require(config_version(db.org, group) == info["config"])
    manifest = release(db, info["name"])
    require(manifest and manifest["candidate"] == info["candidate"])
    verified(db.org, manifest)
    from .generated import SCHEMA

    db.db.execute(SCHEMA)
    row = db.db.execute(
        "SELECT * FROM generated_steps WHERE job=? AND attempt=1 AND response IS NULL AND candidate=?",
        (job, info["candidate"]),
    ).fetchone()
    require(row and row["role"] == role)
    key = digest([job, 1, row["sequence"], row["input"]])
    require(
        agent is None
        or (agent == group.agent(db.org, role) and project == info["project"] and event == key)
    )
    contract = manifest["contracts"][row["step"]]
    allowed = group.coordination.get("consult")
    contacts = [
        r for r in contract.get("contacts", []) if allowed is None or r in allowed.get(role, [])
    ]
    return {
        "event": key,
        "step": row["step"],
        "phase": "response",
        "actions": contract["options"],
        "contacts": contacts,
        "required": contract.get("inputs", []),
        "handoff": contract.get("handoff", []),
        "resume": "validated response",
    }


def interact(
    org, job, role, operation="actions", event="", body="", choice="", *, agent=None, project=None
):
    from .ledger import read_only

    with read_only(org) if operation == "actions" else connect(org) as db:
        if operation == "actions" and db._job(job)["state"] == "running":
            return active_actions(db, job, role, event, agent, project)
        e, info, group = current(db, job)
        require(agent is None or (group.agent(org, role) == agent and info["project"] == project))
        if agent is not None:
            require(event == e["id"])
        c = e["contract"]
        p = c["policy"]
        phase = e["phase"]
        view = {"event": e["id"], "phase": phase, "expires": e["end"], "actions": []}
        if operation != "actions":
            require(event == e["id"] and nonempty(body))
        if e["kind"] == "approval":
            manager = ApprovalManager(db)
            requester = info["role"]
            voter = False
            if (role != requester or phase == "judge") and (
                not p["owner_reserved"] or role == c["role"]
            ):
                try:
                    manager.permissions.require(job, role)
                    voter = True
                except ValueError:
                    pass
            require(role == requester or voter)
            view["subject"] = e["text"]
            if role == requester:
                view["approver"] = c["role"]
            if expired(e):
                require(operation == "actions")
                return dict(view, phase="expired")
            if role == requester and phase == "request":
                view["actions"].append("request")
            if voter and phase == "judge":
                view["actions"] += ["approved", "rejected", "returned"]
            if operation == "actions":
                return view
            require(operation in view["actions"])
            t = target(db, job, e)
            if operation == "request":
                e["approval"] = manager.request_approval(
                    t, expires_at=datetime.fromisoformat(e["end"])
                )
                e["phase"] = "judge"
            else:
                require(manager._request(e["approval"])["target"] == t.digest)
                manager.resolve_approval(e["approval"], role, operation == "approved", body)
                e.update(phase="done", choice=operation, voter=role)
        else:
            member = role in p["members"]
            chair = role == p["chair"]
            host = role == c["role"]
            strict = c.get("gate_version") == 2
            recorder = strict and role == p["recorder"]
            require(host or member or chair or recorder or role == p["initiator"])
            view.update(
                topic=p["topic"],
                materials=p["materials"],
                required=c.get("inputs", []),
                handoff=c.get("handoff", []),
            )
            if host:
                view.update(chair=p["chair"], quorum=p["quorum"], mode=p["mode"])
            if phase == "done":
                view.update(minutes=e.get("minutes", ""), outcome=e["outcome"])
            if expired(e) and phase != "done":
                phase = "expired"
            if phase == "open" and host:
                view["actions"] = ["open"]
                view["members"] = p["members"]
            if member and phase == "opinions" and role not in e["opinions"]:
                view["actions"] = ["opinions"]
            if member and phase == "proposals" and role not in e["proposals"]:
                view.update(
                    actions=["proposals"], opinions=e["opinions"], options=p["routes"]["concluded"]
                )
            if strict and phase == "expired":
                require(operation == "actions")
                return dict(view, phase="attendance_pending")
            if strict and phase == "chair_decision" and chair:
                view.update(
                    actions=["chair_decision"], opinions=e["opinions"], proposals=e["proposals"]
                )
            if strict and phase == "minutes" and recorder:
                view.update(
                    actions=["minutes"],
                    opinions=e["opinions"],
                    proposals=e["proposals"],
                    judgment=e["judgment"],
                )
            if phase == "minutes" and chair and not strict:
                view.update(
                    actions=["minutes"],
                    opinions=e["opinions"],
                    proposals=e["proposals"],
                    options=p["routes"]["concluded"],
                )
            if phase in ("select", "expired") and host:
                outcome = "expired" if phase == "expired" else e["outcome"]
                view.update(
                    actions=["select"], options=p["routes"][outcome], minutes=e.get("minutes", "")
                )
            if operation == "actions":
                return dict(view, phase=phase)
            require(operation in view["actions"])
            if operation == "open":
                e["phase"] = "opinions"
            elif operation in ("opinions", "proposals"):
                if operation == "proposals":
                    require(
                        (choice in view["options"] if not strict else not choice)
                        and body.strip().lower()
                        not in {choice.lower(), "yes", "no", "賛成", "反対", "同意"}
                    )
                    if not strict:
                        e["selections"][role] = choice
                e[operation][role] = body
                if set(e[operation]) == set(p["members"]):
                    e["phase"] = (
                        "proposals"
                        if operation == "opinions"
                        else ("chair_decision" if strict else "minutes")
                    )
            elif operation == "chair_decision":
                judgment = json.loads(body)
                require(nonempty(judgment["conclusion"]) and nonempty(judgment["reason"]))
                e.update(phase="minutes", judgment=judgment)
            elif operation == "minutes" and strict:
                e.update(
                    phase="select",
                    minutes=body,
                    conclusion=e["judgment"]["conclusion"],
                    outcome="concluded",
                )
            elif operation == "minutes":
                agreed = consensus(p["members"], e["selections"], p["quorum"])
                if p["mode"] == "consensus":
                    require(choice == (agreed or ""))
                else:
                    require(choice in view["options"])
                e.update(
                    phase="select",
                    minutes=body,
                    conclusion=choice,
                    outcome="concluded" if choice else "failed",
                )
            else:
                require(choice in view["options"])
                if phase == "expired":
                    e["outcome"] = "expired"
                if e["outcome"] == "concluded" and not strict:
                    require(choice == e["conclusion"])
                e.update(phase="done", choice=choice)
        e.setdefault("events", []).append(
            [role, operation, body, choice, datetime.now(UTC).isoformat()]
        )
        cp.save(db, job, e)
        return {"event": e["id"], "phase": e["phase"]}


def finish(db, job, event):
    e, _, group = current(db, job)
    require(e == event)
    if e["kind"] == "approval":
        if expired(e):
            e["choice"] = "expired"
        else:
            require(e["phase"] == "done")
            manager = ApprovalManager(db)
            t = target(db, job, e)
            row = manager._request(e["approval"])
            require(row["target"] == t.digest)
            votes = manager._votes(e["approval"])
            require(len(votes) == 1 and votes[0]["role"] == e["voter"])
            if e["contract"]["policy"]["owner_reserved"]:
                require(e["voter"] == group.approver)
            if e["choice"] == "approved":
                require(manager.consume(e["approval"], t, e["id"], local=True))
                from .publication import commit_publication

                commit_publication(db, job, e, t)
            else:
                require(row["state"] == "rejected")
        value = e["text"] if e["choice"] == "approved" else e["choice"]
    else:
        require(e["phase"] == "done")
        value = json.dumps(
            {k: e.get(k) for k in ("id", "outcome", "minutes", "conclusion", "choice")},
            ensure_ascii=False,
        )
    return {"choice": e["choice"], "value": value, "record": e}
