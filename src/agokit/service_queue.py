"""Local management queue. Mutators run under the ledger's BEGIN IMMEDIATE."""

import json
import math
import time
from contextlib import contextmanager

from .operations import OperationService
from .organization import validate_id
from .run_store import RunStore, digest, encode
from .scheduler import check, first, instant, occurrences

FINAL = ("completed", "failed", "cancelled")
DDL = (
    """CREATE TABLE IF NOT EXISTS service_pauses(run TEXT PRIMARY KEY REFERENCES service_runs(id))""",
    """CREATE TABLE IF NOT EXISTS procedure_subjects(run TEXT PRIMARY KEY REFERENCES service_runs(id),body TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS service_worker(singleton INTEGER PRIMARY KEY, generation INTEGER,pid INTEGER,beat REAL, token TEXT)""",
    """CREATE TABLE IF NOT EXISTS service_runs(id TEXT PRIMARY KEY,project TEXT,request TEXT,pin TEXT,config TEXT,generation INTEGER,state TEXT,due REAL,result TEXT,schedule TEXT,origin TEXT,updated REAL,cancel INTEGER DEFAULT 0,resume INTEGER,UNIQUE(schedule,id))""",
    """CREATE INDEX IF NOT EXISTS service_due ON service_runs(state,due)""",
    """CREATE TABLE IF NOT EXISTS service_schedules(id TEXT PRIMARY KEY,spec TEXT,revision INTEGER,state TEXT,due REAL,blocked INTEGER DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS service_slots(schedule TEXT,stamp REAL,run TEXT UNIQUE,PRIMARY KEY(schedule,stamp))""",
    """CREATE TABLE IF NOT EXISTS service_events(seq INTEGER PRIMARY KEY AUTOINCREMENT,project TEXT,run TEXT,kind TEXT,at REAL,data TEXT,notify INTEGER)""",
    """CREATE INDEX IF NOT EXISTS service_stream ON service_events(project,seq)""",
    """CREATE TABLE IF NOT EXISTS service_signatures(hook TEXT,run TEXT,signature TEXT,PRIMARY KEY(hook,run))""",
    """CREATE TABLE IF NOT EXISTS service_triggers(id TEXT PRIMARY KEY,spec TEXT,signature TEXT,enabled INTEGER)""",
)


def schema(db):
    for sql in DDL:
        db.execute(sql)


def installed(db):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='service_runs'"
        ).fetchone()
        is not None
    )


def validate_request(spec):
    check(
        isinstance(spec, dict) and type(spec.get("schema")) is int and spec["schema"] == 1,
        "要求のschemaは1です",
    )
    validate_id(spec.get("id"))
    validate_id(spec.get("project"), project=True)
    check(isinstance(spec.get("inputs"), dict), "inputs が必要です")
    proc = spec.get("procedure")
    check(
        isinstance(proc, str)
        and proc.partition("/")[0] in ("workflow", "standard", "agent")
        and proc.count("/") == 1,
        "手順種別が不正です",
    )
    validate_id(proc.split("/")[1])
    if "deadline" in spec:
        instant(spec["deadline"])
    policy = spec.get("notify", {})
    check(
        isinstance(policy, dict)
        and set(policy) <= {"mode", "seconds", "percent"}
        and policy.get("mode", "all") in ("all", "none", "complete", "error"),
        "通知設定が不正です",
    )
    for k, maximum in (("seconds", 31536000), ("percent", 100)):
        if k in policy:
            check(type(policy[k]) is int and 1 <= policy[k] <= maximum, "通知間隔が不正です")
    encode(spec)


def progress_of(data):
    p = data.get("progress", {})
    if isinstance(p, dict):
        p = p.get("progress")
    if type(p) in (int, float) and math.isfinite(p) and 0 <= p <= 1:
        return p
    return None


class Queue:
    def __init__(self, ledger, clock=time.time):
        self.ledger = ledger
        self.db = ledger.db
        self.clock = clock
        self.ops = OperationService(ledger)
        check(self.ops.row() is not None, "setup 適用済みの組織が必要です")
        schema(self.db)

    def get(self, key):
        row = self.db.execute("SELECT * FROM service_runs WHERE id=?", (key,)).fetchone()
        check(row, "依頼が見つかりません")
        return row

    def show(self, key, *, detail=False):
        from .diagnostics import lookup

        row = self.get(key)
        return {
            **lookup(self.ledger, service=key, detail=detail),
            **{
                k: row[k]
                for k in ("id", "project", "generation", "state", "due", "updated", "cancel")
            },
            "result": json.loads(row["result"] or "{}"),
        }

    def enqueue(self, spec, *, schedule=None, origin=None, internal=None):
        validate_request(spec)
        key = internal or spec["id"]
        project = spec["project"]
        check(
            self.db.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone(),
            "案件がありません",
        )
        body = encode(spec)
        old = self.db.execute("SELECT request FROM service_runs WHERE id=?", (key,)).fetchone()
        if old:
            check(old[0] == body, "同じ依頼IDで内容が異なります")
            return self.show(key)
        from .service_runtime import pinned

        pin = pinned(self.ledger, spec)
        row = self.ops.row()
        check(row["state"] == "open", "受付停止中")
        self.db.execute(
            "INSERT INTO service_runs(id,project,request,pin,config,generation,state,due,schedule,origin,updated) VALUES(?,?,?,?,?,?,'queued',?,?,?,?)",
            (
                key,
                project,
                body,
                pin,
                row["config"],
                row["generation"],
                self.clock(),
                schedule,
                origin,
                self.clock(),
            ),
        )
        self.emit(key, "queued", {})
        return self.show(key)

    @contextmanager
    def delivery(self, project, key, source):
        self.db.execute("SAVEPOINT delivery")
        try:
            yield
        except (ValueError, KeyError, TypeError, OSError, OverflowError) as exc:
            self.db.execute("ROLLBACK TO delivery")
            if source == "schedule":
                self.db.execute("UPDATE service_schedules SET state='paused' WHERE id=?", (key,))
            else:
                self.db.execute("UPDATE service_triggers SET enabled=0 WHERE id=?", (key,))
            self.db.execute(
                "INSERT INTO service_events(project,run,kind,at,data,notify) VALUES(?,?,?,?,?,1)",
                (project, source + ":" + key, "held", self.clock(), encode({"reason": str(exc)})),
            )
        finally:
            self.db.execute("RELEASE delivery")

    def verify_target(self, spec):
        from .service_runtime import pinned

        check(
            spec.get("pin") == pinned(self.ledger, spec["request"]),
            "手順版が変わりました。再登録してください",
        )

    def emit(self, key, kind, data, *, triggers=True):
        row = self.get(key)
        spec = json.loads(row["request"])
        project = row["project"]
        policy = spec.get("notify", {})
        mode = policy.get("mode", "all")
        notify = (
            mode == "all"
            or (mode == "complete" and kind == "completed")
            or (
                mode == "error"
                and (
                    kind in ("failed", "unknown", "held")
                    or (kind == "waiting" and data.get("execution_result") == "failed")
                )
            )
        )
        now = self.clock()
        if notify and kind == "waiting":
            last = self.db.execute(
                "SELECT at,data FROM service_events WHERE run=? AND kind='waiting' AND notify ORDER BY seq DESC LIMIT 1",
                (key,),
            ).fetchone()
            if last:
                elapsed = now - last["at"]
                a, b = progress_of(data), progress_of(json.loads(last["data"]))
                step = policy.get("percent")
                notify = (
                    (not step and "seconds" not in policy)
                    or ("seconds" in policy and elapsed >= policy["seconds"])
                    or bool(
                        step and a is not None and int(100 * a / step) > int(100 * (b or 0) / step)
                    )
                )
        seq = self.db.execute(
            "INSERT INTO service_events(project,run,kind,at,data,notify) VALUES(?,?,?,?,?,?)",
            (project, key, kind, now, encode(data), int(notify)),
        ).lastrowid
        if not triggers or row["origin"] or kind in ("queued", "running"):
            return
        for hook in self.db.execute("SELECT * FROM service_triggers WHERE enabled=1").fetchall():
            rule = json.loads(hook["spec"])
            if rule["project"] != project or kind not in rule["events"]:
                continue
            if rule.get("source") and rule["source"] != key:
                continue
            value = data.get("output", data.get("progress", data))
            if isinstance(value, dict):
                value = {
                    k: v
                    for k, v in value.items()
                    if k not in ("after", "at", "due", "estimated_remaining_seconds")
                }
            signature = digest([key, kind, value])
            if self.db.execute(
                "SELECT 1 FROM service_signatures WHERE hook=? AND run=? AND signature=?",
                (hook["id"], key, signature),
            ).fetchone():
                continue
            if self.ops.row()["state"] != "open":
                continue
            req = rule["request"]
            payload = {"seq": seq, "kind": kind, "run": key}
            with self.delivery(project, hook["id"], "trigger"):
                self.verify_target(rule)
                self.enqueue(
                    {**req, "inputs": {**req["inputs"], "event": payload}},
                    origin=hook["id"],
                    internal="event:" + digest([hook["id"], seq]),
                )
                self.db.execute(
                    "INSERT OR REPLACE INTO service_signatures VALUES(?,?,?)",
                    (hook["id"], key, signature),
                )

    def trigger(self, spec):
        validate_id(spec["id"])
        validate_request(spec["request"])
        check(
            spec["project"] == spec["request"]["project"]
            and isinstance(spec["events"], list)
            and spec["events"]
            and set(spec["events"]) <= {*FINAL, "waiting", "unknown", "held"},
            "購読先またはイベント種別が不正です",
        )
        from .service_runtime import pinned

        spec = {**spec, "pin": pinned(self.ledger, spec["request"])}
        self.db.execute(
            "INSERT INTO service_triggers VALUES(?,?,NULL,1) ON CONFLICT(id) DO UPDATE SET spec=excluded.spec,enabled=1",
            (spec["id"], encode(spec)),
        )
        return {"id": spec["id"]}

    def events(self, project, after=0, *, notifications=False, authorize=None):
        validate_id(project, project=True)
        check(type(after) is int and after >= 0, "連番が不正です")
        if authorize is not None:
            check(authorize(project, "events") is True, "閲覧権限がありません")
        rows = self.db.execute(
            "SELECT * FROM service_events WHERE project=? AND seq>? AND notify>=? ORDER BY seq LIMIT 100",
            (project, after, int(notifications)),
        ).fetchall()
        return {
            "events": [{**dict(r), "schema": 1, "data": json.loads(r["data"])} for r in rows],
            "after": rows[-1]["seq"] if rows else after,
        }

    def move(self, key, state, result, due=None, *, triggers=True):
        self.db.execute("DELETE FROM service_pauses WHERE run=?", (key,))
        self.db.execute(
            "UPDATE service_runs SET state=?,result=?,due=?,updated=? WHERE id=?",
            (state, encode(result), due, self.clock(), key),
        )
        self.emit(key, state, result, triggers=triggers)

    def workflow_result(self, row, result, *, legacy=False, apply=True):
        """Project the root outcome without invoking the workflow or its harness."""
        from .reconciliation import has_unresolved_effects

        key, job = row["id"], row["resume"]
        spec = json.loads(row["request"])
        check(
            spec["procedure"].startswith("workflow/")
            and result.get("state") in ("approval", "waiting", "unknown", "failed")
            and result.get("job") == job
            and job is not None
            and not row["cancel"],
            "親WFの決裁待ちまたは停止記録が必要です",
        )
        current = self.ledger._job(job)
        owner = self.ledger.workflow_owner(job)
        check(
            current["project"] == row["project"] == spec["project"]
            and current["parent"] is None
            and owner
            and owner["job"] == job
            and spec["procedure"] == "workflow/" + owner["workflow"]
            and spec["inputs"].get("team") == owner["team"]
            and current["current_attempt"] == result.get("attempt", 1),
            "依頼と親WFの案件・手順・チーム・試行が一致しません",
        )
        state = current["state"]
        data = {**result, "state": state, "attempt": current["current_attempt"]}
        data.pop("reason", None)
        if state in FINAL:
            event = self.db.execute(
                """SELECT id,kind FROM events WHERE job=? AND attempt=? AND state=?
                   ORDER BY id DESC LIMIT 1""",
                (job, current["current_attempt"], state),
            ).fetchone()
            check(
                event
                and not self.ledger.has_open_children(job)
                and not has_unresolved_effects(self.ledger, job),
                "親WFの確定記録を照合してください",
            )
            outcome = {"completed": "accepted", "failed": "rejected", "cancelled": "cancelled"}[
                state
            ]
            if state != "cancelled" and event["kind"] != "decision":
                check(
                    state == "failed"
                    and (
                        not legacy
                        or event["kind"] in ("reconciliation", "workflow_error", "children_closed")
                    ),
                    "決裁記録を確認できません",
                )
                outcome = "failed"
            data.update(outcome=outcome, event=event["id"])
        elif self.ledger.awaiting_children(current) and not legacy:
            data.update(reason="child", execution_result="failed")
        elif legacy and not (
            row["state"] == "unknown"
            and state == "approval"
            and self.db.execute(
                "SELECT 1 FROM events WHERE job=? AND attempt=? AND kind='reconciliation' AND state='approval'",
                (job, current["current_attempt"]),
            ).fetchone()
        ):
            raise ValueError("親WFが未確定です。決裁または照合が必要です")
        elif state != "approval":
            state = "unknown" if state == "unknown" else "held"
            data.update(state=state, reason="親WFの状態を照合してください")
        if apply:
            self.move(key, state, data, triggers=not legacy and result["state"] == "approval")
        return {"id": key, "job": job, "before": row["state"], "state": state, "applied": apply}

    def sync(self, key, *, apply=False):
        row = self.get(key)
        result = json.loads(row["result"] or "{}")
        if row["state"] == "unknown":
            result = {"state": "unknown", "job": row["resume"], **result}
            check(result["state"] == "unknown", "親WFの照合が必要です")
        else:
            check(
                row["state"] == "held" and result.get("state") == "approval",
                "決裁保留または照合済みの親WFが対象です",
            )
        check(
            self.db.execute(
                "SELECT count(*) FROM service_runs WHERE resume=?", (row["resume"],)
            ).fetchone()[0]
            == 1,
            "親WFと依頼の対応が一意ではありません",
        )
        return self.workflow_result(row, result, legacy=True, apply=apply)

    def control(self, key, action, evidence=None, result=None):
        row = self.get(key)
        state = row["state"]
        if (
            state == "waiting"
            and row["due"] is None
            and json.loads(row["result"] or "{}").get("reason") == "child"
        ):
            raise ValueError("子ジョブの処理を先に完了してください")
        if (
            state == "unknown"
            and row["resume"]
            and not row["cancel"]
            and json.loads(row["request"])["procedure"].startswith("workflow/")
        ):
            raise ValueError("親WFを照合し service sync で同期してください")
        if action in ("resume", "cancel") and (
            state == "approval"
            or (
                state == "held"
                and json.loads(row["request"])["procedure"].startswith("workflow/")
                and json.loads(row["result"] or "{}").get("state") == "approval"
            )
        ):
            raise ValueError(
                "親WFで決裁・取消を行い、旧形式の保留は service sync で照合してください"
            )
        if action == "cancel":
            check(state not in (*FINAL, "unknown"), "取消不可または要照合")
            self.db.execute("UPDATE service_runs SET cancel=1 WHERE id=?", (key,))
            if state != "running":
                if not self.db.execute(
                    "SELECT 1 FROM service_events WHERE run=? AND kind='running'", (key,)
                ).fetchone():
                    self.move(key, "cancelled", {})
                else:
                    self.move(key, "waiting", {"cancel_requested": True}, self.clock())
        elif action == "stopped":
            check(
                row["cancel"] and state in ("held", "unknown") and evidence and evidence.strip(),
                "取消保留と停止・精算の根拠が必要です",
            )
            if row["resume"] is not None:
                check(
                    self.ledger._job(row["resume"])["state"] in FINAL,
                    "委託先の停止を確認してください",
                )
            self.move(
                key,
                "cancelled",
                {"evidence": evidence, "previous": json.loads(row["result"] or "{}")},
            )
        elif action == "resume":
            check(state == "held", "保留以外は再開できません")
            self.db.execute(
                "UPDATE service_runs SET state='queued',due=? WHERE id=?", (self.clock(), key)
            )
            self.emit(key, "resumed", {})
        elif action == "pause" and state == "running":
            check(
                json.loads(row["request"])["procedure"].startswith("workflow/")
                and not row["cancel"],
                "実行中の強制中断は Python ワークフロー専用です",
            )
            if self.db.execute("INSERT OR IGNORE INTO service_pauses VALUES(?)", (key,)).rowcount:
                self.emit(key, "pause_requested", {})
        elif action == "pause":
            check(state in ("queued", "waiting"), "実行中は中断点を待ってください")
            self.move(
                key, "held", {"reason": "pause", "partial": json.loads(row["result"] or "{}")}
            )
        else:
            check(
                state == "unknown"
                and evidence
                and evidence.strip()
                and action in ("absent", "confirmed"),
                "要照合の依頼と根拠が必要です",
            )
            pending = False
            if json.loads(row["request"])["procedure"].startswith("standard/"):
                directory = self.ledger.org.base / ".agokit" / "service-library" / row["project"]
                if (directory / "runs.sqlite3").exists():
                    store = RunStore(directory)
                    with store.exclusive(key):
                        with store.transaction() as journal:
                            effects = journal.execute(
                                """WITH RECURSIVE tree(id) AS (SELECT ? UNION SELECT runs.id FROM runs JOIN tree ON parent=tree.id)
                            SELECT run,step FROM effects JOIN tree ON run=tree.id WHERE state='unknown'""",
                                (key,),
                            ).fetchall()
                        check(
                            len(effects) <= 1,
                            "複数の未照合操作があります。操作別に照合してください",
                        )
                        if effects:
                            check(
                                action == "absent" or isinstance(result, dict),
                                "確認済み操作の応答が必要です",
                            )
                            store.resolve(
                                *effects[0], None if action == "absent" else result, evidence
                            )
                            pending = True
            self.move(
                key,
                "held" if action == "absent" or pending else "completed",
                {"evidence": evidence, "result": result, "outcome": action},
            )
        return self.show(key)

    def schedules(self):
        return {
            "items": [
                {**dict(r), "spec": json.loads(r["spec"])}
                for r in self.db.execute(
                    "SELECT * FROM service_schedules WHERE state!='deleted' ORDER BY id"
                )
            ]
        }

    def schedule(self, key, action, spec=None):
        validate_id(key)
        old = self.db.execute("SELECT * FROM service_schedules WHERE id=?", (key,)).fetchone()
        if action in ("create", "update"):
            check(
                (not old if action == "create" else old and old["state"] != "deleted"),
                "予定IDが不一致",
            )
            validate_request(spec["request"])
            from .service_runtime import pinned

            spec = {**spec, "pin": pinned(self.ledger, spec["request"])}
            check(
                self.db.execute(
                    "SELECT 1 FROM projects WHERE id=?", (spec["request"]["project"],)
                ).fetchone(),
                "案件がありません",
            )
            due = first(spec["rule"], self.clock())
            if old:
                self.db.execute(
                    "UPDATE service_schedules SET spec=?,revision=revision+1,due=?,blocked=0 WHERE id=?",
                    (encode(spec), due, key),
                )
            else:
                self.db.execute(
                    "INSERT INTO service_schedules VALUES(?,?,1,'active',?,0)",
                    (key, encode(spec), due),
                )
        else:
            check(old and old["state"] != "deleted", "予定がありません")
            state = {"pause": "paused", "resume": "active", "delete": "deleted"}[action]
            self.db.execute(
                "UPDATE service_schedules SET state=?,revision=revision+1,blocked=1 WHERE id=?",
                (state, key),
            )
        return {"id": key, "action": action}

    def tick(self, interrupted=False):
        now = self.clock()
        for row in self.db.execute(
            "SELECT * FROM service_schedules WHERE state='active' AND due<=?", (now,)
        ).fetchall():
            key = row["id"]
            if self.db.execute(
                "SELECT 1 FROM service_runs WHERE schedule=? AND state NOT IN ('completed','cancelled','failed')",
                (key,),
            ).fetchone():
                self.db.execute("UPDATE service_schedules SET blocked=1 WHERE id=?", (key,))
                continue
            spec = json.loads(row["spec"])
            with self.delivery(spec["request"]["project"], key, "schedule"):
                self.verify_target(spec)
                slots, nxt = occurrences(
                    spec["rule"], row["due"], now, interrupted=interrupted or row["blocked"]
                )
                for stamp in slots:
                    run = "slot:" + digest([key, stamp])
                    if self.db.execute(
                        "INSERT OR IGNORE INTO service_slots VALUES(?,?,?)", (key, stamp, run)
                    ).rowcount:
                        self.enqueue(spec["request"], schedule=key, internal=run)
                self.db.execute(
                    "UPDATE service_schedules SET due=?,blocked=0 WHERE id=?", (nxt, key)
                )
