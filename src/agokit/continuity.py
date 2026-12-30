"""Durable ACP cursors for one workflow tree. Only IDs, never prompt bodies."""

import json
from contextlib import contextmanager
from contextvars import ContextVar

from .execution import OnHold

_scope = ContextVar("workflow_conversation", default=None)
_selection = ContextVar("workflow_selection", default=(None, None))


class ContinuationError(OnHold):
    def __init__(self, code, reason):
        self.code = code
        super().__init__(f"{code}: {reason}")


def validate(value):
    if value != "new" and (type(value) is not int or value <= 0):
        raise ValueError("source は正のセッションIDまたは new です")
    return value


def mapping(values):
    if values is None:
        return {}
    if not isinstance(values, dict) or not all(isinstance(k, str) and k for k in values):
        raise ValueError("sources は役割ごとのセッション指定です")
    return {k: validate(v) for k, v in values.items()}


def cli_sources(pairs):
    result = {}
    for pair in pairs or ():
        role, _, value = pair.partition("=")
        if role in result or not role or not value:
            raise ValueError("--source は 役割=ID または 役割=new です")
        result[role] = validate(int(value) if value.isdecimal() else value)
    return result


def _read(db, scope, project):
    row = db.db.execute(
        "SELECT cursors FROM workflow_sessions WHERE scope=? AND project=?", (scope, project)
    ).fetchone()
    if not row:
        raise ContinuationError("invalid_run", "同じ案件の継続元WFを確認してください")
    return json.loads(row[0])


def prepare(db, project, scope, inherit=None, sources=None, *, schedule=None):
    db.db.execute("""CREATE TABLE IF NOT EXISTS workflow_sessions(
        scope TEXT PRIMARY KEY, project TEXT NOT NULL, cursors TEXT NOT NULL, job INTEGER UNIQUE)""")
    if db.db.execute("SELECT 1 FROM workflow_sessions WHERE scope=?", (scope,)).fetchone():
        _read(db, scope, project)
        return
    if inherit == "previous":
        if not schedule:
            raise ContinuationError("invalid_run", "previous は定期実行専用です")
        previous = db.db.execute(
            """SELECT id,state FROM service_runs WHERE schedule=? AND project=?
            AND rowid < (SELECT rowid FROM service_runs WHERE id=?) ORDER BY rowid DESC LIMIT 1""",
            (schedule, project, scope.removeprefix("service:")),
        ).fetchone()
        if previous and previous["state"] != "completed":
            raise ContinuationError("unfinished_run", "前回の定期実行が完了していません")
        inherit = previous["id"] if previous else None
    cursors = {}
    if inherit is not None:
        if type(inherit) is int and inherit > 0:
            row = db.db.execute(
                "SELECT scope FROM workflow_sessions WHERE job=? AND project=?", (inherit, project)
            ).fetchone()
            prior = row[0] if row else "job:" + str(inherit)
        elif isinstance(inherit, str) and inherit:
            prior = "service:" + inherit
        else:
            raise ContinuationError("invalid_run", "継続元はWFジョブIDまたはサービス実行IDです")
        cursors = {
            role: {"session": item["session"]} for role, item in _read(db, prior, project).items()
        }
    for role, value in mapping(sources).items():
        cursors[role] = {"session": value}
    db.db.execute(
        "INSERT INTO workflow_sessions(scope,project,cursors) VALUES(?,?,?)",
        (scope, project, json.dumps(cursors)),
    )


def current():
    return _scope.get()


@contextmanager
def activate(scope):
    token = _scope.set(scope)
    try:
        yield
    finally:
        _scope.reset(token)


@contextmanager
def select(step, source):
    if isinstance(source, dict):
        source = mapping(source)
    elif source is not None:
        validate(source)
    token = _selection.set((step, source))
    try:
        yield
    finally:
        _selection.reset(token)


def selection_for(key):
    step, source = _selection.get()
    return source if key == step else None


def resolve(db, project, role, source):
    scope = current()
    if scope and role and source is None:
        last = _read(db, scope, project).get(role, {})
        step, choice = _selection.get()
        if isinstance(choice, dict):
            choice = choice.get(role)
        source = choice if choice is not None and step != last.get("step") else last.get("session")
    if source is None or validate(source) == "new":
        return None
    return source


def remember(db, project, role, session):
    scope = current()
    if scope and role:
        cursors = _read(db, scope, project)
        cursors[role] = {"session": session, "step": _selection.get()[0]}
        db.db.execute(
            "UPDATE workflow_sessions SET cursors=? WHERE scope=?", (json.dumps(cursors), scope)
        )


def latest(db, project, scope):
    return {
        k: v["session"]
        for k, v in _read(db, scope, project).items()
        if "step" in v and type(v["session"]) is int
    }
