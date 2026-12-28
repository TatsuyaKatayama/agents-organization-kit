import json
from pathlib import Path
from unittest.mock import patch

from test_cli import OrganizationCase

from agokit import workspace_trial
from agokit.ledger import connect
from agokit.organization import Organization
from examples.add_echo import add_echo


class StartupTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.run_cli("project", "create", "demo")
        with connect(Organization.load(self.root)) as db:
            db.db.execute("INSERT INTO reporting VALUES('checker','secretary')")

    def test_directory(self):
        cmd = ("team", "lookup", "demo", "reviewer")
        data = self.run_cli(*cmd, "--project", "demo")
        self.assertEqual(data["supervisors"], ["secretary"])
        self.assertIsNone(data["consult"])
        self.assertEqual(
            self.run_cli(*cmd, "member:reviewer", "--project", "demo")["agent"], "checker"
        )
        self.run_cli(*cmd, "member:other", "--project", "demo", error=True)
        self.run_cli(*cmd, "--project", "other", error=True)
        self.assertIn("startup", self.run_cli("workflow", "parts", "立ち上げ"))

    def test_trial(self):
        for key in ("a", "b"):
            token = workspace_trial.sample(self.root, key, True)
            self.assertTrue(workspace_trial.sample(self.root, key, False, token))
            self.assertFalse(workspace_trial.sample(self.root, key, True, token))
            (self.root / ".agokit-trials" / key / "receipt.txt").write_text(token)
            self.assertTrue(workspace_trial.sample(self.root, key, True, token))
            with self.assertRaises(FileExistsError):
                workspace_trial.sample(self.root, key, True)

    def test_composition(self):
        Path("workflows/launch.py").write_text("""async def run(ctx,task):
    checks = {"reviewer":"submit"}
    first=await ctx.startup(checks)
    report=await ctx.startup(checks)
    if first!=report:
        raise ValueError("replay")
    return report["reviewer"]["capability"] + "/" + report["reviewer"]["work_result"]
""")

        async def turn(client, dep, cwd, task):
            sample = next((cwd / ".agokit-trials").glob("*/input.txt"))
            self.assertIn(str(sample), task)
            self.assertIn("secretary", task)
            sample.with_name("receipt.txt").write_bytes(sample.read_bytes())
            client.chunks.append("ok " + sample.read_text() + "\n[RESULT: completed]")
            return "end_turn"

        with patch("agokit.dispatch.turn", side_effect=turn) as send:
            result = self.run_cli(
                "workflow",
                "run",
                "launch",
                "start",
                "--team",
                "demo",
                "--project",
                "demo",
                "--by",
                "secretary",
            )
            self.assertEqual(result["response"], "pass/completed")
            self.assertEqual(send.await_count, 1)

    def test_parallel_roles(self):
        Path("teams/demo.yaml").write_text(
            "members: {reader: checker-local, operator: checker-local}\nproposers: [secretary]\napprover: secretary\n"
        )
        Path("workflows/launch.py").write_text("""async def run(ctx,task):
    import json
    return json.dumps(await ctx.startup({"reader":"read","operator":"role"},probes={"operator":{"execute_bash":"pwd"}}))
""")

        async def turn(client, dep, cwd, task):
            client.chunks.append("ok")
            return "end_turn"

        with patch("agokit.dispatch.turn", side_effect=turn) as send:
            result = self.run_cli(
                "workflow",
                "run",
                "launch",
                "start",
                "--team",
                "demo",
                "--project",
                "demo",
                "--by",
                "secretary",
            )
            report = json.loads(result["response"])
            self.assertEqual(report["operator"]["unconfirmed_tools"], ["execute_bash"])
            self.assertEqual(report["reader"]["reason"], "read")
            self.assertEqual(send.await_count, 2)

    def test_remote_check_offline(self):
        import sys
        from types import SimpleNamespace

        from agokit.startup import trial

        def launch(remote, command, project):
            self.assertEqual(project, self.root.name)
            return [sys.executable, *command[1:]], str(self.root)

        target = SimpleNamespace(remote={"name": "mock"})
        with patch("agokit.hosts.launch", side_effect=launch):
            code = trial(target, self.root, "remote", False)
            self.assertTrue(trial(target, self.root, "remote", False, code))
            self.assertFalse(trial(target, self.root, "remote", True, code))
