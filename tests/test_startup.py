from pathlib import Path
from unittest.mock import patch

from test_cli import OrganizationCase

from agokit import directory, workspace_trial
from agokit.ledger import connect
from agokit.organization import Organization
from agokit.workflows import Team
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
        self.assertNotIn("startup", self.run_cli("workflow", "parts", "立ち上げ"))

    def test_trial(self):
        for key in ("a", "b"):
            token = workspace_trial.sample(self.root, key, True)
            self.assertTrue(workspace_trial.sample(self.root, key, False, token))
            self.assertFalse(workspace_trial.sample(self.root, key, True, token))
            (self.root / ".agokit-trials" / key / "receipt.txt").write_text(token)
            self.assertTrue(workspace_trial.sample(self.root, key, True, token))
            with self.assertRaises(FileExistsError):
                workspace_trial.sample(self.root, key, True)

    def test_legacy_startup_guidance_without_dispatch(self):
        Path("workflows/launch.py").write_text(
            "async def run(ctx, task):\n    return await ctx.startup({'reviewer':'submit'})\n"
        )
        with patch("agokit.dispatch.turn") as send:
            for args in (
                ("check", "launch"),
                ("parts", "--detail", "startup"),
                ("mock", "launch", "--team", "demo"),
                ("run", "launch", "check", "--team", "demo", "--project", "demo"),
            ):
                with self.subTest(args=args):
                    self.assertIn("廃止", self.run_cli("workflow", *args, error=True))
            send.assert_not_called()
        self.assertFalse((self.root / "workspaces/demo/.agokit-trials").exists())

    def test_contacts_use_only_participants(self):
        org = Organization.load(self.root)
        roles = ("author", "audit", "lead", "member", "extra")
        team = Team("demo", dict.fromkeys(roles, "checker-local"), ["secretary"], "secretary")
        inputs = {"author": "author", "members": ["member", "audit"], "chair": "lead"}

        def contacts(operation):
            return directory.participants(org, team, "secretary", "audit", operation, inputs)

        self.assertEqual(set(contacts("meeting")), {"secretary", "lead", "member"})
        self.assertEqual(set(contacts("review")), {"secretary", "author"})
        self.assertEqual(set(contacts("consult")), {"secretary"})
        self.assertEqual(set(contacts("issue")), {"secretary"})

    def test_consult_uses_existing_request(self):
        Path("workflows/relay.py").write_text(
            "async def run(ctx, task):\n    return (await ctx.consult('reviewer', task))['response']\n"
        )

        async def turn(client, dep, cwd, task):
            self.assertEqual(set(client.contacts), {"secretary"})
            prompt = dep.prompt(task, contacts=client.contacts)
            self.assertIn(client.contacts["secretary"], prompt)
            self.assertTrue(prompt.endswith(task))
            client.chunks.append("ok")
            return "end_turn"

        with patch("agokit.dispatch.turn", side_effect=turn) as send:
            result = self.run_cli(
                "workflow",
                "run",
                "relay",
                "work",
                "--team",
                "demo",
                "--project",
                "demo",
                "--by",
                "secretary",
            )
            self.assertEqual(result["response"], "ok")
            self.assertEqual(send.await_count, 1)
        self.assertFalse((self.root / "workspaces/demo/.agokit-trials").exists())

    def test_remote_check_offline(self):
        import sys
        from types import SimpleNamespace

        from agokit.workspace_trial import trial

        def launch(remote, command, project):
            self.assertEqual(project, self.root.name)
            return [sys.executable, *command[1:]], str(self.root)

        target = SimpleNamespace(remote={"name": "mock"})
        with patch("agokit.hosts.launch", side_effect=launch):
            code = trial(target, self.root, "remote", False)
            self.assertTrue(trial(target, self.root, "remote", False, code))
            self.assertFalse(trial(target, self.root, "remote", True, code))
