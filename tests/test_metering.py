import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import yaml
from test_cli import OrganizationCase

from agokit.deployment import Deployment
from agokit.dispatch import ActivityClient
from agokit.metering import Meter
from agokit.organization import Organization
from examples.add_echo import add_echo


class MeterTests(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.org = Organization.load(self.root)
        self.run_cli("project", "create", "test")
        self.deploy = "checker-local"

    def stream(self, mode="stream"):
        cmd = [sys.executable, str(Path(__file__).with_name("session_agent.py").resolve()), mode]
        Path("runtimes/echo.yaml").write_text(
            yaml.safe_dump({"protocol": "acp", "transport": "stdio", "command": cmd}),
            encoding="utf8",
        )

    def configure(self, send=2000, receive=5):
        return self.run_cli(
            "budget",
            "configure",
            self.deploy,
            "--contract",
            "ac",
            "--send",
            str(send),
            "--receive",
            str(receive),
            "--reason",
            "test",
        )

    def limit(self, unit, flag, value):
        now = datetime.now(UTC)
        return self.run_cli(
            "budget",
            "limit",
            "ac",
            unit,
            "--start",
            (now - timedelta(days=1)).isoformat(),
            "--end",
            (now + timedelta(days=1)).isoformat(),
            flag,
            str(value),
            "--reason",
            "test",
        )

    def ask(self, error=False):
        return self.run_cli("ask", self.deploy, "確認", "--project", "test", error=error)

    def test_send_and_receive_boundaries(self):
        self.stream()
        n = len(Deployment.load(self.org, self.deploy).prompt("確認"))
        self.configure(n - 1)
        self.assertIn("送信上限", self.ask(True))
        self.assertEqual(self.run_cli("job", "list")[-1]["state"], "failed")
        self.configure(n)
        self.limit("characters", "--hard", n + 5)
        result = self.ask()
        self.assertEqual(result["response"], "先頭と末尾")
        self.assertEqual(result["usage"]["characters"]["received"], 5)
        self.assertEqual(self.run_cli("usage")["characters"], {"sent": n, "received": 5})
        self.assertIn("厳守上限", self.ask(True))
        self.assertEqual(self.run_cli("budget", "show")["limits"][0]["remaining"], "0")

    def test_overflow_quarantine(self):
        self.stream()
        self.configure(receive=4)
        self.limit("characters", "--hard", 100000)
        self.assertIn("受信上限", self.ask(True))
        history = self.run_cli("session", "history", "--project", "test", "--body")
        self.assertEqual(history[-1]["reason"], "character_limit")
        self.assertEqual(history[-1]["content"], "missing")
        self.assertNotIn("body", history[-1])
        self.assertEqual(self.run_cli("job", "list")[-1]["state"], "unknown")
        status = self.run_cli("budget", "show")
        self.assertEqual(status["pending"][0]["state"], "unknown")
        self.assertIn("凍結", self.ask(True))
        minimum = json.loads(status["pending"][0]["details"])["minimum"]["characters"]
        self.assertIn(
            "下回",
            self.run_cli(
                "budget",
                "reconcile",
                status["pending"][0]["id"],
                json.dumps({"characters": 0}),
                "--reason",
                "test",
                error=True,
            ),
        )
        self.run_cli(
            "budget",
            "reconcile",
            status["pending"][0]["id"],
            json.dumps({"characters": minimum}),
            "--reason",
            "test",
        )
        self.assertFalse(self.run_cli("budget", "show")["pending"])

    def test_handoff_and_replay(self):
        self.stream("load")
        self.configure(receive=2000)
        r = self.ask()
        self.configure(send=2, receive=8)
        args = ("session", "resume", str(r["session"]), "続き")
        self.assertIn("送信上限", self.run_cli(*args, "--handoff", "要約", error=True))
        restored = self.run_cli(*args)
        self.assertEqual(restored["usage"]["characters"]["sent"], 2)
        self.assertEqual(restored["usage"]["characters"]["received"], 8)

    def test_probe_limits(self):
        self.configure(send=1)
        plan = self.run_cli("setup")
        result = self.run_cli(
            "deployment",
            "test",
            self.deploy,
            "--candidate",
            plan["candidate"],
            "--prompt",
            "--test-id",
            "blocked",
            exit_code=1,
        )
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["detail"], "BeforeSend")
        self.assertFalse(self.run_cli("budget", "show")["pending"])

    def test_credit_postpaid(self):
        self.configure()
        self.limit("credit", "--hard", 1000)
        self.assertIn("上限保証", self.ask(True))

    def test_kas_usage_and_unicode(self):
        meter = Meter()
        meter.limit = 3
        chunks = []
        meter.accept("😀", chunks)
        meter.accept("e" + chr(769), chunks)
        self.assertEqual(meter.received, 3)
        meter.accept("!", chunks)
        self.assertFalse(chunks)
        self.assertTrue(meter.overflow.is_set())
        c = ActivityClient(None, None, None)
        c.previous = "agent_message_chunk"
        c.external_id = "ext"
        info = {
            "kind": "turn_completion",
            "promptTurnSummaries": [{"usage": 0.028904110779436155, "unit": "credit"}],
            "breakdown": {"tools": {"tokens": 5765}},
        }
        update = SimpleNamespace(field_meta={"kiro": info}, session_update="agent_message_chunk")
        for _ in range(2):
            asyncio.run(c.session_update("ext", update))
        c.meter.metadata(
            {"kind": "session_usage", "credits": [{"usage": 2.5, "unit": "credit"}]}, c.usage
        )
        self.assertEqual(c.usage["credits"], "0.028904110780")
        self.assertNotIn("tokens", c.usage)
        self.assertEqual(c.usage["context_breakdown"]["tools"], 5765)

    def test_missing_soft_report(self):
        self.stream()
        self.configure()
        self.limit("credit", "--soft", 1000)
        self.ask()
        self.assertEqual(self.run_cli("budget", "show")["limits"][0]["unreported"], 1)
        self.assertIsNone(self.run_cli("usage")["credits"])

    def test_contract_snapshot_cli(self):
        self.configure()
        t = datetime.now(UTC)
        self.run_cli(
            "budget",
            "windows",
            "ac",
            "--observed",
            t.isoformat(),
            "--expires",
            (t + timedelta(minutes=5)).isoformat(),
            "--window",
            "short",
            "5",
            (t + timedelta(hours=5)).isoformat(),
            "--window",
            "weekly",
            "100",
            (t + timedelta(days=7)).isoformat(),
            "--reason",
            "test",
        )
        self.assertIn("weekly", self.ask(True))

    def test_timeout_recovery(self):
        self.stream("slow")
        self.configure(receive=200)
        self.limit("characters", "--hard", 100000)
        self.assertIn(
            "時間切れ",
            self.run_cli(
                "ask", self.deploy, "確認", "--project", "test", "--timeout", "1", error=True
            ),
        )
        job = self.run_cli("job", "list")[-1]
        sid = self.run_cli("session", "list")[-1]["id"]
        self.assertEqual(job["state"], "unknown")
        self.assertIn("凍結", self.ask(True))
        pending = self.run_cli("budget", "show")["pending"][0]
        minimum = json.loads(pending["details"])["minimum"]
        self.run_cli(
            "budget",
            "reconcile",
            pending["id"],
            json.dumps(minimum),
            "--reason",
            "mock sent partial only",
        )
        info = self.run_cli("job", "show", str(job["id"]))
        self.assertEqual(info["progress"]["stop_reason"], "timeout")
        self.assertEqual(info["state"], "unknown")
        from agokit.jobs import JobManager
        from agokit.ledger import connect

        with connect(self.org) as ledger:
            params = {
                "attempt": 1,
                "revision": info["revision"],
                "command_id": "verify",
                "action": "reconcile",
                "actor": self.org.secretary,
                "outcome": "cancelled",
                "evidence": "mock process terminated",
            }
            manager = JobManager(ledger)
            for _ in range(2):
                self.assertEqual(manager.transition(job["id"], **params)["state"], "cancelled")
        reply = self.run_cli("session", "resume", str(sid), "続き")
        self.assertEqual(reply["response"], "restored")
        self.assertEqual(reply["source"], sid)
