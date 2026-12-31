"""Local fault records. Never serialize frame contents, exception arguments or source lines."""

import json
import re
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .ledger import now

_stage = ContextVar("diagnostic_stage", default=(None, None))
_target = ContextVar("diagnostic_target", default=(None, None))


@contextmanager
def target(*, job=None, service=None):
    token = _target.set((job, service))
    try:
        yield
    finally:
        _target.reset(token)


@contextmanager
def stage(name, *, job=None):
    if (
        not isinstance(name, str)
        or not name.strip()
        or len(name) > 80
        or (job is not None and (type(job) is not int or job < 1))
    ):
        raise ValueError("工程名または関連ジョブIDが不正です")
    token = _stage.set((name, job))
    try:
        yield
    except Exception as exc:
        vars(exc).setdefault("_agokit_stage", (name, job))
        raise
    finally:
        _stage.reset(token)


def _mask(text):
    text = re.sub(
        r"(?i)\b(?:bearer|basic)\s+\S+|(?:token|secret|password|passwd|api[_-]?key|authorization|認証情報|パスワード)\s*[:= ]+.*",
        "[redacted]",
        text,
    )
    return re.sub(r"https?://\S+|[a-zA-Z0-9_+/=-]{24,}", "[redacted]", text)[:100]


def protected_message(exc):
    # Free-form text may itself be a document. Retain only short diagnostic labels.
    if not exc.args or type(exc.args[0]) is not str:
        return None
    raw = exc.args[0]
    label = raw[:80].split(" ", 1)[0]
    if not re.fullmatch(
        r"[一-龥ぁ-んァ-ヶーa-zA-Z0-9_]+(?:エラー|不正|不足|不一致|違反|失敗|範囲外|未確認|未提出|未完了|不能|上限)",
        label,
    ):
        return "[redacted]"
    return _mask(label) + (" [redacted]" if raw != label else "")


def _trace(exc):
    frames = []
    tb = exc.__traceback__
    while tb:
        code = tb.tb_frame.f_code
        frames.append(
            {
                "file": _mask(Path(code.co_filename).name),
                "function": _mask(code.co_name),
                "line": tb.tb_lineno,
            }
        )
        tb = tb.tb_next
    if isinstance(exc, SyntaxError) and exc.filename:
        frames.append(
            {"file": _mask(Path(exc.filename).name), "function": "<module>", "line": exc.lineno}
        )
    return frames[-32:]


def _steps(db, job):
    # Reuse start/finish entries. An unfinished step is evidence, not a diagnosis.
    if (
        not job
        or not db.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_events'").fetchone()
    ):
        return {}
    rows = db.execute(
        """WITH RECURSIVE tree(id,current_attempt) AS (
            SELECT id,current_attempt FROM jobs WHERE id=?
            UNION ALL SELECT j.id,j.current_attempt FROM jobs j JOIN tree t
              ON j.parent=t.id AND j.parent_attempt=t.current_attempt
        ), steps AS (
            SELECT e.id, e.kind, json_extract(e.detail,'$.workflow') AS name,
                   json_extract(e.detail,'$.run') AS run,json_extract(e.detail,'$.state') AS state
            FROM conversation_events e
            WHERE e.project=(SELECT project FROM jobs WHERE id=?) AND e.kind IN ('start','finish')
              AND json_extract(e.detail,'$.workflow') IS NOT NULL
              AND json_extract(e.detail,'$.run') GLOB '[0-9]*:*'
              AND CAST(json_extract(e.detail,'$.run') AS INTEGER) IN (SELECT id FROM tree)
        )
        SELECT s.* FROM steps s JOIN (SELECT max(id) id FROM steps GROUP BY run) USING(id)
        ORDER BY id DESC""",
        (job, job),
    )
    last = rows.fetchone()
    if not last:
        return {}
    result = {
        "last_standard": {
            "workflow": _mask(last["name"]),
            "run": _mask(last["run"]),
            "event": last["kind"],
            "state": last["state"],
        }
    }
    pending = [_mask(r["run"]) for r in (last, *rows) if r["kind"] == "start"]
    if pending:
        result["unfinished_steps"] = pending[:16]
    return result


def record(ledger, exc, source, *, job=None, service=None, exit_code=None):
    """Link the same exception across wrappers. Diagnostic failure must not change execution."""
    if job is None and service is None:
        job, service = _target.get()
    if job is None and service is None:
        return
    db = ledger.db
    try:
        db.execute("""CREATE TABLE IF NOT EXISTS workflow_faults(
            id INTEGER PRIMARY KEY, at TEXT NOT NULL, detail TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS workflow_fault_links(
            fault INTEGER REFERENCES workflow_faults, job INTEGER, attempt INTEGER, service TEXT)""")
        chain = []
        while exc is not None and all(exc is not e for e in chain) and len(chain) < 16:
            chain.append(exc)
            exc = exc.__cause__
        fault = next((vars(e)["_agokit_fault"] for e in chain if "_agokit_fault" in vars(e)), None)
        if fault is None:
            cause = chain[-1]
            frames = _trace(cause)
            name, related = next(
                (e._agokit_stage for e in chain if hasattr(e, "_agokit_stage")), _stage.get()
            )
            owner = ledger.workflow_owner(job) if job else None
            data = {
                "job": job,
                "workflow": _mask(owner["workflow"]) if owner else None,
                "source": source,
                "exception": type(cause).__name__,
                "message": protected_message(cause),
                "location": frames[-1] if frames else None,
                "trace": frames,
                "stage": _mask(name) if name else None,
                "related_job": related,
                **_steps(db, owner["job"] if owner else job),
                "exit_code": exit_code,
            }
            fault = db.execute(
                "INSERT INTO workflow_faults(at,detail) VALUES(?,?)",
                (
                    now(),
                    json.dumps(
                        {k: v for k, v in data.items() if v is not None}, ensure_ascii=False
                    ),
                ),
            ).lastrowid
        attempt = ledger._job(job)["current_attempt"] if job else None
        db.execute(
            """INSERT INTO workflow_fault_links SELECT ?,?,?,? WHERE NOT EXISTS(
                    SELECT 1 FROM workflow_fault_links WHERE fault=? AND job IS ? AND service IS ?)""",
            (fault, job, attempt, service, fault, job, service),
        )
        for e in chain:
            vars(e)["_agokit_fault"] = fault
        return fault
    except (sqlite3.Error, ValueError, TypeError, AttributeError, OSError):
        return None


def lookup(ledger, *, job=None, service=None, detail=False):
    db = ledger.db
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='workflow_fault_links'").fetchone():
        return {}
    row = db.execute(
        """SELECT f.* FROM workflow_fault_links l JOIN workflow_faults f ON f.id=l.fault
             WHERE (l.job=? AND l.attempt=(SELECT current_attempt FROM jobs WHERE id=?)) OR l.service=?
             ORDER BY f.id DESC LIMIT 1""",
        (job, job, service),
    ).fetchone()
    if not row:
        return {}
    data = json.loads(row["detail"])
    if not detail:
        data.pop("trace", None)
        data.pop("message", None)
        data.pop("unfinished_steps", None)
    return {"last_fault": {"id": row["id"], "at": row["at"], **data}}
