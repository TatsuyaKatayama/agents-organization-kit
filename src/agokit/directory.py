"""Role-scoped public contacts from the effective team and reporting graph."""

from .organization import read_markdown


def members(org, team):
    return {r: team.agent(org, r) for r in ("secretary", *team.members)}


def responsibility(org, agent):
    header, _ = read_markdown(org.root / "agents" / (agent + ".md"))
    text = header.get("description")
    return text[:240] if isinstance(text, str) else None


def participants(org, team, sender, recipient, operation, inputs):
    """Only public roles involved in this step. Routing is authorized separately."""
    roles = [sender]
    if operation == "review":
        roles.append(inputs.get("author"))
    elif operation in ("opinion", "proposal", "chair", "minutes", "meeting"):
        roles.extend(inputs.get(k) for k in ("organizer", "chair", "recorder", "decision_maker"))
        roles.extend(inputs.get("members", []))
    return {
        role: responsibility(org, team.agent(org, role))
        for role in dict.fromkeys(roles)
        if role != recipient and (role == "secretary" or role in team.members)
    }


def lookup(db, team, role, query="contacts", *, agents=None):
    org = db.org
    agents = agents or members(org, team)
    if role not in agents:
        raise ValueError("チームに含まれない役割です。")
    actor = agents[role]
    if query.startswith("member:"):
        member = query.partition(":")[2]
        agent = team.agent(org, member)
        return {
            "role": member,
            "agent": agent,
            "responsibility": responsibility(org, agent),
        }
    if query not in ("contacts", "supervisors", "reports", "consult", "delegate", "approver"):
        raise ValueError(
            "contacts / supervisors / reports / consult / delegate / approver / member:役割"
        )
    rows = set(
        map(
            tuple,
            db.db.execute(
                "SELECT agent,supervisor FROM reporting WHERE agent=? OR supervisor=?",
                (actor, actor),
            ),
        )
    )
    result = {
        "supervisors": [r for r, a in agents.items() if (actor, a) in rows],
        "reports": [r for r, a in agents.items() if (a, actor) in rows],
        "approver": team.approver,
    }
    for relation in ("consult", "delegate"):
        mapping = team.coordination.get(relation)
        result[relation] = mapping.get(role, []) if mapping is not None else None
    return result if query == "contacts" else {query: result[query]}
