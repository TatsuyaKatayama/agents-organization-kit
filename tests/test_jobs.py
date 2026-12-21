import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from test_cli import OrganizationCase

from agokit.execution import OnHold, VersionRef
from agokit.history import StatusManager, VersionManager
from agokit.jobs import JobManager
from agokit.ledger import SCHEMA, connect, read_only
from agokit.organization import Organization, initialize
from examples.add_echo import add_echo


class JobTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        self.org = Organization.load(self.root)
        self.v1 = VersionRef("input", "case", "1")
        self.v2 = VersionRef("input", "case", "2")
        with connect(self.org) as db:
            db.create_project("test")
            self.sid = db.open_session("test")["id"]
            db.create_job("private title", self.sid, refs=(self.v1,))

    def change(self, action, key, *, job=1, **kwargs):
        with connect(self.org) as db:
            row = db._job(job)
            kwargs.setdefault("attempt", row["current_attempt"])
            kwargs.setdefault("revision", row["revision"])
            return JobManager(db).transition(
                job, command_id=key, action=action, actor="secretary", **kwargs
            )

    def test_multiple_waits_replay_and_stale_revision(self):
        first = self.change("wait", "a", reason="resource", target="gpu")
        self.assertEqual(
            self.change("wait", "a", reason="resource", target="gpu", revision=1), first
        )
        with self.assertRaises(ValueError):
            self.change("wait", "a", reason="child", target="gpu")
        self.change("wait", "b", reason="approval", target="review")
        params = {"reason": "resource", "target": "gpu", "outcome": "met", "request_id": "job-1-1"}
        with self.assertRaises(ValueError):
            self.change("resolve", "c", revision=first["revision"], **params)
        self.assertEqual(self.change("resolve", "c", **params)["state"], "approval")
        params.update(reason="approval", target="review")
        self.assertEqual(self.change("resolve", "d", **params)["state"], "pending")
        job = self.run_cli("job", "show", "1")
        self.assertEqual(len(job["events"]), 5)
        self.assertTrue(all(w["resolved_at"] for w in job["waits"]))

    def test_budget_survives_wait_and_explicit_pause(self):
        self.change(
            "wait",
            "a",
            reason="user_input",
            target="u",
            checkpoint="review",
            counters={"rounds": 3},
            remaining_ms=2500,
        )
        self.change("suspend", "b")
        args = {"reason": "user_input", "target": "u", "outcome": "met", "request_id": "job-1-1"}
        self.assertEqual(self.change("resolve", "c", **args)["state"], "suspended")
        self.assertEqual(self.change("resume", "d")["state"], "pending")
        with self.assertRaises(ValueError):
            self.change("suspend", "e", remaining_ms=3000)
        with self.assertRaises(ValueError):
            self.change("suspend", "e", counters={"rounds": 1})
        attempt = self.run_cli("job", "show", "1")["attempts"][0]
        self.assertEqual(
            (attempt["checkpoint"], attempt["remaining_ms"], attempt["counters"]),
            ("review", 2500, {"rounds": 3}),
        )

    def test_retry_keeps_history_and_rejects_old_notifications(self):
        with connect(self.org) as db:
            db.create_job("child", self.sid, 1)
            db.update_job(2, self.sid, "completed")
            db.update_job(1, self.sid, "completed")
        self.change("retry", "next", refs=(self.v2,))
        with connect(self.org) as db:
            with self.assertRaises(ValueError):
                db.update_job(1, self.sid, "running")
            with self.assertRaises(ValueError):
                db.attach(1, self.sid)
            sid = db.open_session("test")["id"]
            db.attach(1, sid)
            db.update_job(1, sid, "running")
            db.create_job("child-2", sid, 1)
            self.assertEqual(db._job(3)["parent_attempt"], 2)
            version = VersionManager(db)
            self.assertEqual(version.get_snapshot(1, 1, [self.v2])["diff"][0]["fixed"], "1")
            self.assertEqual(version.get_snapshot(1, 2)["refs"][0]["version"], "2")
            self.assertEqual(version.invalidate(self.v1, "old", "secretary"), [(1, 1)])
        self.change("wait", "a", reason="response", target="worker")
        with self.assertRaises(ValueError):
            self.change(
                "resolve",
                "b",
                request_id="job-1-1",
                reason="response",
                target="worker",
                outcome="met",
            )
        with self.assertRaises(ValueError):
            self.change("retry", "late", job=2)
        view = self.run_cli("status", "--snapshot")
        self.assertEqual(view["jobs"][0]["children"], {"pending": 1})
        self.assertEqual(view["jobs"][0]["stop_requested"], 0)

    def test_invalidate_stops_active_version_only(self):
        with connect(self.org) as db:
            db.update_job(1, self.sid, "running")
            VersionManager(db).invalidate(self.v1, "incompatible", "secretary")
        with self.assertRaises(ValueError), connect(self.org) as db:
            db.update_job(1, self.sid, "completed")
        self.assertTrue(self.run_cli("job", "show", "1")["attempts"][0]["stop_requested"])
        self.change("suspend", "pause", stopped=True)
        with self.assertRaises(ValueError):
            self.change("resume", "start")
        with self.assertRaises(ValueError):
            self.change("retry", "bad")
        self.assertEqual(self.change("retry", "ok", refs=(self.v2,))["current_attempt"], 2)

    def test_child_failure_and_unsatisfied_dependencies(self):
        with connect(self.org) as db:
            db.create_job("child", self.sid, 1)
        self.change("wait", "wait", job=2, reason="dependency", target="input")
        self.assertEqual(
            self.change(
                "resolve",
                "resolve",
                job=2,
                reason="dependency",
                target="input",
                request_id="job-2-1",
                outcome="impossible",
            )["state"],
            "failed",
        )
        self.assertEqual(self.run_cli("job", "show", "1")["events"][-1]["kind"], "child_failed")

    def test_cursor_filters_and_advances_past_hidden_jobs(self):
        def view(db):
            return StatusManager(db, viewer="viewer", permission_version="1", job_ids=[1])

        with read_only(self.org) as db:
            first = view(db).get_status()
            with self.assertRaises(sqlite3.OperationalError):
                db.db.execute("UPDATE jobs SET title='no'")
        with connect(self.org) as db:
            db.create_job("hidden", self.sid, 1)
            db.update_job(1, self.sid, "running", note="secret content")
        with read_only(self.org) as db:
            status = view(db)
            page = status.get_events_since(first["cursor"], limit=1)
            self.assertEqual(page["events"], [])
            self.assertTrue(page["has_more"])
            last = status.get_events_since(page["cursor"])
            self.assertEqual(last["cursor"], status.get_status()["cursor"])
            self.assertEqual(last["events"][0]["previous_state"], "pending")
            self.assertEqual(last["events"][0]["state"], "running")
            self.assertNotIn("secret content", json.dumps(last))
            self.assertNotIn("private title", json.dumps(first))
            self.assertEqual(status.get_status()["jobs"][0]["children"], {})
            restricted = StatusManager(db, viewer="viewer", permission_version="2", job_ids=[1])
            self.assertTrue(restricted.get_events_since(last["cursor"])["resync_required"])
            with patch("agokit.history.datetime") as clock:
                clock.now.return_value = datetime.now(UTC) + timedelta(days=91)
                self.assertTrue(status.get_events_since(first["cursor"])["resync_required"])
            self.assertEqual(len(db.show_job(1)["events"]), 2)

    def test_stop_requires_confirmation_before_new_attempt(self):
        with connect(self.org) as db:
            db.update_job(1, self.sid, "running")
        self.assertEqual(self.change("cancel", "stop")["state"], "unknown")
        with self.assertRaises(OnHold):
            self.change("retry", "retry")
        with self.assertRaises(ValueError):
            self.change("reconcile", "check", outcome="cancelled")
        self.change("reconcile", "check", outcome="cancelled", evidence="worker-log:2")
        self.assertEqual(self.change("retry", "retry")["current_attempt"], 2)

    def test_reconcile_only_matching_admission(self):
        with connect(self.org) as db:
            db.update_job(1, self.sid, "running")
            db.db.executemany(
                "INSERT INTO operation_calls(id,kind,state,job,attempt) VALUES(?,?,'unknown',1,?)",
                [("a", "ask", 1), ("b", "registry", 1), ("c", "ask", 2)],
            )
        self.change("cancel", "stop")
        for _ in range(2):
            self.change("reconcile", "check", outcome="failed", evidence="worker-log:2")
        with connect(self.org) as db:
            self.assertEqual(
                dict(db.db.execute("SELECT id,state FROM operation_calls")),
                {"a": "reconciled", "b": "unknown", "c": "unknown"},
            )
            self.assertEqual(len(db.rows("SELECT * FROM recoveries")), 1)

    def test_ambiguous_admissions_require_individual_evidence(self):
        with connect(self.org) as db:
            db.update_job(1, self.sid, "running")
            db.db.executemany(
                "INSERT INTO operation_calls(id,kind,state,job,attempt) VALUES(?,'ask','unknown',1,1)",
                [("a",), ("b",)],
            )
        self.change("cancel", "stop")
        self.change("reconcile", "check", outcome="failed", evidence="worker-log:2")
        with connect(self.org) as db:
            self.assertEqual(len(db.rows("SELECT * FROM operation_calls WHERE state='unknown'")), 2)

    def test_update_and_event_are_atomic(self):
        with self.assertRaises(sqlite3.IntegrityError), connect(self.org) as db:
            db._record(1, self.sid, "updated", "running", cause=999)
        with read_only(self.org) as db:
            job = db.show_job(1)
            self.assertEqual(job["state"], "pending")
            self.assertEqual(job["revision"], 1)
            self.assertEqual(len(job["events"]), 1)

    def test_read_during_writer_returns_a_consistent_snapshot(self):
        with connect(self.org) as writer:
            writer.update_job(1, self.sid, "running")
            with read_only(self.org) as db:
                old = StatusManager(db, viewer="owner", permission_version="1").get_status()
                self.assertEqual(old["jobs"][0]["state"], "pending")
        with read_only(self.org) as db:
            status = StatusManager(db, viewer="owner", permission_version="1")
            delta = status.get_events_since(old["cursor"])
            self.assertEqual([r["state"] for r in delta["events"]], ["running"])
            self.assertEqual(status.get_status()["cursor"], delta["cursor"])

    def test_cli_control_and_snapshot(self):
        before = self.run_cli("status", "--snapshot")
        self.run_cli(
            "job",
            "control",
            "1",
            "wait",
            "--attempt",
            "1",
            "--revision",
            "1",
            "--command-id",
            "a",
            "--reason",
            "user_input",
            "--target",
            "question",
        )
        delta = self.run_cli("status", "--since", before["cursor"])
        self.assertEqual(delta["events"][0]["state"], "waiting")
        self.assertEqual(
            self.run_cli("job", "list", "--state", "waiting")[0]["reasons"], ["user_input"]
        )
        self.assertEqual(self.run_cli("job", "snapshot", "1")["refs"][0]["version"], "1")

    def test_workflow_pins_config_and_input(self):
        add_echo(self.root)
        Path("workflows/local.py").write_text("async def run(ctx,task): return task")
        self.run_cli(
            "workflow", "run", "local", "private task", "--project", "test", "--team", "demo"
        )
        snapshot = self.run_cli("job", "snapshot", "2")
        self.assertEqual({r["kind"] for r in snapshot["refs"]}, {"workflow", "config", "input"})
        self.assertNotIn("private task", json.dumps(snapshot))
        job = self.run_cli("job", "show", "2")
        self.assertEqual(job["attempts"][0]["state"], "waiting")
        self.assertEqual(job["reasons"], ["approval"])
        Path("workflows/local.py").write_text("async def run(ctx,task): return 'new'")
        changed = self.run_cli("job", "snapshot", "2")
        self.assertEqual([item["kind"] for item in changed["diff"]], ["workflow"])
        self.assertEqual(changed["refs"], snapshot["refs"])
        self.assertEqual(changed["expired"], [])

    def test_migration_of_old_records_and_unconfirmed_use(self):
        root = self.root / "legacy"
        initialize(root)
        org = Organization.load(root)
        path = root / ".agokit" / "management.db"
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as old:
            old.executescript(SCHEMA)
            old.executescript("""
            INSERT INTO projects VALUES ('test','2026');
            INSERT INTO sessions VALUES (1,'test','secretary',NULL,'2026',NULL);
            INSERT INTO jobs VALUES (1,'test',NULL,'one','approval','2026','2026');
            INSERT INTO jobs VALUES (2,'test',1,'two','approval','2026','2026');
            INSERT INTO job_sessions VALUES (1,1),(2,1);
            INSERT INTO events VALUES (3,1,1,'created','pending',NULL,NULL,'2026');
            INSERT INTO events VALUES (4,1,1,'updated','approval',NULL,NULL,'2026');
            INSERT INTO approvals VALUES (1,2,'tool','hash','used','2026','2026',NULL);
            INSERT INTO approval_uses VALUES ('use',1,'unknown','2026',NULL,NULL,NULL);
            """)
        with read_only(org) as db:
            self.assertEqual(db.version, 0)
            self.assertEqual(db.status()["jobs"], {"approval": 2})
        for _ in range(2):
            with connect(org) as db:
                self.assertEqual(db._job(2)["root"], 1)
                self.assertEqual(db._job(2)["state"], "unknown")
                self.assertEqual(db.reasons(1, 1), ["approval"])
                self.assertEqual(db.show_job(1)["events"][-1]["attempt"], 1)
                self.assertFalse(VersionManager(db).get_snapshot(1, 1)["verified"])
                self.assertEqual(db.db.execute("PRAGMA foreign_key_check").fetchall(), [])
