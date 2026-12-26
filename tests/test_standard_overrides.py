import asyncio

from test_cli import OrganizationCase

from agokit.configuration import snapshot
from agokit.library import WorkflowLibrary
from agokit.organization import Organization
from agokit.service_runtime import inventory
from examples.add_echo import add_echo


class StandardOverrides(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.org = Organization.load(self.root)
        self.file = self.root / "workflows/standard/consult.py"
        self.file.parent.mkdir()
        self.file.write_text("""async def run(ctx):
    return {"answer": {"response": "user " + ctx.data["question"]}}
""")

    def test_shortcut_and_discovery(self):
        self.run_cli("project", "create", "demo")
        (self.root / "workflows/example.py").write_text(
            'async def run(ctx, task):\n    return (await ctx.consult("reviewer",task))["response"]'
        )
        self.assertEqual(self.run_cli("workflow", "parts", "--detail", "consult")["source"], "user")
        self.assertEqual(
            self.run_cli("workflow", "parts", "--detail", "meeting")["source"], "builtin"
        )
        reply = self.run_cli(
            "workflow", "run", "example", "hello", "--team", "demo", "--project", "demo"
        )
        self.assertEqual(reply["response"], "user hello")
        self.assertFalse(any(s["deployment"] for s in self.run_cli("session", "list")))

    def execute(self, org, allow=True):
        library = WorkflowLibrary(
            self.root / "runs",
            org=org,
            actor="worker",
            authorize=lambda *args: allow,
            operations={},
        )
        return asyncio.run(library.run("case", "consult", {"role": "reviewer", "question": "a"}))

    def test_replay_and_snapshot(self):
        fixed = snapshot(self.org)[0]
        self.assertEqual(inventory(fixed, "standard/consult")["items"][0]["source"], "user")
        self.assertEqual(self.execute(fixed)["answer"]["response"], "user a")
        self.file.write_text("async def run(ctx): return {}")
        self.assertEqual(self.execute(self.org)["state"], "held")
        self.assertEqual(self.execute(fixed)["answer"]["response"], "user a")
        self.file.unlink()
        self.assertEqual(self.execute(self.org)["state"], "held")

    def test_service_sequence_uses_configured_child(self):
        from agokit.ledger import connect
        from agokit.operations import OperationService
        from agokit.service_queue import Queue
        from agokit.service_runtime import execute

        self.run_cli("project", "create", "demo")
        fixed = snapshot(self.org)[0]
        with connect(fixed) as db:
            operations = OperationService(db)
            operations.configure(fixed.root.name)
            operations.start()
            queue = Queue(db)
            queue.enqueue(
                {
                    "id": "composed",
                    "project": "demo",
                    "schema": 1,
                    "procedure": "standard/sequence",
                    "inputs": {
                        "steps": [
                            {
                                "name": "consult",
                                "version": "1",
                                "inputs": {"role": "reviewer", "question": "child"},
                            }
                        ]
                    },
                }
            )
            row = queue.get("composed")
        self.file.write_text("async def run(ctx): return {}")
        result = asyncio.run(execute(fixed, row))
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["output"]["answer"]["response"], "user child")

    def test_reused_library_checks_organization_sources(self):
        lib = WorkflowLibrary(
            self.root / "runs",
            org=self.org,
            actor="worker",
            authorize=lambda *args: True,
            operations={},
        )
        inputs = {"role": "reviewer", "question": "a"}
        self.assertEqual(asyncio.run(lib.run("case", "consult", inputs))["state"], "completed")
        self.file.write_text("async def run(ctx): return {}")
        self.assertEqual(asyncio.run(lib.run("case", "consult", inputs))["state"], "held")

    def test_discovery_mock_and_denial_never_execute(self):
        self.file.write_text("open('marker','w').close()")
        self.run_cli(
            "workflow", "create", "example", "--team", "demo", "--step", "consult:reviewer"
        )
        self.assertEqual(
            self.run_cli("workflow", "mock", "example", "--team", "demo")["unexecuted_overrides"],
            ["consult"],
        )
        self.assertEqual(self.execute(self.org, False)["state"], "held")
        self.assertFalse((self.root / "marker").exists())
        self.file.write_text("def run(ctx): return {}")
        self.assertIn("async def run", self.execute(self.org)["reason"])
        self.file.rename(self.file.with_name("other.py"))
        with self.assertRaises(ValueError):
            self.execute(self.org)
