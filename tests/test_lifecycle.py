import socket
from pathlib import Path
from unittest.mock import patch

from test_cli import OrganizationCase

from agokit.execution import OnHold
from agokit.intake import activity
from agokit.ledger import connect, now
from agokit.organization import Organization
from examples.add_echo import add_echo


class LifecycleTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.plan = self.run_cli("setup")
        self.key = self.plan["candidate"]

    def apply(self):
        self.run_cli("deployment", "test", "checker-local", "--connect", "--candidate", self.key)
        self.assertEqual(self.run_cli("setup", "--apply", self.key)["activated"], ["checker-local"])
        self.run_cli("start")
        self.run_cli("project", "create", "demo")

    def test_duplicate_admission(self):
        self.apply()
        org = Organization.load(self.root)
        with activity(org, "ask", ["work"], token="one"):
            for token, reason in (("one", "操作 ID"), ("two", "同じ処理"), (None, "同じ処理")):
                with (
                    self.assertRaisesRegex(OnHold, reason),
                    activity(org, "ask", ["work"], token=token),
                ):
                    self.fail("duplicate accepted")
        with activity(org, "ask", ["work"], token="two"):
            pass

    def test_daily(self):
        self.apply()
        task = ("ask", "checker-local", "review", "--project", "demo", "--command-id", "task-one")
        reply = self.run_cli(*task)
        self.assertIn("review", reply["response"])
        self.assertIn("操作 ID", self.run_cli(*task, error=True))
        self.assertTrue(
            self.run_cli("tool", "run", "checker-local", "python-version", "--project", "demo")[
                "ok"
            ]
        )
        workflow = ("workflow", "run", "request", "work", "--team", "demo", "--project", "demo")
        self.assertEqual(self.run_cli(*workflow)["state"], "approval")
        closed = self.run_cli("stop")
        self.assertEqual(closed["state"], "closed")
        self.assertFalse(closed["pending"]["calls"])
        with patch("subprocess.run") as spawn:
            for cmd in [
                task,
                workflow,
                ("project", "create", "other"),
                ("tool", "run", "checker-local", "python-version", "--project", "demo"),
                ("quality", "run", "demo"),
            ]:
                self.assertIn("受付", self.run_cli(*cmd, error=True))
            self.assertEqual(self.run_cli("start")["generation"], 2)
            spawn.assert_not_called()
        self.assertEqual(self.run_cli("status")["pending"], closed["pending"])

    def test_restart(self):
        self.apply()
        self.run_cli("workflow", "run", "request", "work", "--team", "demo", "--project", "demo")
        before = self.run_cli("status")
        Path("workflows/draft.py").write_text("async def run(ctx, task): return task")
        cmd = ("restart", "--generation", "1", "--command-id", "restart-1")
        after = self.run_cli(*cmd)
        self.assertEqual(after["generation"], 2)
        self.assertEqual(after["config"], before["config"])
        self.assertEqual(after["pending"]["jobs"], before["pending"]["jobs"])
        self.assertEqual(after["service"]["state"], "ready")
        self.assertNotEqual(after["service"]["pid"], before["service"]["pid"])
        self.assertEqual(self.run_cli(*cmd)["generation"], 2)
        self.assertIn("世代", self.run_cli("restart", "--generation", "1", error=True))
        with activity(Organization.load(self.root), "ask", ["busy"]):
            self.assertIn("実行中", self.run_cli("restart", error=True))
        self.assertEqual(self.run_cli("status")["generation"], 2)
        self.run_cli("stop")
        self.assertIn("停止", self.run_cli("restart", error=True))

    def test_manual_job_finishes_during_stop(self):
        self.apply()
        sid = str(self.run_cli("session", "open", "demo")["id"])
        job = str(self.run_cli("job", "create", "manual", "--session", sid)["id"])
        self.run_cli("job", "update", job, "running", "--session", sid)
        self.assertEqual(self.run_cli("stop", exit_code=2)["state"], "closing")
        self.run_cli("job", "update", job, "completed", "--session", sid)
        self.assertEqual(self.run_cli("status")["state"], "closed")

    def test_probe_disconnect_no_resend(self):
        async def lost(target, mode, mark_prompt):
            mark_prompt()
            raise TimeoutError

        args = (
            "deployment",
            "test",
            "checker-local",
            "--candidate",
            self.key,
            "--prompt",
            "--test-id",
        )
        with patch("agokit.probes.probe", side_effect=lost) as probe:
            for _ in range(2):
                self.assertEqual(self.run_cli(*args, "probe", exit_code=1)["state"], "unknown")
            self.run_cli(*args, "different", error=True)
            self.assertEqual(probe.call_count, 1)
        self.run_cli(
            "reconcile", "probe", "--test", "--outcome", "failed", "--evidence", "confirmed"
        )
        self.apply()

    def test_inflight(self):
        self.apply()
        org = Organization.load(self.root)
        with activity(org, "tool", ["job"]):
            result = self.run_cli("stop", exit_code=2)
            self.assertEqual(result["state"], "closing")
            self.assertIn("終了処理", self.run_cli("start", error=True))
        self.assertEqual(self.run_cli("status")["state"], "closed")

    def test_crash(self):
        self.apply()
        with connect(Organization.load(self.root)) as db:
            db.db.execute(
                """INSERT INTO operation_calls(id,generation,kind,state,owner,pid,started)
                VALUES ('retired',1,'ask','sending',?,1,?)""",
                (socket.gethostname(), now()),
            )
        result = self.run_cli("stop")
        self.assertEqual(result["pending"]["calls"][0]["state"], "unknown")
        self.run_cli("reconcile", "retired", "--evidence", "logs", "--outcome", "failed")
        self.assertFalse(self.run_cli("status")["pending"]["calls"])

    def test_unverified(self):
        applied = self.run_cli("setup", "--apply", self.key)
        self.assertEqual(applied["unavailable"], ["checker-local"])
        self.run_cli("start")
        self.run_cli("project", "create", "demo")
        self.assertIn(
            "配置試験",
            self.run_cli("ask", "checker-local", "work", "--project", "demo", error=True),
        )

    def test_reconfigure(self):
        self.apply()
        self.run_cli("agent", "add", "new-agent", "--instructions", "test")
        self.assertNotIn("new-agent", self.run_cli("status")["agents"])
        old = self.run_cli("setup")
        self.assertIn("終了", self.run_cli("setup", "--apply", old["candidate"], error=True))
        self.run_cli("stop")
        self.assertIn("変わ", self.run_cli("setup", "--apply", old["candidate"], error=True))
        new = self.run_cli("setup")
        self.run_cli("setup", "--apply", new["candidate"])
        self.assertIn("new-agent", self.run_cli("status")["agents"])
        org = Organization.load(self.root)
        (org.root / "agents/new-agent.md").write_bytes(
            Path("agents/checker.md").read_bytes() + b"changed"
        )
        self.run_cli("start", error=True)
