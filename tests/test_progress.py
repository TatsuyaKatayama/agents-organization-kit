from datetime import UTC, datetime, timedelta
from inspect import signature
from types import SimpleNamespace

from test_cli import OrganizationCase

from agokit import progress, usage
from agokit.cli import parser
from agokit.deployment import Deployment
from agokit.dispatch import ask, resume_session
from agokit.ledger import connect
from agokit.organization import Organization
from agokit.workflows import Context
from examples.add_echo import add_echo


class ProgressTest(OrganizationCase):
    def test_deadline(self):
        for fn in (ask, resume_session, Context.consult):
            self.assertEqual(signature(fn).parameters["timeout"].default, 600)
        self.assertEqual(parser().parse_args(["ask", "x", "y", "--project", "p"]).timeout, 600)
        now = datetime.now(UTC)
        effective = progress.effective_timeout
        self.assertEqual(effective(600, None, now), 600)
        self.assertEqual(effective(300, now + timedelta(seconds=900), now), 300)
        for limit in (600, 300):
            for left in (90, 0.5):
                self.assertEqual(effective(limit, now + timedelta(seconds=left), now), left)
        for left in (0, -1):
            with self.assertRaises(ValueError):
                effective(300, now + timedelta(seconds=left), now)

    def test_history(self):
        add_echo(self.root)
        self.start()
        org = Organization.load(self.root)
        target = Deployment.load(org, "checker-local")
        at = datetime.now(UTC)
        with connect(org) as ledger:

            def begin(stage="test"):
                sid, job, *_ = usage.begin(ledger, target, "test", "inspect", None, None, None)
                ledger.db.execute(
                    "UPDATE sessions SET opened_at=? WHERE id=?", (at.isoformat(), sid)
                )
                route = SimpleNamespace(task=SimpleNamespace(task_id=stage))
                progress.start(ledger, job, target, route, "tester")
                return sid, job

            def finish(pair, minutes, state="completed", reason="end_turn"):
                sid, job = pair
                ledger.end_acp(job, sid, reason, state)
                ledger.db.execute(
                    "UPDATE sessions SET closed_at=? WHERE id=?",
                    ((at + timedelta(minutes=minutes)).isoformat(), sid),
                )

            first = begin()
            info = progress.report(ledger, first[1])
            self.assertIsNone(info["estimated_completion"])
            self.assertIsNone(info["last_activity"])
            finish(first, 2)
            finish(begin(), 4)
            finish(begin(), 10, "cancelled", "cancelled")
            finish(begin(), 10, "unknown", "timeout")
            finish(begin(), 10, "failed")
            finish(begin("other"), 20)
            sid, job = begin()
            for kind in ("tool_call", "agent_message_chunk", "agent_message_chunk"):
                ledger.activity(job, sid, kind)
            info = progress.report(ledger, job, at + timedelta(minutes=5))
            self.assertTrue(info["overdue"])
            self.assertEqual(info["state"], "running")
            self.assertEqual(info["last_activity"], "agent_message_chunk")
            self.assertEqual(info["samples"], 2)
            self.assertEqual(info["estimated_completion"], (at + timedelta(minutes=3)).isoformat())
            finish((sid, job), 6)
            new = progress.report(ledger, begin()[1])
            self.assertEqual(new["estimated_completion"], (at + timedelta(minutes=4)).isoformat())
            self.assertEqual(ledger.show_job(job)["progress"]["error_seconds"], 180)
