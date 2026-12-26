"""Explicit durable boundaries for deterministic workflows."""

import json
from uuid import uuid4

from .history import VersionManager
from .jobs import JobManager
from .ledger import connect


class Parked(Exception):
    pass


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS workflow_boundaries(
        job INTEGER PRIMARY KEY REFERENCES jobs, identity TEXT, pending TEXT,
        pause INTEGER DEFAULT 0, history TEXT DEFAULT '{}')""")


def transition(db, job, action, actor, **options):
    row = db._job(job)
    return JobManager(db).transition(
        job,
        attempt=1,
        revision=row["revision"],
        command_id=uuid4().hex,
        actor=actor,
        action=action,
        **options,
    )


def get(db, job):
    schema(db.db)
    row = db.db.execute("SELECT * FROM workflow_boundaries WHERE job=?", (job,)).fetchone()
    if not row or db._job(job)["current_attempt"] != 1:
        raise ValueError("再開可能な手順ではありません")
    return row


def save(db, job, data):
    db.db.execute("UPDATE workflow_boundaries SET pending=? WHERE job=?", (json.dumps(data), job))


def park(ctx, data):
    with connect(ctx.org) as db:
        get(db, ctx.job)
        data["reason"] = "approval" if data["kind"] == "approval" else "user_input"
        data["id"] = uuid4().hex
        save(db, ctx.job, data)
        transition(
            db,
            ctx.job,
            "wait",
            ctx.role,
            reason=data["reason"],
            target=data["id"],
            checkpoint=data["key"],
        )
        if get(db, ctx.job)["pause"]:
            transition(db, ctx.job, "suspend", ctx.role, stopped=True)
    raise Parked


def recall(ctx, key):
    with connect(ctx.org) as db:
        return json.loads(get(db, ctx.job)["history"]).get(key)


def remember(db, job, key, result):
    history = json.loads(get(db, job)["history"])
    if key in history:
        raise ValueError("処理済みです")
    history[key] = result
    db.db.execute(
        "UPDATE workflow_boundaries SET history=? WHERE job=?", (json.dumps(history), job)
    )


def boundary(ctx, key):
    with connect(ctx.org) as db:
        requested = get(db, ctx.job)["pause"]
    if requested and not recall(ctx, key):
        park(ctx, {"kind": "pause", "key": key})


def control(org, job, role, command):
    action = command
    with connect(org) as db:
        row = get(db, job)
        identity = json.loads(row["identity"])
        if identity["role"] != role or identity["parent"] is not None:
            raise ValueError("親の起案者が操作してください")
        ids = [job]
        for child in ids:
            ids.extend(
                r[0]
                for r in db.db.execute(
                    """SELECT j.id FROM jobs j JOIN workflow_boundaries b ON b.job=j.id
                WHERE parent=? AND (j.state='running' OR b.pending IS NOT NULL)""",
                    (child,),
                )
            )
        if action == "cancel":
            if any(db._job(i)["state"] == "running" for i in ids):
                raise ValueError("安全な境界で停止してください")
            return transition(db, job, "cancel", role, stopped=True)
        if action == "unpause":
            for i in reversed(ids):
                transition(db, i, "resume", role)
                db.db.execute("UPDATE workflow_boundaries SET pause=0 WHERE job=?", (i,))
            return db._job(job)
        if action != "pause":
            raise ValueError(action)
        for i in reversed(ids):
            if db._job(i)["state"] != "running":
                if not get(db, i)["pending"]:
                    raise ValueError("実行中の手順がありません")
                transition(db, i, "suspend", role, stopped=True)
            db.db.execute("UPDATE workflow_boundaries SET pause=1 WHERE job=?", (i,))
        return db._job(job)


def interrupted(db, pid, root):
    """Called after wait(), inside the service transition to held."""
    import socket

    from .budgets import BudgetManager
    from .ledger import now

    calls = db.rows(
        "SELECT * FROM operation_calls WHERE pid=? AND owner=? AND state IN ('sending','reserved')",
        pid,
        socket.gethostname(),
    )
    for call in calls:
        job = call["job"]
        if call["kind"] not in ("service", "workflow", "ask"):
            continue
        if job and db._job(job)["state"] == "running":
            if call["kind"] == "workflow":
                identity = json.loads(get(db, job)["identity"])
                save(db, job, {"kind": "process", "id": uuid4().hex})
                transition(db, job, "suspend", identity["role"], stopped=True)
            elif call["kind"] == "ask":
                for turn in db.rows("SELECT session FROM acp_turns WHERE job=?", job):
                    sid = turn["session"]
                    event = f"acp:{sid}"
                    if db.db.execute(
                        "SELECT 1 FROM spending WHERE id=? AND state='reserved'", (event,)
                    ).fetchone():
                        BudgetManager(db).unknown(event)
                    db.db.execute(
                        "UPDATE acp_runs SET stop_reason='interrupted' WHERE session=? AND stop_reason IS NULL",
                        (sid,),
                    )
                # The local request ended. The external effect remains unknown in RunStore.
                db._record(
                    job, None, "interrupted", "cancelled", actor="core", note="外部操作の確認が必要"
                )
        if job:
            db.db.execute(
                "UPDATE sessions SET closed_at=? WHERE closed_at IS NULL AND id IN (SELECT session FROM job_sessions WHERE job=? AND attempt=?)",
                (now(), job, call["attempt"]),
            )
        db.db.execute(
            "UPDATE operation_calls SET state='cancelled',updated=? WHERE id=?", (now(), call["id"])
        )
    if root and db._job(root)["state"] == "running":
        raise ValueError("中断対象を特定できません")


def restore(db, job, identity, release):
    row = get(db, job)
    if not row["pending"] or json.loads(row["identity"]) != identity:
        raise ValueError("再開条件が一致しません")
    VersionManager(db).check(job, 1)
    event = json.loads(row["pending"])
    role = identity["role"]
    if db._job(job)["state"] == "suspended":
        transition(db, job, "resume", role)
    if event.get("requires_release") and not release.strip():
        raise ValueError("手順が再開の根拠を要求しています")
    if event["kind"] == "process":
        db.db.execute("UPDATE workflow_boundaries SET pending=NULL,pause=0 WHERE job=?", (job,))
        return
    if event["kind"] in ("meeting", "approval"):
        from .workflow_gate import finish

        value = finish(db, job, event)
    elif event["kind"] == "invalid_response":
        if not event.get("corrected"):
            raise ValueError("担当者の訂正回答が必要です")
        value = event["corrected"]
    elif event["kind"] == "limit":
        value = release or True
    else:
        value = event.get("child", True)
    if event["kind"] == "child":
        child = get(db, value)
        if db._job(value)["parent"] != job or not child["pending"]:
            raise ValueError("子の再開条件不一致")
        nested = json.loads(child["pending"])
        if nested.get("requires_release") and not release.strip():
            raise ValueError("子手順が再開の根拠を要求しています")
        if nested["kind"] in ("meeting", "approval"):
            from .workflow_gate import expired

            if nested["phase"] != "done" and not (nested["kind"] == "approval" and expired(nested)):
                raise ValueError("子の判断待ちです")
        if nested["kind"] == "invalid_response" and not nested.get("corrected"):
            raise ValueError("子の訂正回答が必要です")
    if event["kind"] != "child" or not json.loads(row["history"]).get(event["key"]):
        remember(db, job, event["key"], value)
    transition(
        db,
        job,
        "resolve",
        role,
        reason=event["reason"],
        target=event["id"],
        request_id=f"workflow-{job}",
        outcome="met",
    )
    db.db.execute("UPDATE workflow_boundaries SET pending=NULL,pause=0 WHERE job=?", (job,))
