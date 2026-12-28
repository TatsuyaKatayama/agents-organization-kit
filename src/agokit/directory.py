"""Role-scoped public contacts from the effective team and reporting graph."""

from .organization import read_markdown


def members(org, team):
    return {r: team.agent(org, r) for r in ("secretary", *team.members)}


def lookup(db, team, role, query="contacts", *, agents=None):
    org = db.org
    agents = agents or members(org, team)
    if role not in agents:
        raise ValueError("チームに含まれない役割です。")
    actor = agents[role]
    if query.startswith("member:"):
        member = query.partition(":")[2]
        agent = team.agent(org, member)
        header, _ = read_markdown(org.root / "agents" / (agent + ".md"))
        text = header.get("description")
        return {
            "role": member,
            "agent": agent,
            "responsibility": text[:240] if isinstance(text, str) else None,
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
