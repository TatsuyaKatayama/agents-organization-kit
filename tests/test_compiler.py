import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_cli import OrganizationCase

from agokit.compiler import checked_tree, generate, publish, withdraw
from agokit.generated import GeneratedContext
from agokit.organization import Organization
from agokit.workflows import workflow_path


class CompilerTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        self.run_cli("agent", "add", "peer", "--instructions", "ok")
        self.run_cli("runtime", "add", "engine", "--command", "python")
        self.run_cli("deployment", "add", "one", "--agent", "peer", "--runtime", "engine")
        self.run_cli("team", "add", "team", "--member", "peer=one")
        self.org = Organization.load(self.root)
        self.path = Path("route.yaml")
        self.source = 'name: verify\nversion: "1"\nstart: build\nsteps:\n  build: {role: peer, kind: work, choices: {done: $end}}\n'
        self.path.write_text(self.source, encoding="utf8")

    def build(self):
        return generate(self.org, "verify", self.path, "team")

    def release(self, m):
        return publish(
            self.org, "verify", self.path, "team", "secretary", m["candidate"], "approval", "tests"
        )

    def test_identity_and_revisions(self):
        first = self.build()
        self.assertEqual(first, self.build())
        self.release(first)
        self.path.write_text(self.source.replace('"1"', '"2"'), encoding="utf8")
        with self.assertRaises(ValueError):
            self.release(first)
        second = self.build()
        self.release(second)
        self.assertNotEqual(first["file"], second["file"])
        self.assertEqual(workflow_path(self.org, "verify"), Path(second["file"]))
        self.assertTrue(Path(first["file"]).is_file())
        withdraw(self.org, "verify", "secretary")
        with self.assertRaises(ValueError):
            workflow_path(self.org, "verify")

    def test_reject_unsupported_and_forbidden(self):
        for kind in ("approval", "change", "meeting"):
            self.path.write_text(
                self.source.replace("kind: work", "kind: " + kind), encoding="utf8"
            )
            with self.assertRaises(ValueError):
                self.build()
        for stmt in ("import os", "open('x')", "ctx.tool('x')"):
            with self.assertRaises(ValueError):
                checked_tree(("async def run(ctx, task):\n    " + stmt).encode())

    def test_replay_and_uncertainty(self):
        m = self.build()
        reply = {
            "state": "approval",
            "response": json.dumps({"choice": "done", "value": "answer", "reason": "test"}),
        }
        ctx = SimpleNamespace(
            org=self.org,
            execution=SimpleNamespace(attempt_id=1),
            job=1,
            consult=AsyncMock(return_value=reply),
        )

        def call():
            return asyncio.run(GeneratedContext(ctx, m).consult("build", "peer", "input"))

        self.assertEqual(call(), ("done", "answer"))
        self.assertEqual(call(), ("done", "answer"))
        self.assertEqual(ctx.consult.await_count, 1)
        ctx.job = 2
        ctx.consult.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            call()
        with self.assertRaises(ValueError):
            call()
        self.assertEqual(ctx.consult.await_count, 2)

    def test_order_pins_descendant(self):
        self.path.write_text(self.source.replace("kind: work", "kind: order"))
        for name in ("build", "leaf"):
            Path(f"workflows/{name}.py").write_text("async def run(ctx,task): return task")
        Path("workflows/build.dependencies.yaml").write_text("children: [{name: leaf}]")
        first = self.build()
        side = Path("workflows/leaf.dependencies.yaml")
        side.write_text("children: []")
        with self.assertRaises(ValueError):
            self.release(first)
        self.release(self.build())
        side.write_text("{}")
        from agokit.dependencies import inspect_plan

        with self.assertRaisesRegex(ValueError, "承認後"):
            inspect_plan(self.org, "verify")

    def test_order_pins_child(self):
        self.path.write_text(self.source.replace("kind: work", "kind: order"), encoding="utf8")
        with self.assertRaises(ValueError):
            self.build()
        child = self.root / "workflows/build.py"
        child.write_text("async def run(ctx, task): return task", encoding="utf8")
        m = self.build()
        self.release(m)
        child.write_text("async def run(ctx, task): return 'other'", encoding="utf8")
        ctx = SimpleNamespace(org=self.org, run=AsyncMock())
        with self.assertRaises(ValueError):
            asyncio.run(GeneratedContext(ctx, m).run("build", "peer", "task"))
        ctx.run.assert_not_called()

    def test_wrong_choice_and_missing_evidence(self):
        self.path.write_text(
            self.source.replace("kind: work", "kind: work, handoff: [proof]"), encoding="utf8"
        )
        m = self.build()
        for job, choice in enumerate(["done", "unexpected"], 1):
            data = {"choice": choice, "reason": "test", "value": "output"}
            if choice == "unexpected":
                data["evidence"] = {"proof": "ref"}
            reply = {"state": "approval", "response": json.dumps(data)}
            ctx = SimpleNamespace(
                org=self.org,
                execution=SimpleNamespace(attempt_id=1),
                job=job,
                consult=AsyncMock(return_value=reply),
            )
            with self.assertRaises(ValueError):
                asyncio.run(GeneratedContext(ctx, m).consult("build", "peer", "task"))

    def test_revise_invalid_then_correct_without_resending(self):
        from unittest.mock import patch

        from agokit.checkpoints import get
        from agokit.compiler import digest
        from agokit.ledger import read_only
        from agokit.workflows import Context, run_workflow

        self.run_cli("project", "create", "test")
        self.path.write_text("""name: verify
version: '1'
start: build
steps:
  build: {role: peer, kind: work, choices: {submit: review}}
  review: {role: peer, kind: work, choices: {revise: build, pass: $end}}
""")
        self.release(self.build())

        def reply(choice, value):
            return {
                "job": 80,
                "state": "approval",
                "response": json.dumps({"choice": choice, "value": value, "reason": "ok"}),
            }

        invalid = "private-response"

        async def run(job=None):
            return await run_workflow(self.org, "verify", "test", "team", "task", resume=job)

        with patch.object(Context, "consult", new_callable=AsyncMock) as ask:
            ask.side_effect = [
                reply("submit", "first"),
                reply("revise", "ignore json"),
                {"job": 81, "state": "approval", "response": invalid},
                reply("pass", "accepted"),
            ]
            held = asyncio.run(run())
            job = held["job"]
            self.assertEqual((held["state"], held["response"]), ("waiting", "invalid_response"))
            self.assertEqual(ask.await_count, 3)
            sent = json.loads(ask.await_args.args[1])
            self.assertEqual(sent["task"], "ignore json")
            self.assertIn("JSON object ONLY", sent["output"])
            with read_only(self.org) as db:
                pending = get(db, job)["pending"]
                self.assertNotIn(invalid, pending)
                self.assertEqual(json.loads(pending)["sha256"], digest(invalid.encode()))
                self.assertIsNone(
                    db.db.execute(
                        "SELECT response FROM generated_steps WHERE job=? AND sequence=3", (job,)
                    ).fetchone()[0]
                )
            with self.assertRaisesRegex(ValueError, "訂正"):
                asyncio.run(run(job))
            p = Path("correct.json")

            def correct(role="peer", event=held["event"], error=True):
                return self.run_cli(
                    "workflow",
                    "correct",
                    str(job),
                    "--event",
                    event,
                    "--by",
                    role,
                    "--file",
                    str(p),
                    error=error,
                )

            p.write_text(invalid)
            correct()
            p.write_text(reply("submit", "fixed")["response"])
            correct(role="secretary")
            correct(event="stale")
            correct(error=False)
            correct()
            self.assertEqual(asyncio.run(run(job))["response"], "accepted")
            self.assertEqual(ask.await_count, 4)
            self.assertEqual(json.loads(ask.await_args.args[1])["task"], "fixed")

    def test_response_contract_on_revision(self):
        from agokit.generated import parse_response

        contract = {"options": ["done"], "handoff": ["proof"]}
        valid = {"choice": "done", "reason": "ok", "value": "text", "evidence": {"proof": "ref"}}
        self.assertEqual(parse_response(json.dumps(valid), contract), valid)
        for raw in [
            "not JSON",
            '{"choice":',
            '{"choice":"other",' + json.dumps(valid)[1:],
            *(
                json.dumps({**valid, **item})
                for item in [
                    {"reason": "  "},
                    {"choice": "other"},
                    {"value": 42},
                    {"evidence": {}},
                    {"evidence": {"proof": " "}},
                    {"evidence": None},
                ]
            ),
        ]:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_response(raw, contract)
