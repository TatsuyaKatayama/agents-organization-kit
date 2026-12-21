"""Admission and crash evidence for trusted, local CLI processes."""

import os
import socket
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4

from .execution import OnHold
from .ledger import connect, now
from .operations import OperationService
from .planning import fingerprint

_current = ContextVar("agokit_operation", default=None)


@contextmanager
def claim_file(org, key):
    """Only the management PC owns these locks. A dead process releases its lock."""
    directory = org.base / ".agokit" / "locks"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / fingerprint(key)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def abandoned(org, owner, key):
    if not owner or owner != socket.gethostname() or not key:
        return False
    try:
        with claim_file(org, key):
            return True
    except OSError:
        return False


def gate(ledger):
    context = _current.get()
    generation = OperationService(ledger).require_open(context[1] if context else None)
    if context and (context[0] != ledger.org.base or generation != context[1]):
        raise OnHold("受付の組織または世代が異なります。")
    return generation


def bind(ledger, job):
    context = _current.get()
    if context:
        gate(ledger)
        changed = ledger.db.execute(
            """UPDATE operation_calls SET job=?,attempt=?,updated=?
            WHERE id=? AND generation=? AND state='sending' AND job IS NULL""",
            (job, ledger._job(job)["current_attempt"], now(), context[2], context[1]),
        )
        if changed.rowcount != 1:
            raise OnHold("処理の受付記録を確認してください。")


@contextmanager
def activity(org, kind, identity, *, token=None, job=None):
    if not org.home:
        yield
        return
    key = uuid4().hex
    digest = fingerprint([kind, identity])
    with claim_file(org, key):
        with connect(org) as ledger:
            generation = gate(ledger)
            request = fingerprint([kind, token]) if token is not None else None
            if token is not None and (
                not token.strip()
                or ledger.db.execute(
                    "SELECT 1 FROM operation_calls WHERE evidence=?", (request,)
                ).fetchone()
            ):
                raise OnHold("この操作 ID は既に使用されています。")
            admission = ledger.db.execute(
                """INSERT INTO operation_calls(id,generation,kind,state,owner,pid,started,updated,digest,evidence)
                VALUES (?,?,?,'reserved',?,?,?,?,?,?)
                ON CONFLICT(digest) WHERE state IN ('reserved','sending','unknown') DO NOTHING""",
                (
                    key,
                    generation,
                    kind,
                    socket.gethostname(),
                    os.getpid(),
                    now(),
                    now(),
                    digest,
                    request,
                ),
            )
            if not admission.rowcount:
                raise OnHold("同じ処理が進行中または結果不明です。")
        with connect(org) as ledger:
            if (
                gate(ledger) != generation
                or ledger.db.execute(
                    """UPDATE operation_calls SET state='sending',updated=?
                    WHERE id=? AND state='reserved' AND generation=?""",
                    (now(), key, generation),
                ).rowcount
                != 1
            ):
                raise OnHold("送信前に受付が終了しました。")
        scope = _current.set((org.base, generation, key))
        try:
            if job is not None:
                with connect(org) as ledger:
                    bind(ledger, job)
            yield
        finally:
            _current.reset(scope)
            with connect(org) as ledger:
                ledger.db.execute(
                    """UPDATE operation_calls SET state=CASE WHEN EXISTS
                    (SELECT 1 FROM jobs WHERE id=operation_calls.job AND state='unknown')
                    THEN 'unknown' ELSE 'done' END,updated=? WHERE id=? AND state='sending'""",
                    (now(), key),
                )
                OperationService(ledger).finish_stop()


def recover(ledger):
    """Only unfinished sends from demonstrably retired local owners are quarantined."""
    db = ledger.db
    for row in ledger.rows("SELECT * FROM operation_calls WHERE state IN ('reserved','sending')"):
        if not abandoned(ledger.org, row["owner"], row["id"]):
            continue
        state = "cancelled" if row["state"] == "reserved" else "unknown"
        job = row["job"]
        if job:
            current = ledger._job(job)
            if current["current_attempt"] == row["attempt"] and current["state"] == "running":
                ledger._record(job, None, "interrupted", "unknown", actor="core")
            if current["state"] in ("failed", "completed", "cancelled", "approval"):
                state = "done"
            for turn in ledger.rows("SELECT session FROM acp_turns WHERE job=?", job):
                db.execute(
                    "UPDATE acp_runs SET stop_reason='interrupted' WHERE session=? AND stop_reason IS NULL",
                    (turn["session"],),
                )
            db.execute(
                """UPDATE sessions SET closed_at=? WHERE closed_at IS NULL AND id IN
                (SELECT session FROM job_sessions WHERE job=? AND attempt=?)""",
                (now(), job, row["attempt"]),
            )
        db.execute(
            "UPDATE operation_calls SET state=?,updated=? WHERE id=?", (state, now(), row["id"])
        )
    for test in ledger.rows("SELECT * FROM setup_tests WHERE state IN ('reserved','sending')"):
        if abandoned(ledger.org, test["owner"], test["lock_id"]):
            db.execute(
                "UPDATE setup_tests SET state=?,detail='interrupted' WHERE id=?",
                ("unknown" if test["state"] == "sending" else "failed", test["id"]),
            )


def _record_recovery(ledger, table, key, actor, outcome, evidence):
    ledger.db.execute(
        "INSERT INTO recoveries VALUES (?,?,?,?,?,?)",
        (table + ":" + key, table, actor, outcome, evidence, now()),
    )
    ledger.db.execute(f"UPDATE {table} SET state='reconciled' WHERE id=?", (key,))


def reconcile_job_call(ledger, job, attempt, actor, outcome, evidence):
    """Share the job decision only with its unambiguous admission record."""
    calls = ledger.rows(
        """SELECT id FROM operation_calls WHERE job=? AND attempt=?
           AND kind IN ('ask','workflow') AND state='unknown' LIMIT 2""",
        job,
        attempt,
    )
    if len(calls) == 1:
        _record_recovery(ledger, "operation_calls", calls[0]["id"], actor, outcome, evidence)


def reconcile(org, key, outcome, evidence, *, test=False):
    if not evidence.strip():
        raise ValueError("照合根拠を指定してください。")
    with connect(org) as ledger:
        recover(ledger)
        table = "setup_tests" if test else "operation_calls"
        row = ledger.db.execute(
            f"SELECT * FROM {table} WHERE id=? AND state='unknown'", (key,)
        ).fetchone()
        if not row:
            raise ValueError("結果不明の処理 ID を確認してください。")
        if not test and row["job"]:
            from .jobs import JobManager

            job = row["job"]
            current = ledger._job(job)
            if (
                current["current_attempt"] != row["attempt"]
                or JobManager(ledger)._unconfirmed(job)
                or ledger.has_open_children(job)
            ):
                raise OnHold("外部処理と子ジョブの照合が必要です。")
            if current["state"] == "unknown":
                if ledger.workflow_owner(job):
                    raise OnHold("先に workflow reconcile で照合してください。")
                ledger._record(
                    job,
                    None,
                    "reconciliation",
                    "approval" if outcome == "succeeded" else "failed",
                    actor="user",
                    note=evidence,
                )
        _record_recovery(ledger, table, key, "user", outcome, evidence)
        OperationService(ledger).finish_stop()
        return {"id": key, "outcome": outcome}
