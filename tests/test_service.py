import hashlib
import json
import time
from pathlib import Path
from unittest import TestCase

from test_cli import OrganizationCase

from agokit.configuration import snapshot
from agokit.ledger import connect
from agokit.library import DEFINITIONS
from agokit.operations import OperationService
from agokit.organization import Organization
from agokit.scheduler import first, instant, occurrences
from agokit.service_queue import Queue
from agokit.service_runtime import CONTRACTS
from agokit.service_worker import recover_runs


class ClockTests(TestCase):
    def test_calendar(self):
        rule = {"kind": "weekly", "days": [6], "zone": "America/New_York", "time": "02:30"}
        self.assertEqual(
            first(rule, instant("2026-03-08T00:00:00Z")), instant("2026-03-15T06:30:00Z")
        )
        rule["time"] = "01:30"
        at = instant("2026-11-01T05:30:00Z")
        self.assertEqual(first(rule, at - 1), at)
        self.assertEqual(occurrences(rule, at, at + 3601), ([at], instant("2026-11-08T06:30:00Z")))
        r = {"kind": "monthly", "days": [31], "zone": "Asia/Tokyo", "time": "09:00"}
        self.assertEqual(first(r, instant("2026-02-01T00:00:00Z")), instant("2026-03-31T00:00:00Z"))

    def test_missed(self):
        for policy, expected in [("skip", []), ("latest", [100]), ("sequential", [80, 90, 100])]:
            self.assertEqual(
                occurrences(
                    {"kind": "interval", "seconds": 10, "missed": policy, "limit": 3},
                    10,
                    101,
                    interrupted=True,
                ),
                (expected, 110),
            )
        self.assertEqual(occurrences({"kind": "once"}, 1, 1), ([1], None))
        self.assertEqual(set(CONTRACTS), set(DEFINITIONS) | {"review-organization"})


class ServiceTests(OrganizationCase):
    def setUp(self):
        super().setUp()
        self.run_cli("project", "create", "demo")
        self.file = Path("spec.json")
        self.spec = {
            "schema": 1,
            "project": "demo",
            "id": "calc",
            "procedure": "standard/wait",
            "inputs": {"job": "42"},
            "monitor": {"file": "state.json", "artifact": "out", "interval": 1},
        }
        self.file.write_text(json.dumps(self.spec))
        self.dir = self.root / "workspaces/demo"
        self.dir.mkdir(exist_ok=True)

    def enable(self):
        self.org = snapshot(Organization.load(self.root))[0]
        with connect(self.org) as db:
            OperationService(db).configure(self.org.root.name)

    def wait(self, key, state):
        end = time.monotonic() + 12
        while time.monotonic() < end:
            r = self.run_cli("service", "show", key)
            if r["state"] == state:
                return r
            time.sleep(0.15)
        self.fail(str(r))

    def test_force_restart(self):
        from examples.add_echo import add_echo

        add_echo(self.root)
        Path("workflows/slow.py").write_text(
            "import time\nasync def run(ctx, task):\n"
            "    (ctx.workspace / 'started').write_text('started')\n"
            "    time.sleep(60)\n"
            "    return 'done'\n"
        )
        self.run_cli("setup", "--apply", self.run_cli("setup")["candidate"])
        first = self.run_cli("start")
        self.file.write_text(
            json.dumps(
                dict(self.spec, procedure="workflow/slow", inputs={"team": "demo", "task": "test"})
            )
        )
        self.run_cli("service", "submit", str(self.file))
        deadline = time.monotonic() + 12
        while not (self.dir / "started").exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue((self.dir / "started").exists(), self.run_cli("service", "show", "calc"))
        self.run_cli("restart", error=True)
        result = self.run_cli("restart", "--force", "--generation", "1")
        self.assertEqual(result["service"]["state"], "ready")
        self.assertNotEqual(result["service"]["pid"], first["service"]["pid"])
        stopped = self.run_cli("service", "show", "calc")
        self.assertEqual(stopped["state"], "unknown")
        self.assertEqual(stopped["last_fault"]["source"], "worker_interrupted")

    def test_interrupt_python(self):
        from examples.add_echo import add_echo

        add_echo(self.root)
        # This regression uses the stateless echo peer (no ACP history).
        review = self.root / "workflows/review.py"
        review.write_text(
            review.read_text(encoding="utf8").replace(
                'ctx.consult("reviewer", task)', 'ctx.consult("reviewer", task, source="new")'
            ),
            encoding="utf8",
        )
        marker = self.dir / "checkpoint"
        (self.root / "workflows/interrupt.dependencies.yaml").write_text(
            "children: [{name: review}]"
        )
        (self.root / "workflows/interrupt.py").write_text(
            """
import os
import time

async def run(ctx, task):
    marker = ctx.workspace / 'checkpoint'
    for i in range(2):
        reply = await ctx.run('review',task)
        ctx.review(reply['job'], True, 'checked')
    if not marker.exists():
        marker.write_text(str(os.getpid()))
        time.sleep(30)
    return str(os.getpid())
""",
            encoding="utf8",
        )
        from agokit.setup import SetupService

        setup = SetupService(Organization.load(self.root))
        plan = setup.plan()["candidate"]
        setup.test(plan, "checker-local", "connect", None)
        setup.apply(plan)
        self.org = Organization.load(self.root)
        daemon = self.run_cli("start")["service"]["pid"]
        try:
            self.file.write_text(
                json.dumps(
                    dict(
                        self.spec,
                        procedure="workflow/interrupt",
                        inputs={"team": "demo", "task": "test"},
                    )
                )
            )
            self.run_cli("service", "submit", str(self.file))
            until = time.monotonic() + 16
            while not marker.exists() and time.monotonic() < until:
                time.sleep(0.2)
                run = self.run_cli("service", "show", "calc")
                self.assertIn(run["state"], ("queued", "running"), run)
            self.assertTrue(marker.is_file())
            self.assertNotEqual(int(marker.read_text()), daemon)
            self.run_cli("service", "pause", "calc")
            held = self.wait("calc", "held")
            self.assertEqual(held["result"]["reason"], "pause")
            self.assertEqual(held["last_fault"]["source"], "pause")
            self.assertIn("exit_code", held["last_fault"])
            self.run_cli("service", "resume", "calc")
            result = self.wait("calc", "approval")["result"]
            self.assertEqual(result["state"], "approval", result)
            self.assertEqual(held["result"]["job"], result["job"])
            self.assertNotEqual(result["response"], marker.read_text())
            self.assertEqual(len(self.run_cli("job", "list")), 5)
        finally:
            self.run_cli("stop", "--wait", "4")

    def test_interrupt_acp(self):
        import sys

        import yaml

        from agokit.setup import SetupService
        from examples import echo_acp
        from examples.add_echo import add_echo

        add_echo(self.root)
        peer = self.root / "delayed.py"
        peer.write_text(
            Path(echo_acp.__file__)
            .read_text(encoding="utf8")
            .replace(
                '            update(params["prompt"][0]["text"])',
                """
            text = params["prompt"][0]["text"]
            if "simulate-external" in text:
                marker = Path("external")
                if not marker.exists():
                    marker.write_text("1")
                    for _ in range(100):
                        if Path("again").exists():
                            return
                        __import__("time").sleep(0.1)
                else:
                    Path("again").write_text(text, encoding="utf8")
            update(text)""",
            ),
            encoding="utf8",
        )
        (self.root / "runtimes/echo.yaml").write_text(
            yaml.safe_dump(
                {"protocol": "acp", "transport": "stdio", "command": [sys.executable, str(peer)]}
            )
        )
        (self.root / "workflows/resend.py").write_text("""async def run(ctx, task):
    result = await ctx.instruct("reviewer", task)
    return result["response"]
""")
        setup = SetupService(Organization.load(self.root))
        plan = setup.plan()["candidate"]
        setup.test(plan, "checker-local", "connect", None)
        setup.apply(plan)
        self.run_cli("start")
        try:
            self.file.write_text(
                json.dumps(
                    dict(
                        self.spec,
                        procedure="workflow/resend",
                        inputs={"team": "demo", "task": "simulate-external"},
                    )
                )
            )
            self.run_cli("service", "submit", str(self.file))
            until = time.monotonic() + 15
            while not (self.dir / "external").exists() and time.monotonic() < until:
                time.sleep(0.2)
            self.assertTrue((self.dir / "external").exists())
            self.run_cli("service", "pause", "calc")
            self.wait("calc", "held")
            stopped = self.run_cli("service", "show", "calc", "--detail")["last_fault"]
            self.assertEqual(stopped["last_standard"]["event"], "start")
            self.assertIn(stopped["last_standard"]["run"], stopped["unfinished_steps"])
            self.run_cli("service", "resume", "calc")
            result = self.wait("calc", "approval")["result"]
            self.assertEqual(result["state"], "approval", result)
            prompt = (self.dir / "again").read_text(encoding="utf8")
            self.assertIn("外部操作の状況", prompt)
            self.assertIn("simulate-external", prompt)
            self.assertEqual(len(self.run_cli("budget", "show")["pending"]), 1)
        finally:
            self.run_cli("stop", "--wait", "4")

    def test_idle_reload(self):
        self.run_cli("setup", "--apply", self.run_cli("setup")["candidate"])
        first = self.run_cli("start")
        try:
            Path("workflows/updated.py").write_text("async def run(ctx, task): return task")
            key = self.run_cli("setup")["candidate"]
            applied = self.run_cli("setup", "--apply", key)
            self.assertEqual(first["generation"], applied["generation"])
            self.assertNotEqual(first["config"], applied["config"])
            self.run_cli("service", "submit", str(self.file))
            self.wait("calc", "waiting")
            self.assertEqual(first["service"]["pid"], self.run_cli("status")["service"]["pid"])
            Path("workflows/updated.py").write_text("async def run(ctx, task): return 2")
            key = self.run_cli("setup")["candidate"]
            self.assertIn("終了", self.run_cli("setup", "--apply", key, error=True))
            self.assertEqual(applied["config"], self.run_cli("status")["config"])
        finally:
            self.run_cli("stop", "--wait", "10")

    def test_live(self):
        self.enable()
        one = self.run_cli("start")
        self.assertEqual(one["service"]["pid"], self.run_cli("start")["service"]["pid"])
        self.run_cli("service", "submit", str(self.file))
        self.wait("calc", "waiting")
        self.run_cli("service", "submit", str(self.file))
        self.assertEqual(self.run_cli("stop", "--wait", "4")["state"], "closed")
        (self.dir / "out").write_bytes(b"answer")
        (self.dir / "state.json").write_text(
            json.dumps(
                {"job": "42", "status": "finished", "sha256": hashlib.sha256(b"answer").hexdigest()}
            )
        )
        self.run_cli("start")
        result = self.wait("calc", "completed")
        self.assertEqual(result["generation"], 2)
        events = self.run_cli("service", "events", "demo")
        self.assertEqual(sum(e["kind"] == "handoff" for e in events["events"]), 1)
        self.assertEqual(sum(e["kind"] == "queued" for e in events["events"]), 1)
        self.assertFalse(
            self.run_cli("service", "events", "demo", "--after", str(events["after"]))["events"]
        )

    def test_queue(self):
        self.enable()
        with connect(self.org) as db:
            OperationService(db).start()
            q = Queue(db, lambda: 100)
            q.enqueue(self.spec)
            with self.assertRaises(ValueError):
                q.enqueue(dict(self.spec, schema=2))
            with self.assertRaises(ValueError):
                q.enqueue(dict(self.spec, inputs={}))
            q.schedule(
                "daily",
                "create",
                {
                    "request": self.spec,
                    "rule": {"kind": "interval", "seconds": 10, "at": "1970-01-01T00:00:10Z"},
                },
            )
            q.tick()
            q.tick()
            self.assertEqual(q.db.execute("SELECT count(*) FROM service_slots").fetchone()[0], 1)
            q.move("calc", "running", {})
            recover_runs(q)
            self.assertEqual(q.show("calc")["state"], "unknown")
            with self.assertRaises(ValueError):
                q.control("calc", "resume")
            q.control("calc", "absent", "checked")
            q.control("calc", "resume")
            self.assertEqual(q.show("calc")["state"], "queued")
            q.control("calc", "pause")
            self.assertEqual(q.show("calc")["state"], "held")
            with self.assertRaises(ValueError):
                q.events("demo", authorize=lambda *_: False)

    def test_notification(self):
        self.enable()
        with connect(self.org) as db:
            OperationService(db).start()
            q = Queue(db)
            q.trigger({"id": "bot", "project": "demo", "request": self.spec, "events": ["waiting"]})
            q.enqueue(dict(self.spec, notify={"percent": 10}))
            for v in (0.1, 0.1, 0.15, 0.2):
                q.move("calc", "waiting", {"progress": {"progress": v}}, 110)
            notifications = q.events("demo", notifications=True)["events"]
            self.assertEqual(sum(e["kind"] == "waiting" for e in notifications), 2)
            self.assertEqual(
                q.db.execute("SELECT count(*) FROM service_runs WHERE origin='bot'").fetchone()[0],
                3,
            )

    def test_effect_recovery(self):
        (self.root / "workflows/service_bindings.py").write_text("""
def bindings(org, project):
    async def submit(data, key):
        with (org.workspace(project)/"sent").open("a") as f:
            f.write(key+";")
        raise RuntimeError("lost reply")
    return {"authorize":lambda *_:True,"operations":{"submit":submit}}
""")
        self.enable()
        self.run_cli("start")
        self.file.write_text(
            json.dumps(
                dict(
                    self.spec,
                    procedure="standard/external_job",
                    inputs={"job": "42", "task": "solve"},
                )
            )
        )
        self.run_cli("service", "submit", str(self.file))
        self.wait("calc", "unknown")
        self.run_cli("service", "resume", "calc", error=True)
        self.file.write_text(json.dumps({"job": "42"}))
        self.run_cli(
            "service",
            "reconcile",
            "calc",
            "confirmed",
            "--evidence",
            "remote receipt",
            "--result",
            str(self.file),
        )
        self.run_cli("service", "resume", "calc")
        self.wait("calc", "waiting")
        self.assertEqual((self.dir / "sent").read_text().count(";"), 1)
        self.run_cli("service", "cancel", "calc")
        self.assertTrue(self.wait("calc", "held")["cancel"])

    def test_isolation(self):
        from unittest.mock import patch

        self.enable()
        with connect(self.org) as db:
            OperationService(db).start()
            q = Queue(db, lambda: 100)
            q.enqueue(self.spec)
            q.trigger({"id": "bot", "project": "demo", "request": self.spec, "events": ["waiting"]})
            q.schedule(
                "daily",
                "create",
                {"request": self.spec, "rule": {"kind": "once", "at": "1970-01-01T00:00:10Z"}},
            )
            with patch("agokit.service_runtime.pinned", side_effect=ValueError("removed")):
                q.tick()
                q.move("calc", "waiting", {"progress": 0.5}, 102)
            self.assertEqual(q.schedules()["items"][0]["state"], "paused")
            self.assertEqual(q.db.execute("SELECT enabled FROM service_triggers").fetchone()[0], 0)
            self.assertEqual(q.show("calc")["state"], "waiting")
            self.assertEqual(q.db.execute("SELECT count(*) FROM service_slots").fetchone()[0], 0)
            self.assertEqual(sum(e["kind"] == "held" for e in q.events("demo")["events"]), 2)

    def test_crash_generation(self):
        self.enable()
        with connect(self.org) as db:
            ops = OperationService(db)
            ops.start()
            q = Queue(db)
            q.enqueue(self.spec)
            q.move("calc", "running", {})
            db.db.execute("INSERT INTO service_worker VALUES(1,1,123,0,'dead')")
        self.assertEqual(self.run_cli("start")["generation"], 2)
        self.wait("calc", "unknown")

    def test_tools(self):
        import asyncio
        from types import SimpleNamespace

        from agokit.service_cli import service_tools

        self.enable()
        ctx = SimpleNamespace(
            organization_id=self.org.name, config_version=self.org.root.name, project_id="demo"
        )
        for allowed in [True, False]:
            tools = service_tools(self.org, "v1", lambda *_args, ok=allowed: ok)
            call = tools.tools["service_events"].binding.function
            if allowed:
                self.assertEqual(asyncio.run(call(ctx))["events"], [])
            else:
                with self.assertRaises(ValueError):
                    asyncio.run(call(ctx))

    def test_prepare_monitor(self):
        import asyncio

        from agokit.library import WorkflowLibrary

        calls = []

        async def adapter(params, key):
            calls.append(params.get("case", "other"))
            if "case" in params:
                return {
                    "revision": "v1",
                    "passed": params["case"] != "invalid" or params["tool"] == "good",
                }
            return {"revision": "v1"}

        lib = WorkflowLibrary(
            self.dir,
            actor="secretary",
            authorize=lambda *_: True,
            operations={
                name: adapter
                for name in ("inspect_monitor", "build_monitor", "test_monitor", "register_monitor")
            },
        )
        for tool, state in [("bad", "held"), ("good", "completed")]:
            calls.clear()
            result = asyncio.run(
                lib.run(
                    tool,
                    "prepare_monitor",
                    {"role": "solver", "tool": tool, "requirements": "loss", "repair": True},
                )
            )
            self.assertEqual(result["state"], state)
            self.assertEqual(
                calls,
                ["other", "other", "normal", "missing", "invalid"]
                + (["other"] if tool == "good" else []),
            )

    def test_nested(self):
        import asyncio

        from agokit.library import WorkflowLibrary

        calls = []

        async def workflow(params, key):
            calls.append(key)
            return {"state": "approval", "job": 7}

        async def status(params, key):
            return {"state": state, "job": 7}

        lib = WorkflowLibrary(
            self.dir,
            actor="secretary",
            authorize=lambda *_: True,
            operations={"workflow": workflow, "workflow_status": status},
        )
        for state, expected in [("approval", "held"), ("completed", "completed")]:
            result = asyncio.run(
                lib.run(
                    "parent",
                    "sequence",
                    {
                        "steps": [
                            {
                                "name": "user_workflow",
                                "version": "1",
                                "inputs": {"name": "sample", "team": "A", "task": "check"},
                            }
                        ]
                    },
                )
            )
            self.assertEqual(result["state"], expected)
        self.assertEqual(len(calls), 1)

    def test_remote_marker(self):
        from subprocess import CalledProcessError
        from unittest.mock import patch

        from agokit.monitor import observe

        args = {"host": "node", "file": "state", "pid": 7}
        org = Organization.load(self.root)
        missing = CalledProcessError(1, "head")
        with (
            patch("agokit.monitor.hosts.profile", return_value={}),
            patch("agokit.monitor.remote") as remote,
        ):
            remote.side_effect = [missing, b"", b""]
            self.assertEqual(observe(org, "demo", "42", args, 0)["status"], "running")
            self.assertEqual(remote.call_args.args[2:], ("kill", "-0", "7"))
            remote.side_effect = [missing, b"", CalledProcessError(1, "kill")]
            self.assertEqual(observe(org, "demo", "42", args, 1)["status"], "unknown")
            remote.side_effect = [missing, CalledProcessError(1, "test")]
            self.assertEqual(observe(org, "demo", "42", args, 1)["status"], "unknown")
            remote.side_effect = [CalledProcessError(255, "ssh")]
            self.assertIn("issue", observe(org, "demo", "42", args, 2))

    def test_pin_and_interleaved_events(self):
        from unittest.mock import patch

        self.enable()
        with connect(self.org) as db:
            OperationService(db).start()
            q = Queue(db, lambda: 100)
            q.trigger({"id": "bot", "project": "demo", "request": self.spec, "events": ["waiting"]})
            q.enqueue(self.spec)
            q.enqueue(dict(self.spec, id="second"))
            for i, k in enumerate(("calc", "second", "calc")):
                q.move(k, "waiting", {"progress": {"progress": 0.5, "after": i + 1}}, 110)
            self.assertEqual(
                q.db.execute("SELECT count(*) FROM service_runs WHERE origin='bot'").fetchone()[0],
                2,
            )
            q.schedule(
                "daily",
                "create",
                {"request": self.spec, "rule": {"kind": "once", "at": "1970-01-01T00:00:10Z"}},
            )
            with patch("agokit.service_runtime.pinned", return_value="other"):
                q.tick()
            self.assertEqual(q.schedules()["items"][0]["state"], "paused")

    def test_cancel_before_dispatch_and_after_change(self):
        from examples.add_echo import add_echo

        add_echo(self.root)
        (self.root / "workflows/example.py").write_text("async def run(ctx,task):return task")
        self.enable()
        with connect(self.org) as db:
            OperationService(db).start()
            q = Queue(db)
            q.enqueue(
                dict(
                    self.spec, procedure="workflow/example", inputs={"team": "demo", "task": "test"}
                )
            )
            q.control("calc", "pause")
            self.assertEqual(q.control("calc", "cancel")["state"], "cancelled")
            q.enqueue(dict(self.spec, id="other"))
            q.move("other", "running", {})
            q.move("other", "held", {"reason": "approval"})
            q.control("other", "cancel")
            q.move("other", "held", {"reason": "構成版の変更"})
            with self.assertRaises(ValueError):
                q.control("other", "stopped", " ")
            self.assertEqual(
                q.control("other", "stopped", "remote stop and settlement receipt")["state"],
                "cancelled",
            )
