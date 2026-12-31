"""Local activity records. A CLI invocation is one transaction."""

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime

from . import migration
from .execution import VersionRef
from .organization import Organization

FINAL = ("completed", "failed", "cancelled")
STATES = ("pending", "running", "approval", "unknown", *FINAL)

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY, project TEXT NOT NULL REFERENCES projects,
    agent TEXT NOT NULL, external_id TEXT,
    opened_at TEXT NOT NULL, closed_at TEXT
);
CREATE TABLE IF NOT EXISTS acp_runs (
    session INTEGER PRIMARY KEY REFERENCES sessions,
    deployment TEXT NOT NULL, runtime TEXT NOT NULL, revision TEXT NOT NULL,
    stop_reason TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, project TEXT NOT NULL REFERENCES projects,
    parent INTEGER REFERENCES jobs, title TEXT NOT NULL,
    state TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS acp_turns (
    session INTEGER PRIMARY KEY REFERENCES acp_runs(session),
    job INTEGER NOT NULL UNIQUE REFERENCES jobs,
    source INTEGER REFERENCES sessions, root INTEGER NOT NULL REFERENCES sessions,
    workspace TEXT NOT NULL, mode TEXT NOT NULL, usage TEXT
);
CREATE INDEX IF NOT EXISTS turns_by_root ON acp_turns(root);
CREATE TABLE IF NOT EXISTS job_sessions (
    job INTEGER REFERENCES jobs, session INTEGER REFERENCES sessions,
    PRIMARY KEY (job, session)
);
CREATE TABLE IF NOT EXISTS workflow_runs (
    job INTEGER PRIMARY KEY REFERENCES jobs,
    workflow TEXT NOT NULL, team TEXT NOT NULL, proposer TEXT NOT NULL,
    approver TEXT NOT NULL, approver_agent TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quality_runs (
    id INTEGER PRIMARY KEY, team TEXT NOT NULL, revision TEXT NOT NULL,
    inputs TEXT NOT NULL, started_at TEXT NOT NULL, planned INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS policies (
    job INTEGER PRIMARY KEY REFERENCES jobs, policy TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS votes (
    job INTEGER REFERENCES jobs, role TEXT, agent TEXT NOT NULL, accepted INTEGER NOT NULL,
    reason TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY (job,role)
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY, job INTEGER NOT NULL REFERENCES jobs, operation TEXT NOT NULL,
    target TEXT NOT NULL, state TEXT NOT NULL, requested_at TEXT NOT NULL, resolved_at TEXT,
    expires_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS active_approval ON approvals(job,operation,target)
    WHERE state IN ('pending','approved');
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY, job INTEGER NOT NULL REFERENCES jobs,
    approval INTEGER REFERENCES approvals, role TEXT NOT NULL, agent TEXT NOT NULL,
    kind TEXT NOT NULL, reason TEXT NOT NULL, evidence TEXT NOT NULL,
    delegation TEXT, at TEXT NOT NULL, UNIQUE(approval,agent), UNIQUE(approval,role)
);
CREATE TABLE IF NOT EXISTS approval_uses (
    id TEXT PRIMARY KEY NOT NULL, approval INTEGER NOT NULL UNIQUE REFERENCES approvals,
    state TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, checked_by TEXT, evidence TEXT
);
CREATE TABLE IF NOT EXISTS trials (
    run INTEGER NOT NULL REFERENCES quality_runs, project TEXT PRIMARY KEY REFERENCES projects,
    variant TEXT NOT NULL, scenario TEXT NOT NULL, attempt INTEGER NOT NULL,
    passed INTEGER NOT NULL, seconds REAL NOT NULL, error TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, job INTEGER NOT NULL, session INTEGER NOT NULL,
    kind TEXT NOT NULL, state TEXT NOT NULL, note TEXT, artifact TEXT, at TEXT NOT NULL,
    FOREIGN KEY (job, session) REFERENCES job_sessions
);
CREATE INDEX IF NOT EXISTS events_by_job ON events(job);
CREATE INDEX IF NOT EXISTS events_by_session ON events(session);
CREATE INDEX IF NOT EXISTS jobs_by_parent ON jobs(parent);
"""


def now():
    return datetime.now(UTC).isoformat(timespec="microseconds")


@contextmanager
def connect(org: Organization):
    folder = org.base / ".agokit"
    folder.mkdir(exist_ok=True)
    with closing(sqlite3.connect(folder / "management.db")) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            migration.initialize(db, SCHEMA)
            yield Ledger(org, db)


@contextmanager
def read_only(org: Organization):
    path = org.base / ".agokit" / "management.db"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        yield Ledger(org, db)


class Ledger:
    def __init__(self, org: Organization, db: sqlite3.Connection):
        self.org = org
        self.db = db
        self.version = db.execute("PRAGMA user_version").fetchone()[0]

    def rows(self, sql, *args):
        return [dict(r) for r in self.db.execute(sql, args)]

    def status(self):
        return {
            "organization": self.org.name,
            "root": str(self.org.base),
            "secretary": self.org.secretary,
            "agents": self.org.agents,
            "projects": len(self.projects()),
            "open_sessions": self.db.execute(
                "SELECT COUNT(*) FROM sessions WHERE closed_at IS NULL"
            ).fetchone()[0],
            "jobs": dict(self.db.execute("SELECT state, COUNT(*) FROM jobs GROUP BY state")),
        }

    def projects(self):
        return self.rows("SELECT * FROM projects ORDER BY id")

    def create_project(self, project):
        path = self.org.workspace(project)
        if (
            path.exists()
            or self.db.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone()
        ):
            raise ValueError(f"案件またはワークスペースが既に存在します: {project}")
        self.db.execute("INSERT INTO projects VALUES (?,?)", (project, now()))
        path.mkdir(parents=True)
        return {"project": project, "workspace": str(path)}

    def sessions(self, project=None):
        return self.rows(
            """SELECT s.*, a.deployment, a.runtime, a.revision, a.stop_reason,
                      t.job,t.mode,t.root,t.source,t.workspace,
                      COALESCE(s.closed_at, MAX(e.at), s.opened_at) AS last_activity
               FROM sessions s LEFT JOIN acp_runs a ON a.session=s.id
               LEFT JOIN acp_turns t ON t.session=s.id
               LEFT JOIN events e ON e.session=s.id
               WHERE (? IS NULL OR s.project=?) GROUP BY s.id ORDER BY s.id""",
            project,
            project,
        )

    def open_session(self, project, agent=None, external_id=None):
        agent = agent or self.org.secretary
        if agent not in self.org.agents:
            raise ValueError(f"未登録のエージェントです: {agent}")
        path = self.org.workspace(project)
        if not self.db.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone():
            raise ValueError(f"未登録の案件です: {project}")
        if not path.is_dir():
            raise ValueError(f"作業場所がありません: {path}")
        cursor = self.db.execute(
            "INSERT INTO sessions(project,agent,external_id,opened_at) VALUES (?,?,?,?)",
            (project, agent, external_id, now()),
        )
        return {"id": cursor.lastrowid, "agent": agent, "project": project, "workspace": str(path)}

    def _active(self, session):
        row = self.db.execute("SELECT * FROM sessions WHERE id=?", (session,)).fetchone()
        if row is None or row["closed_at"] is not None:
            raise ValueError(f"セッション {session} は存在しないか終了済みです。")
        return row

    def close_session(self, session):
        self._active(session)
        if self.db.execute(
            "SELECT 1 FROM acp_runs WHERE session=? AND stop_reason IS NULL", (session,)
        ).fetchone():
            raise ValueError("ACP で実行中のセッションです。")
        at = now()
        self.db.execute("UPDATE sessions SET closed_at=? WHERE id=?", (at, session))
        return {"id": session, "closed_at": at}

    def begin_acp(self, project, deployment, task, parent, *, route=None):
        session = self.open_session(project, deployment.agent)
        sid = session["id"]
        self.db.execute(
            "INSERT INTO acp_runs(session,deployment,runtime,revision) VALUES (?,?,?,?)",
            (sid, deployment.name, deployment.runtime, deployment.summary()["revision"]),
        )
        ref = VersionRef("deployment", deployment.name, deployment.summary()["revision"])
        job = self.create_job(
            task,
            sid,
            parent,
            refs=(ref, *route.refs(self)) if route else (ref,),
            tasks=(route.task,) if route else (),
        )
        self.update_job(job["id"], sid, "running")
        return sid, job["id"]

    def bind_acp(self, session, external_id):
        self.db.execute("UPDATE sessions SET external_id=? WHERE id=?", (external_id, session))

    def activity(self, job, session, kind):
        # An activity notification is not itself a workflow state transition.
        state = self._job(job)["state"]
        if state not in FINAL:
            self._record(job, session, "acp", state, note=kind)

    def end_acp(self, job, session, reason, state):
        self.db.execute("UPDATE acp_runs SET stop_reason=? WHERE session=?", (reason, session))
        if self._job(job)["state"] not in (*FINAL, "unknown"):
            self.update_job(job, session, state, note=reason)
        self.close_session(session)
        return self._job(job)

    def jobs(self, project=None, state=None):
        rows = self.rows(
            """SELECT j.*, GROUP_CONCAT(DISTINCT s.agent) AS agents
               FROM jobs j JOIN job_sessions js ON j.id=js.job JOIN sessions s ON js.session=s.id
               WHERE (? IS NULL OR j.project=?) AND (? IS NULL OR j.state=?)
               GROUP BY j.id ORDER BY j.id""",
            project,
            project,
            None if state == "waiting" else state,
            None if state == "waiting" else state,
        )
        for row in rows:
            if row["state"] in ("approval", "waiting"):
                row["reasons"] = self.reasons(row["id"], row.get("current_attempt", 1))
        if state == "waiting":
            return [r for r in rows if r["state"] in ("waiting", "approval")]
        return rows

    def reasons(self, job, attempt):
        if not self.version:
            return ["approval"]
        return [
            r[0]
            for r in self.db.execute(
                """SELECT DISTINCT reason FROM waits WHERE job=? AND attempt=?
               AND required AND resolved_at IS NULL ORDER BY reason""",
                (job, attempt),
            )
        ]

    def _job(self, job):
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        if row is None:
            raise ValueError(f"ジョブ {job} は存在しません。")
        return dict(row)

    def execution_result(self, row):
        """Project the current attempt only. Votes and diagnostic logs are not execution."""
        if not self.version:
            return "unknown"
        event = self.db.execute(
            """SELECT kind,state,reasons FROM events WHERE job=? AND attempt=?
               AND (kind IN ('workflow_error','workflow_unknown')
                    OR (kind IN ('updated','reconciliation') AND
                    (state IN ('completed','failed','unknown','cancelled') OR
                    (state='waiting' AND EXISTS(SELECT 1 FROM json_each(reasons) WHERE value='approval')))))
               ORDER BY id DESC LIMIT 1""",
            (row["id"], row["current_attempt"]),
        ).fetchone()
        if not event:
            return (
                row["state"]
                if row["state"] not in ("approval", "completed", "failed")
                else "unknown"
            )
        if event["kind"] == "workflow_error":
            return "failed"
        return "completed" if event["state"] == "waiting" else event["state"]

    def show_job(self, job, *, detail=False):
        from .diagnostics import lookup
        from .progress import report

        result = self._job(job)
        result.update(lookup(self, job=job, detail=detail))
        turn = self.db.execute("SELECT usage FROM acp_turns WHERE job=?", (job,)).fetchone()
        if turn:
            result["work_result"] = json.loads(turn[0] or "{}").get("work_result", "unknown")
        progress = report(self, job)
        if progress is not None:
            result["progress"] = progress
        if self.version:
            result["attempts"] = self.rows(
                "SELECT * FROM attempts WHERE job=? ORDER BY attempt", job
            )
            for item in result["attempts"]:
                for key in ("counters", "call_path"):
                    item[key] = json.loads(item[key])
            result["waits"] = self.rows("SELECT * FROM waits WHERE job=? ORDER BY id", job)
            result["reasons"] = self.reasons(job, result["current_attempt"])
        flow = self.workflow_owner(job)
        if flow:
            from .coordination import decision_guidance, policy

            result["execution_result"] = self.execution_result(result)

            if self.version and (result["state"] == "approval" or self.awaiting_children(result)):
                result["decision_guidance"] = decision_guidance(self, result)
            result["workflow"] = dict(flow)
            result["decision_policy"] = policy(self, job, flow)
            result["approvals"] = self.rows("SELECT * FROM approvals WHERE job=? ORDER BY id", job)
            result["decisions"] = self.rows("SELECT * FROM decisions WHERE job=? ORDER BY id", job)
            result["uses"] = self.rows(
                """SELECT u.* FROM approval_uses u JOIN approvals a ON u.approval=a.id
                   WHERE a.job=? ORDER BY u.started_at""",
                job,
            )
            # Keep pre-upgrade ballots readable without promoting them to new authorizations.
            result["votes"] = self.rows("SELECT * FROM votes WHERE job=? ORDER BY at", job)
            result["votes"] += self.rows(
                """SELECT d.job,role,agent,kind='accept' AS accepted,reason,at
                   FROM decisions d JOIN approvals a ON d.approval=a.id
                   WHERE d.job=? AND a.operation='workflow.decide' ORDER BY d.id""",
                job,
            )
        result["children"] = [
            r[0] for r in self.db.execute("SELECT id FROM jobs WHERE parent=? ORDER BY id", (job,))
        ]
        result["events"] = self.rows(
            """SELECT e.*, s.agent FROM events e LEFT JOIN sessions s ON e.session=s.id
               WHERE job=? ORDER BY e.id""",
            job,
        )
        return result

    def _check_job(self, job, project):
        row = self._job(job)
        if row["project"] != project:
            raise ValueError("別案件のジョブには関連付けできません。")
        if row["state"] in FINAL:
            raise ValueError(f"ジョブ {job} は終了済みです。")
        return row

    def _record(
        self, job, session, kind, state, note=None, artifact=None, *, actor=None, cause=None
    ):
        from .jobs import JobManager

        return JobManager(self).record(
            job, session, kind, state, note, artifact, actor=actor, cause=cause
        )

    def create_job(self, title, session, parent=None, *, refs=(), workflow=False, tasks=()):
        from .history import VersionManager
        from .intake import gate

        gate(self)
        if tasks:
            from .planning import OrganizationManager

            manager = OrganizationManager(self, None)
            tasks = tuple(tasks)
            if any(not manager.confirmation(ref) for ref in tasks):
                raise ValueError("未確認の業務タスクがあります。")
        active = self._active(session)
        project = active["project"]
        if not title.strip():
            raise ValueError("ジョブ名を指定してください。")
        owner = self._check_job(parent, project) if parent is not None else None
        at = now()
        cursor = self.db.execute(
            """INSERT INTO jobs(project,parent,title,state,created_at,updated_at)
               VALUES (?,?,?,'pending',?,?)""",
            (project, parent, title.strip(), at, at),
        )
        job = cursor.lastrowid
        self.db.execute(
            "UPDATE jobs SET root=?, parent_attempt=? WHERE id=?",
            (owner["root"] if owner else job, owner["current_attempt"] if owner else None, job),
        )
        request = f"workflow-{job}" if workflow else f"job-{job}-1"
        self.db.execute(
            """INSERT INTO attempts(job,attempt,request_id,agent,state,created_at)
               VALUES (?,1,?,?,'pending',?)""",
            (job, request, active["agent"], at),
        )
        if not workflow:
            VersionManager(self).capture_snapshot(job, 1, refs)
        self.db.execute("INSERT INTO job_sessions(job,session) VALUES (?,?)", (job, session))
        for ref in tasks:
            manager.link(ref, "used", VersionRef("job", str(job), "1"))
        return self._record(job, session, "created", "pending")

    def attach(self, job, session):
        row = self._check_job(job, self._active(session)["project"])
        if self.db.execute(
            "SELECT 1 FROM job_sessions WHERE job=? AND session=? AND attempt<>?",
            (job, session, row["current_attempt"]),
        ).fetchone():
            raise ValueError("旧試行のセッションです。")
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO job_sessions(job,session,attempt) VALUES (?,?,?)",
            (job, session, row["current_attempt"]),
        )
        if cursor.rowcount == 0:
            return row
        return self._record(job, session, "attached", row["state"])

    def workflow_owner(self, job):
        return self.db.execute(
            """SELECT w.* FROM workflow_runs w JOIN jobs j ON w.job IN (j.id, j.parent)
            WHERE j.id=? ORDER BY w.job DESC LIMIT 1""",
            (job,),
        ).fetchone()

    def awaiting_children(self, row):
        return (
            row["state"] == "waiting"
            and self.version
            and self.db.execute(
                """SELECT 1 FROM waits WHERE job=? AND attempt=? AND reason='child'
               AND target='workflow:children' AND resolved_at IS NULL""",
                (row["id"], row["current_attempt"]),
            ).fetchone()
            is not None
        )

    def open_children(self, job):
        return self.db.execute(
            """SELECT id,state,current_attempt FROM jobs WHERE parent=? AND parent_attempt=(
               SELECT current_attempt FROM jobs WHERE id=?) AND state NOT IN (?,?,?) ORDER BY id""",
            (job, job, *FINAL),
        )

    def has_open_children(self, job):
        return self.open_children(job).fetchone() is not None

    def has_required_wait(self, job, attempt):
        return (
            self.db.execute(
                """SELECT 1 FROM waits WHERE job=? AND attempt=? AND required
               AND resolved_at IS NULL AND target<>'workflow'""",
                (job, attempt),
            ).fetchone()
            is not None
        )

    def update_job(self, job, session, state, note=None, artifact=None, *, decision=False):
        row = self._check_job(job, self._active(session)["project"])
        if state == "running":
            from .intake import gate

            gate(self)
        if row["state"] in ("waiting", "suspended", "unknown") and not decision:
            raise ValueError("待機条件の解消・再開・照合が必要です。")
        if row["state"] == "approval" and state not in FINAL and state != "approval":
            raise ValueError("承認待ちの結果を確定してください。")
        if row["state"] == "approval" and self.has_required_wait(job, row["current_attempt"]):
            raise ValueError("すべての必須条件の解消が必要です。")
        if row["state"] in ("approval", "unknown") and self.workflow_owner(job) and not decision:
            raise ValueError("ワークフローの判定には workflow decide を使ってください。")
        if state not in STATES:
            raise ValueError(f"無効な状態です: {state}")
        if not self.db.execute(
            "SELECT 1 FROM job_sessions WHERE job=? AND session=? AND attempt=?",
            (job, session, row["current_attempt"]),
        ).fetchone():
            raise ValueError("先に job attach でセッションを関連付けてください。")
        if state in FINAL and self.has_open_children(job):
            raise ValueError("未終了の子ジョブがあります。先に子ジョブを確認してください。")
        return self._record(
            job, session, "decision" if decision else "updated", state, note, artifact
        )

    def save_job_state(self, row, state, reasons, at):
        """Persist the attempt and its CLI projection within the caller's transaction."""
        job, number = row["id"], row["current_attempt"]
        # Preserve the original jobs.state projection for SQL and CLI consumers.
        display = "approval" if state == "waiting" and reasons == ["approval"] else state
        updated = self.db.execute(
            """UPDATE jobs SET state=?, updated_at=?, revision=revision+1
               WHERE id=? AND current_attempt=? AND revision=?""",
            (display, at, job, number, row["revision"]),
        )
        if updated.rowcount != 1:
            raise ValueError("別の更新が先に確定しました。")
        self.db.execute(
            "UPDATE attempts SET state=? WHERE job=? AND attempt=?", (state, job, number)
        )
