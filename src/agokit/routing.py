"""Versioned YAML routing for trusted Python workflow hosts."""

import hashlib
import json
import sqlite3
from uuid import uuid4

from .execution import OnHold
from .route_definition import validate


class RouteEngine:
    """Use a dedicated SQLite file per organisation. The host authenticates actors."""

    def __init__(self, path, roles, check):
        self.db = sqlite3.connect(path, isolation_level="IMMEDIATE")
        self.db.row_factory = sqlite3.Row
        self.roles = set(roles)
        self.check = check
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS versions(
            name TEXT, version TEXT, source TEXT, digest TEXT, approval TEXT,
            active INTEGER DEFAULT 1, PRIMARY KEY(name,version));
        CREATE TABLE IF NOT EXISTS runs(
            id TEXT PRIMARY KEY, name TEXT, version TEXT, step TEXT, attempt INTEGER);
        CREATE TABLE IF NOT EXISTS deliveries(run TEXT,attempt INTEGER,view TEXT,PRIMARY KEY(run,attempt));
        CREATE TABLE IF NOT EXISTS events(
            run TEXT, attempt INTEGER, payload TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(run,attempt));
        CREATE TABLE IF NOT EXISTS reviews(
            id TEXT PRIMARY KEY, name TEXT, version TEXT, topic TEXT, trigger TEXT UNIQUE,
            scope TEXT, state TEXT, proposal TEXT, candidate TEXT, decision TEXT);
        """)

    def close(self):
        self.db.close()

    def require(self, actor, operation, *scope):
        if self.check(actor, operation, *scope) is not True:
            raise PermissionError(operation)

    def publish(self, source, actor, tested_digest, approval, review=None):
        spec = validate(source, self.roles)
        name, version = spec["name"], spec["version"]
        digest = hashlib.sha256(source.encode()).hexdigest()
        if tested_digest != digest or not approval:
            raise OnHold("試験済み版と承認を確認してください")
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            self.require(actor, "publish", name, digest, approval)
            prior = db.execute(
                "SELECT version FROM versions WHERE name=? ORDER BY rowid DESC LIMIT 1", (name,)
            ).fetchone()
            if prior:
                updated = db.execute(
                    """UPDATE reviews SET state='applied'
                    WHERE id=? AND name=? AND version=? AND state='approved' AND candidate=?""",
                    (review, name, prior[0], digest),
                )
                if not updated.rowcount:
                    raise OnHold("現行版に対する改訂承認が必要です")
            db.execute(
                "INSERT INTO versions VALUES(?,?,?,?,?,1)",
                (name, version, source, digest, approval),
            )

    def start(self, name, job, actor):
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM versions WHERE name=? ORDER BY rowid DESC LIMIT 1", (name,)
            ).fetchone()
            if not row or not row["active"]:
                raise OnHold("公開版なし")
            self.require(actor, "start", name, row["version"], job)
            if (
                not isinstance(job, str)
                or not job.strip()
                or db.execute("SELECT 1 FROM runs WHERE id=?", (job,)).fetchone()
            ):
                raise OnHold("業務IDが空または使用済みです")
            spec = validate(row["source"], self.roles)
            db.execute(
                "INSERT INTO runs VALUES(?,?,?,?,1)", (job, name, row["version"], spec["start"])
            )
        return job

    def _current(self, job, actor):
        row = self.db.execute(
            "SELECT * FROM runs JOIN versions USING(name,version) WHERE id=?", (job,)
        ).fetchone()
        if not row or not row["active"] or row["step"] == "$end":
            raise OnHold("実行可能な工程なし")
        step = validate(row["source"], self.roles)["steps"][row["step"]]
        if actor != step["role"]:
            raise PermissionError(actor)
        self.require(actor, "read", job, row["step"])
        if "limit" in step:
            count = self.db.execute(
                "SELECT count(*) FROM events WHERE run=? AND json_type(payload,'$.choice') IS NOT NULL AND json_extract(payload,'$.request[2]')=?",
                (job, row["step"]),
            ).fetchone()[0]
            if count >= step["limit"]:
                raise OnHold("反復上限")
        return row, step

    def actions(self, job, actor):
        row, step = self._current(job, actor)
        visible = {k: v for k, v in step.items() if k != "policy"}
        if "contacts" in visible:
            visible["contacts"] = [
                role
                for role in visible["contacts"]
                if self.check(actor, "consult", job, role) is True
            ]
        return dict(
            visible,
            request=[job, row["version"], row["step"], row["attempt"]],
        )

    def decide(self, actor, request, choice, reason, evidence=None):
        job, version, current, attempt = request
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            row, step = self._current(job, actor)
            if (version, current, attempt) != (row["version"], row["step"], row["attempt"]):
                raise OnHold("古い判断要求")
            if not isinstance(reason, str) or not reason.strip() or choice not in step["choices"]:
                raise OnHold("判断値または理由が不正です")
            if "policy" in step:
                raise OnHold("生成済み手順から実行してください")
            kind = step["kind"]
            target = step["choices"][choice]
            if (step.get("inputs") or step.get("handoff") or kind != "work") and (
                not evidence or isinstance(evidence, str) and not evidence.strip()
            ):
                raise OnHold("証跡が必要です")
            self.require(actor, kind, job, version, current, attempt, choice, evidence, step)
            event = {
                "request": request,
                "actor": actor,
                "choice": choice,
                "reason": reason,
                "evidence": evidence,
                "target": target,
                "options": list(step["choices"]),
            }
            db.execute(
                "INSERT INTO events(run,attempt,payload) VALUES(?,?,?)",
                (job, attempt, json.dumps(event, ensure_ascii=False)),
            )
            db.execute("UPDATE runs SET step=?,attempt=attempt+1 WHERE id=?", (target, job))
            return target

    def history(self, job, actor):
        self.require(actor, "history", job)
        return [
            dict(json.loads(row["payload"]), at=row["at"])
            for row in self.db.execute("SELECT * FROM events WHERE run=? ORDER BY attempt", (job,))
        ]

    def open_review(self, actor, name, version, topic, scope, *, completed=None, due=None):
        if (completed is None) == (due is None) or scope not in {"team", "shared", "owner"}:
            raise ValueError("trigger or scope")
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            self.require(actor, "review", name, version, topic, scope)
            row = db.execute(
                "SELECT active FROM versions WHERE name=? AND version=?", (name, version)
            ).fetchone()
            if not row or not row[0]:
                raise OnHold("停止中または対象版なし")
            if completed is not None:
                if not db.execute(
                    "SELECT 1 FROM runs WHERE id=? AND name=? AND version=? AND step='$end'",
                    (completed, name, version),
                ).fetchone():
                    raise OnHold("未完了")
            else:
                self.require(actor, "due", name, version, due)
            trigger = json.dumps([name, version, completed, due, topic])
            old = db.execute(
                """SELECT id FROM reviews WHERE trigger=? OR
                (name=? AND version=? AND topic=? AND state IN ('open','proposed','approved'))""",
                (trigger, name, version, topic),
            ).fetchone()
            if old:
                return old[0]
            key = uuid4().hex
            db.execute(
                "INSERT INTO reviews VALUES(?,?,?,?,?,?,'open',NULL,NULL,NULL)",
                (key, name, version, topic, trigger, scope),
            )
            return key

    def propose(self, key, actor, source, reason):
        spec = validate(source, self.roles)
        digest = hashlib.sha256(source.encode()).hexdigest()
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            self.require(actor, "propose", key, digest)
            if (
                not reason
                or not db.execute(
                    """UPDATE reviews SET state='proposed',proposal=?,candidate=?
              WHERE id=? AND state IN ('open','returned') AND name=? AND version<>?""",
                    (
                        json.dumps([actor, reason, source]),
                        digest,
                        key,
                        spec["name"],
                        spec["version"],
                    ),
                ).rowcount
            ):
                raise OnHold("提案不可")

    def resolve(self, key, actor, result, reason):
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM reviews WHERE id=?", (key,)).fetchone()
            if (
                not row
                or not reason
                or not (
                    (row["state"] == "open" and result == "empty")
                    or (
                        row["state"] == "proposed"
                        and result in {"approved", "rejected", "returned"}
                    )
                )
            ):
                raise OnHold("決裁不可")
            self.require(actor, "resolve", dict(row), result)
            db.execute(
                "UPDATE reviews SET state=?,decision=? WHERE id=?",
                (result, json.dumps([actor, reason]), key),
            )

    def dispatch(self, job, actor, handler):
        """Claim once before calling external code. Reconcile uncertain sends via decide."""
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            view = self.actions(job, actor)
            request = list(view["request"])
            self.require(actor, "dispatch", view)
            if not db.execute(
                "INSERT OR IGNORE INTO deliveries VALUES(?,?,?)",
                (job, request[-1], json.dumps(view)),
            ).rowcount:
                raise OnHold("送信済みまたは結果不明。照合してください")
        result = handler(view)
        return self.decide(
            actor, request, result["choice"], result["reason"], result.get("evidence")
        )

    def confirm_unsent(self, actor, request, proof):
        """Only a verified negative delivery receipt may release a pending claim."""
        job, version, current, attempt = request
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            row, _step = self._current(job, actor)
            if not proof or (version, current, attempt) != (
                row["version"],
                row["step"],
                row["attempt"],
            ):
                raise OnHold("未送信の確認が必要です")
            self.require(actor, "unsent", request, proof)
            if not db.execute(
                "SELECT 1 FROM deliveries WHERE run=? AND attempt=?", (job, attempt)
            ).fetchone():
                raise OnHold("送信記録なし")
            event = {
                "request": request,
                "actor": actor,
                "reason": "unsent",
                "evidence": proof,
                "target": current,
            }
            db.execute(
                "INSERT INTO events(run,attempt,payload) VALUES(?,?,?)",
                (job, attempt, json.dumps(event)),
            )
            db.execute("UPDATE runs SET attempt=attempt+1 WHERE id=?", (job,))

    def suspend(self, name, version, actor, active=False):
        with self.db as db:
            self.require(actor, "activation", name, version, active)
            db.execute(
                "UPDATE versions SET active=? WHERE name=? AND version=?",
                (int(active), name, version),
            )
