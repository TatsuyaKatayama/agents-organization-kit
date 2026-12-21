"""Check external effects and record evidence without deciding a job's next state."""

from .ledger import now


def has_unresolved_effects(ledger, job):
    """A missing result from any attempt can make re-execution unsafe."""
    return (
        ledger.db.execute(
            """SELECT 1 FROM invocations WHERE job=? AND state='unknown'
           UNION ALL
           SELECT 1 FROM external_work WHERE job=? AND state NOT IN ('stopped','finished')
           UNION ALL
           SELECT 1 FROM approval_uses u JOIN approvals a ON a.id=u.approval
           WHERE a.job=? AND u.state='unknown' LIMIT 1""",
            (job, job, job),
        ).fetchone()
        is not None
    )


def record_recovery(ledger, key, actor, outcome, evidence, *, test=False):
    table = "setup_tests" if test else "operation_calls"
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
        record_recovery(ledger, calls[0]["id"], actor, outcome, evidence)
