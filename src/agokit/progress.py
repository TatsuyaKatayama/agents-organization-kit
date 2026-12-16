"""Immutable ACP estimates. Only accepted turns inform subsequent estimates."""

from datetime import UTC, datetime, timedelta
from statistics import median

DEFAULT_TIMEOUT = 600


def effective_timeout(timeout, parent_deadline, now):
    if timeout < 1:
        raise ValueError("タイムアウトは1秒以上で指定してください。")
    if parent_deadline is None:
        return timeout
    remaining = (parent_deadline - now).total_seconds()
    if remaining <= 0:
        raise ValueError("親の期限を過ぎています。")
    return min(timeout, remaining)


def start(ledger, job, target, route, role):
    db = ledger.db
    db.execute("""CREATE TABLE IF NOT EXISTS acp_predictions(
        job INTEGER PRIMARY KEY REFERENCES jobs, stage TEXT, role TEXT, model TEXT,
        samples INTEGER NOT NULL, seconds REAL)""")
    stage = route.task.task_id if route else None
    current = ledger._job(job)
    if not stage and current["parent"]:
        flow = db.execute(
            "SELECT workflow FROM workflow_runs WHERE job=?", (current["parent"],)
        ).fetchone()
        if flow:
            stage = flow[0]
    role = role or target.agent
    durations = []
    if stage:
        rows = db.execute(
            """SELECT s.opened_at,s.closed_at FROM acp_predictions p
            JOIN jobs j ON j.id=p.job JOIN acp_turns t ON t.job=j.id
            JOIN sessions s ON s.id=t.session JOIN acp_runs r ON r.session=s.id
            WHERE j.project=? AND p.stage=? AND p.role=? AND p.model IS ?
              AND r.deployment=? AND j.state='completed' AND r.stop_reason='end_turn'
              AND s.closed_at IS NOT NULL""",
            (current["project"], stage, role, target.model, target.name),
        )
        for begin, end in rows:
            seconds = (datetime.fromisoformat(end) - datetime.fromisoformat(begin)).total_seconds()
            if seconds >= 0:
                durations.append(seconds)
    db.execute(
        "INSERT INTO acp_predictions VALUES (?,?,?,?,?,?)",
        (job, stage, role, target.model, len(durations), median(durations) if durations else None),
    )


def report(ledger, job, now=None):
    db = ledger.db
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='acp_predictions'"
    ).fetchone():
        return None
    row = db.execute(
        """SELECT p.*,s.opened_at,s.closed_at,r.stop_reason,j.state
        FROM acp_predictions p JOIN acp_turns t ON t.job=p.job
        JOIN sessions s ON s.id=t.session JOIN acp_runs r ON r.session=s.id
        JOIN jobs j ON j.id=p.job WHERE p.job=?""",
        (job,),
    ).fetchone()
    if row is None:
        return None
    activity = db.execute(
        "SELECT note,at FROM events WHERE job=? AND kind='acp' ORDER BY id DESC LIMIT 1", (job,)
    ).fetchone()
    start_at = datetime.fromisoformat(row["opened_at"])
    closed = datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None
    end = closed or now or datetime.now(UTC)
    eta = start_at + timedelta(seconds=row["seconds"]) if row["seconds"] is not None else None
    completed = closed if row["stop_reason"] == "end_turn" and row["state"] == "completed" else None
    return {
        "stage": row["stage"],
        "role": row["role"],
        "model": row["model"],
        "state": row["state"],
        "stop_reason": row["stop_reason"],
        "started_at": row["opened_at"],
        "elapsed_seconds": (end - start_at).total_seconds(),
        "last_activity_at": activity["at"] if activity else None,
        "last_activity": activity["note"] if activity else None,
        "predicted_at": row["opened_at"],
        "samples": row["samples"],
        "estimated_completion": eta.isoformat() if eta else None,
        "overdue": end > eta if eta and not closed and row["state"] == "running" else None,
        "completed_at": completed.isoformat() if completed else None,
        "error_seconds": (completed - eta).total_seconds() if completed and eta else None,
    }
