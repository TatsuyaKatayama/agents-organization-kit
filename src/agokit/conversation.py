"""Local, project-scoped conversation journal. No transports or model calls."""

import json
from contextlib import contextmanager
from contextvars import ContextVar

from .ledger import connect, now, read_only

_context = ContextVar("conversation_context", default=None)


@contextmanager
def context(**fields):
    token = _context.set({**(_context.get() or {}), **fields})
    try:
        yield
    finally:
        _context.reset(token)


def record(ledger, project, kind, *, session=None, body=None, **fields):
    db = ledger.db
    db.execute("""CREATE TABLE IF NOT EXISTS conversation_events(
        id INTEGER PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
        at TEXT NOT NULL, kind TEXT NOT NULL, session INTEGER REFERENCES sessions(id),
        detail TEXT NOT NULL, body TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS conversation_project ON conversation_events(project,id)")
    db.execute(
        "INSERT INTO conversation_events(project,at,kind,session,detail,body) VALUES(?,?,?,?,?,?)",
        (
            project,
            now(),
            kind,
            session,
            json.dumps({**(_context.get() or {}), **fields}, ensure_ascii=False),
            body,
        ),
    )


def turn(ledger, project, session, kind, body, *, restricted=False, **fields):
    protected = (
        restricted
        or ledger.db.execute(
            """SELECT 1 FROM acp_turns t JOIN session_sources s ON s.root=t.root
           WHERE t.session=? LIMIT 1""",
            (session,),
        ).fetchone()
        is not None
    )
    record(
        ledger,
        project,
        kind,
        session=session,
        body=None if protected else body,
        content="protected" if protected else "missing" if body is None else "available",
        **fields,
    )


def workflow(journal, kind, **fields):
    if journal:
        org, project = journal
        with connect(org) as ledger:
            record(ledger, project, kind, **fields)


def history(org, project, *, after=0, limit=50, body=False):
    """Management-side reader. Page by event id, never by turn start time."""
    if not 1 <= limit <= 200 or after < 0:
        raise ValueError("after は0以上、limit は1〜200を指定してください")
    with read_only(org) as ledger:
        db = ledger.db
        if not db.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone():
            raise ValueError("案件が存在しません")
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_events'"
        ).fetchone():
            return []
        rows = ledger.rows(
            """SELECT e.id,e.project,e.at,e.kind,e.session,e.detail,
                CASE WHEN ? THEN e.body END AS body,t.job,t.source,t.root,t.mode,
                CASE WHEN e.kind IN ('response','not_sent') THEN t.usage END AS usage,
                s.agent,a.deployment,j.parent AS parent_job,
                EXISTS(SELECT 1 FROM session_sources p WHERE p.root=t.root) AS protected
                FROM conversation_events e
                LEFT JOIN acp_turns t ON t.session=e.session
                LEFT JOIN sessions s ON s.id=e.session
                LEFT JOIN acp_runs a ON a.session=e.session
                LEFT JOIN jobs j ON j.id=t.job
                WHERE e.project=? AND e.id>? ORDER BY e.id LIMIT ?""",
            body,
            project,
            after,
            limit,
        )
    for row in rows:
        info = json.loads(row.pop("detail"))
        if row.pop("protected"):
            info["content"] = "protected"
            row["body"] = None
        if row["body"] is None:
            row.pop("body")
        if row["usage"]:
            row["usage"] = json.loads(row["usage"])
            row["work_result"] = row["usage"].pop("work_result", "unknown")
            row["usage"].pop("observed_tools", None)
            row["usage"].pop("tool_role", None)
        row.update(info)
    return rows
