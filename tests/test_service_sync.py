import asyncio
from pathlib import Path

from test_cli import OrganizationCase

from agokit.jobs import JobManager
from agokit.ledger import connect
from agokit.operations import OperationService
from agokit.organization import Organization
from agokit.service_queue import Queue
from agokit.service_runtime import execute
from agokit.service_worker import work
from examples.add_echo import add_echo


class ServiceSyncTests(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.run_cli("project", "create", "demo")
        Path("workflows/once.py").write_text(
            """async def run(ctx,task):
    with (ctx.workspace / "executions").open("a") as f:
        f.write("1")
    return task
"""
        )
        Path("workflows/parent.py").write_text(
            "async def run(ctx,task):\n    child=await ctx.run('once',task)\n    return str(child['job'])"
        )
        Path("workflows/parent.dependencies.yaml").write_text("children: [{name: once}]")
        self.run_cli("update")
        self.org = Organization.load(self.root)
        self.counter = self.org.workspace("demo") / "executions"
        self.spec = {
            "id": "run",
            "schema": 1,
            "project": "demo",
            "procedure": "workflow/once",
            "inputs": {"team": "demo", "task": "draft"},
            "notify": {"mode": "error"},
        }
        with connect(self.org) as db:
            OperationService(db).start()
            self.generation = OperationService(db).require_open()

    def launch(self, *, legacy=False, race=False):
        with connect(self.org) as db:
            q = Queue(db)
            q.enqueue(self.spec)
            q.move("run", "running", {})
            row = dict(q.get("run"))
        if legacy or race:
            result = asyncio.run(execute(self.org, row))
            if race:
                self.vote(result["job"])
            with connect(self.org) as db:
                q = Queue(db)
                if legacy:
                    q.move("run", "held", result)
                else:
                    q.workflow_result(q.get("run"), result)
        else:
            work(self.org, self.generation, "run")
        return self.show()

    def show(self):
        return self.run_cli("service", "show", "run")

    def vote(self, job, choice="accept"):
        self.run_cli(
            "workflow", "decide", str(job), choice, "--reason", "checked", "--by", "secretary"
        )

    def test_accepted(self):
        ready = self.launch()
        self.assertEqual(ready["state"], "approval", ready)
        self.run_cli("service", "resume", "run", error=True)
        self.vote(ready["result"]["job"])
        final = self.show()
        self.assertEqual(final["state"], "completed")
        self.assertEqual(final["result"]["response"], "draft")
        self.assertEqual(final["result"]["outcome"], "accepted")
        self.assertEqual(self.counter.read_text(), "1")
        with connect(self.org) as db:
            self.assertEqual(
                [
                    tuple(r)
                    for r in db.db.execute(
                        "select kind,notify from service_events where run='run' order by seq"
                    )
                ],
                [("queued", 0), ("running", 0), ("approval", 0), ("completed", 0)],
            )

    def test_child_decision_is_not_parent_decision(self):
        self.spec["procedure"] = "workflow/parent"
        result = self.launch()["result"]
        self.vote(int(result["response"]))
        self.assertEqual(self.show()["state"], "approval")
        self.vote(result["job"])
        self.assertEqual(self.show()["state"], "completed")
        self.assertEqual(self.counter.read_text(), "1")

    def test_reject(self):
        job = self.launch()["result"]["job"]
        self.vote(job, "reject")
        self.assertEqual(self.run_cli("job", "show", str(job))["execution_result"], "completed")
        self.assertEqual(self.show()["state"], "failed")
        self.assertEqual(self.show()["result"]["outcome"], "rejected")

    def test_cancel(self):
        job = self.launch()["result"]["job"]
        with connect(self.org) as db:
            row = db._job(job)
            JobManager(db).transition(
                job,
                attempt=1,
                revision=row["revision"],
                command_id="cancel",
                action="cancel",
                actor="secretary",
            )
        self.assertEqual(self.show()["state"], "cancelled")

    def test_early_vote(self):
        self.assertEqual(self.launch(race=True)["state"], "completed")
        self.assertEqual(self.counter.read_text(), "1")

    def test_legacy(self):
        job = self.launch(legacy=True)["result"]["job"]
        self.run_cli("service", "sync", "run", "--apply", error=True)
        self.vote(job)
        self.run_cli("service", "resume", "run", error=True)
        with connect(self.org) as db:
            Queue(db).trigger(
                {"id": "bot", "project": "demo", "events": ["completed"], "request": self.spec}
            )
        self.assertFalse(self.run_cli("service", "sync", "run")["applied"])
        self.assertEqual(self.show()["state"], "held")
        self.assertTrue(self.run_cli("service", "sync", "run", "--apply")["applied"])
        self.run_cli("service", "sync", "run", "--apply", error=True)
        self.assertEqual(self.show()["state"], "completed")
        self.assertEqual(self.counter.read_text(), "1")
        with connect(self.org) as db:
            self.assertEqual(db.db.execute("select count(*) from service_runs").fetchone()[0], 1)
            self.assertEqual(
                db.db.execute(
                    "select count(*) from service_events where kind='completed'"
                ).fetchone()[0],
                1,
            )

    def test_unknown_never_resubmitted(self):
        job = self.launch()["result"]["job"]
        with connect(self.org) as db:
            JobManager(db).record(job, None, "cancel", "unknown", actor="secretary")
        self.assertEqual(self.show()["state"], "unknown")
        self.run_cli("service", "sync", "run", "--apply", error=True)
        self.run_cli("service", "resume", "run", error=True)
        self.assertEqual(self.counter.read_text(), "1")

    def test_sync_after_reconciliation(self):
        job = self.launch()["result"]["job"]
        with connect(self.org) as db:
            JobManager(db).record(job, None, "cancel", "unknown", actor="secretary")
            Queue(db).move("run", "unknown", {"reason": "ValueError", "state": "unknown"})
            with self.assertRaises(ValueError):
                Queue(db).control("run", "confirmed", "proof")
        self.run_cli(
            "workflow",
            "reconcile",
            str(job),
            "failed",
            "--by",
            "secretary",
            "--evidence",
            "verified",
        )
        self.assertEqual(self.run_cli("service", "sync", "run")["state"], "failed")
        self.assertEqual(self.show()["state"], "unknown")
        self.run_cli("service", "sync", "run", "--apply")
        self.assertEqual(self.show()["result"]["outcome"], "failed")
        self.assertEqual(self.counter.read_text(), "1")

    def test_other_holds(self):
        job = self.launch(legacy=True)["result"]["job"]
        self.vote(job)
        for result in (
            {"state": "approval", "job": job + 1},
            {"reason": "pause", "job": job},
            {"state": "approval", "job": job, "attempt": 2},
        ):
            with connect(self.org) as db:
                Queue(db).move("run", "held", result)
            self.run_cli("service", "sync", "run", "--apply", error=True)
            self.assertEqual(self.show()["state"], "held")
