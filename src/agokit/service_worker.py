"""One local coordinator per managed organization. Never runs a command from request text."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from . import diagnostics
from .execution import OnHold
from .intake import abandoned, activity, claim_file
from .ledger import connect, read_only
from .operations import OperationService
from .organization import Organization
from .run_store import encode
from .service_queue import Queue, installed

LOCK = "service-coordinator"
RELOAD = object()
FORCE_EXIT = object()
_spawn_lock = threading.Lock()
_workflow_children = set()
RELOAD_TOKEN = "reload1-"


def can_reload(db, generation):
    if status(db, generation)["state"] != "ready":
        return False
    worker = db.execute("SELECT token FROM service_worker").fetchone()
    return worker["token"].startswith(RELOAD_TOKEN) and idle(db)


def idle(db):
    return not installed(db) or (
        not db.execute(
            "SELECT 1 FROM service_runs WHERE state IN ('queued','running') OR (state='waiting' AND due IS NOT NULL)"
        ).fetchone()
        and not db.execute("SELECT 1 FROM service_schedules WHERE state='active'").fetchone()
    )


def alive(org):
    return not abandoned(org, socket.gethostname(), LOCK)


def status(db, generation):
    if not installed(db):
        return {"state": "offline"}
    worker = db.execute("SELECT * FROM service_worker").fetchone()
    if not worker or worker["generation"] != generation:
        return {"state": "offline"}
    counts = dict(db.execute("SELECT state,count(*) FROM service_runs GROUP BY state"))
    due = db.execute(
        "SELECT min(due) FROM (SELECT due FROM service_runs WHERE state IN ('queued','waiting') UNION ALL SELECT due FROM service_schedules WHERE state='active')"
    ).fetchone()[0]
    return {
        "state": "ready" if time.time() - worker["beat"] < 10 else "stale",
        "pid": worker["pid"],
        "beat": worker["beat"],
        "counts": counts,
        "next": due,
    }


def ensure(org, generation):
    end = time.monotonic() + 20
    process = None
    while time.monotonic() < end:
        with read_only(org) as db:
            row = OperationService(db).row()
            if row["state"] != "open" or row["generation"] != generation:
                return
            state = status(db.db, generation)
        if state["state"] == "ready" and alive(org):
            return
        if process and process.poll() is not None:
            process = None
        if not process and not alive(org):
            try:
                with claim_file(org, "coordinator-start"):
                    if not alive(org):
                        opts = (
                            {"creationflags": subprocess.CREATE_NO_WINDOW}
                            if os.name == "nt"
                            else {"start_new_session": True}
                        )
                        process = subprocess.Popen(
                            [
                                sys.executable,
                                "-m",
                                "agokit.service_worker",
                                str(org.base),
                                str(generation),
                            ],
                            cwd=sys.prefix,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            **opts,
                        )
                threading.Thread(target=process.wait, daemon=True).start() if process else None
            except OSError:
                pass
        time.sleep(0.1)
    raise OnHold("常駐プロセスが応答しません。status を確認してください")


def recover_runs(q):
    for row in q.db.execute("SELECT id,resume FROM service_runs WHERE state='running'").fetchall():
        diagnostics.record(
            q.ledger, InterruptedError(), "worker_interrupted", job=row["resume"], service=row["id"]
        )
        q.move(row["id"], "unknown", {"reason": "worker interrupted", "evidence_required": True})


def work(org, generation, key):
    from .service_runtime import execute

    failure = None

    try:
        with read_only(org) as db:
            row = dict(db.db.execute("SELECT * FROM service_runs WHERE id=?", (key,)).fetchone())
            OperationService(db).require_open(generation)
        with activity(org, "service", [key, generation]), diagnostics.target(service=key):
            result = asyncio.run(execute(org, row))
            encode(result)
    except OnHold as exc:
        failure = exc
        result = {"state": "held", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - isolate uncertain external effects
        failure = exc
        result = {"state": "unknown", "reason": type(exc).__name__}
    with connect(org) as db:
        q = Queue(db)
        current = q.get(key)
        if current["generation"] != generation or current["state"] != "running":
            return
        if failure is not None:
            diagnostics.record(db, failure, "service", service=key, job=current["resume"])
            if (
                current["resume"]
                and not current["cancel"]
                and json.loads(current["request"])["procedure"].startswith("workflow/")
            ):
                root = db._job(current["resume"])
                if db.awaiting_children(root) or (
                    root["state"] == "failed" and db.execution_result(root) == "failed"
                ):
                    q.workflow_result(
                        current,
                        {
                            "job": root["id"],
                            "attempt": root["current_attempt"],
                            "state": root["state"],
                        },
                    )
                    return
        state = result["state"]
        if state == "approval" and json.loads(current["request"])["procedure"].startswith(
            "workflow/"
        ):
            # The vote may have committed after the workflow returned but before this write.
            if current["cancel"]:
                q.move(
                    key, "held", {"reason": "取消要求を照合してください", "job": current["resume"]}
                )
            else:
                q.workflow_result(current, result)
            return
        if state == "held" and result.get("due") is not None:
            state = "waiting"
        if state == "waiting" and current["cancel"] and not row["cancel"]:
            result["due"] = time.time()
        if state in ("suspended", "approval", "owner_pending", "revise", "cancel_requested"):
            if state in ("suspended", "approval"):
                db.db.execute(
                    "UPDATE service_runs SET resume=? WHERE id=?", (result.get("job"), key)
                )
            state = "held"
        if state == "waiting" and "due" not in result:
            db.db.execute("UPDATE service_runs SET resume=? WHERE id=?", (result.get("job"), key))
            state = "held"
        q.move(key, state, result, result.get("due"))


def iteration(org, generation, token, first, capacity):
    keys = []
    with connect(org) as db:
        q = Queue(db)
        row = q.ops.row()
        if row["generation"] != generation or row["state"] != "open":
            if q.db.execute(
                "SELECT 1 FROM service_worker WHERE generation=? AND token=?",
                (generation, "force:" + token),
            ).fetchone():
                return FORCE_EXIT
            return None
        if row["config"] != org.root.name:
            return RELOAD
        if first:
            q.ops.require_open(generation)
            from .intake import recover

            recover(db)
            recover_runs(q)
            q.db.execute(
                "INSERT OR REPLACE INTO service_worker VALUES(1,?,?,?,?)",
                (generation, os.getpid(), time.time(), token),
            )
        elif not q.db.execute(
            "UPDATE service_worker SET beat=? WHERE token=?", (time.time(), token)
        ).rowcount:
            return None
        q.tick(first)
        if capacity:
            for r in q.db.execute(
                """SELECT * FROM service_runs s WHERE state IN ('queued','waiting') AND due<=?
                AND (schedule IS NULL OR NOT EXISTS(SELECT 1 FROM service_runs x WHERE x.schedule=s.schedule AND x.rowid<s.rowid AND x.state NOT IN ('failed','completed','cancelled')))
                ORDER BY due,rowid LIMIT ?""",
                (time.time(), capacity),
            ).fetchall():
                k = r["id"]
                if r["config"] != org.root.name:
                    q.move(k, "held", {"reason": "構成版の変更。旧版を照合してください"})
                    continue
                q.db.execute(
                    "UPDATE service_runs SET generation=?,state='running',updated=? WHERE id=?",
                    (generation, time.time(), k),
                )
                q.emit(k, "running", {"generation": generation})
                keys.append(k)
    return keys


def supervised(org, generation, key):
    """Only the owner of this process handle can interrupt its child."""
    with read_only(org) as db:
        spec = json.loads(
            db.db.execute("SELECT request FROM service_runs WHERE id=?", (key,)).fetchone()[0]
        )
    if not spec["procedure"].startswith("workflow/"):
        return work(org, generation, key)
    import multiprocessing

    # spawn gives us the real Python process handle, including inside a Windows venv.
    child = multiprocessing.get_context("spawn").Process(target=work, args=(org, generation, key))
    with _spawn_lock:
        child.start()
        _workflow_children.add(child)
    try:
        while child.is_alive():
            child.join(timeout=0.3)
            if child.is_alive():
                with read_only(org) as db:
                    pause = db.db.execute(
                        "SELECT 1 FROM service_pauses WHERE run=?", (key,)
                    ).fetchone()
                if pause:
                    child.kill()
                    child.join()
                    from .checkpoints import interrupted

                    with connect(org) as db:
                        q = Queue(db)
                        row = q.get(key)
                        if row["generation"] == generation and row["state"] == "running":
                            diagnostics.record(
                                db,
                                InterruptedError(),
                                "pause",
                                service=key,
                                job=row["resume"],
                                exit_code=child.exitcode,
                            )
                            interrupted(db, child.pid, row["resume"])
                            q.move(key, "held", {"reason": "pause", "job": row["resume"]})
                    return
        if child.exitcode:
            error = ChildProcessError("ワークフロープロセス異常終了")
            error.exit_code = child.exitcode
            raise error
    finally:
        child.join()
        with _spawn_lock:
            _workflow_children.discard(child)
            child.close()


def serve(org, generation):
    token = RELOAD_TOKEN + uuid4().hex
    with claim_file(org, LOCK):
        first = True
        with ThreadPoolExecutor(max_workers=4) as pool:
            active = {}
            while True:
                for future in list(active):
                    if future.done():
                        key = active.pop(future)
                        if (failure := future.exception()) is not None:
                            with connect(org) as db:
                                q = Queue(db)
                                row = q.get(key)
                                if row["state"] == "running":
                                    diagnostics.record(
                                        db,
                                        failure,
                                        "worker",
                                        job=row["resume"],
                                        service=key,
                                        exit_code=getattr(failure, "exit_code", None),
                                    )
                                    q.move(key, "unknown", {"reason": "worker failed"})
                keys = iteration(org, generation, token, first, 4 - len(active))
                if keys is FORCE_EXIT:
                    # Only the owning coordinator may terminate its workflow
                    # children. Never kill a PID read from the ledger.
                    with _spawn_lock:
                        for child in _workflow_children:
                            try:
                                child.kill()
                                child.join(timeout=2)
                            except (OSError, ValueError):
                                pass
                        # Thread-pool shutdown would wait for blocked calls.
                        # The replacement reconciles abandoned work under LOCK.
                        os._exit(0)
                if keys is RELOAD:
                    org = Organization.load(org.base)
                    continue
                if keys is None:
                    break
                first = False
                for key in keys:
                    active[pool.submit(supervised, org, generation, key)] = key
                time.sleep(0.35)
        with connect(org) as db:
            db.db.execute("DELETE FROM service_worker WHERE token=?", (token,))
            OperationService(db).finish_stop()


if __name__ == "__main__":
    serve(Organization.load(Path(sys.argv[1])), int(sys.argv[2]))
