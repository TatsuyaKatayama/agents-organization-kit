from pathlib import Path
from unittest.mock import patch

from test_cli import OrganizationCase

from agokit.execution import OnHold
from agokit.organization import Organization
from agokit.setup import SetupService
from examples.add_echo import add_echo


class SetupTest(OrganizationCase):
    def test_secretary(self):
        directory = self.root.parent / "new"
        plan = self.run_cli("setup", str(directory))
        self.assertFalse(plan["deployments"])
        self.assertEqual(plan, self.run_cli("setup", str(directory)))
        service = SetupService(Organization.load(directory))
        self.assertEqual(service.apply(plan["candidate"])["state"], "closed")
        self.assertEqual(Organization.load(directory).base, directory)

    def test_candidate_probe(self):
        add_echo(self.root)
        plan = self.run_cli("setup")
        key = plan["candidate"]
        args = ("deployment", "test", "checker-local", "--candidate", key)
        self.assertNotIn("deployment distribute", str(plan["next_actions"]))
        with patch("agokit.setup.delivery.transfer") as transfer:
            result = self.run_cli(*args, "--connect", "--test-id", "first")
            transfer.assert_not_called()
        self.assertTrue(result["ok"])
        self.assertNotIn("guidance", result)
        self.assertIn("課金", self.run_cli(*args, "--prompt", error=True))
        with patch("agokit.probes.probe") as probe:
            self.assertTrue(self.run_cli(*args, "--connect", "--test-id", "first")["ok"])
            probe.assert_not_called()
        org = Organization.load(self.root)
        service = SetupService(org)
        with (
            patch("agokit.probes.executable_hash", return_value="different"),
            self.assertRaises(OnHold),
        ):
            service.apply(key)
        self.assertEqual(service.apply(key)["activated"], ["checker-local"])
        self.assertEqual(self.run_cli("status")["state"], "closed")
        active = Organization.load(self.root)
        self.assertEqual(active.root.name, plan["config"])
        Path("skills/review/SKILL.md").write_text("new")
        self.assertNotEqual(
            (active.root / "skills/review/SKILL.md").read_text(encoding="utf8"), "new"
        )

    def test_changed_snapshot(self):
        plan = self.run_cli("setup")
        path = Path(".agokit/versions") / plan["config"] / "agents/secretary.md"
        path.write_text("changed")
        with self.assertRaisesRegex(ValueError, "保存時"):
            SetupService(Organization.load(self.root)).apply(plan["candidate"])

    def test_wsl_launcher_releases_temporary_folder(self):
        import asyncio
        from unittest.mock import AsyncMock, Mock

        from agokit.probes import probe

        target = Mock(
            model=None,
            remote=None,
            command=["wsl.exe", "--distribution", "Ubuntu", "--exec", "/bin/kiro"],
        )
        conn = AsyncMock()
        conn.initialize.return_value.protocol_version = 1
        conn.new_session.return_value.session_id = "fresh"
        with (
            patch("agokit.probes.spawn_agent_process") as spawn,
            patch("agokit.probes.wsl.launch") as launcher,
        ):
            spawn.return_value.__aenter__.return_value = (conn, None)
            launcher.return_value = (target.command, "/tmp/test")
            self.assertTrue(asyncio.run(probe(target, "connect", self.fail)))
            folder = launcher.call_args.args[1]
            self.assertEqual(spawn.call_args.kwargs["cwd"], folder.parent)
            self.assertFalse(folder.exists())
            conn.prompt.assert_not_awaited()

    def test_wsl_plan(self):
        add_echo(self.root)
        Path("setup.yaml").write_text("""kas:
  kas-wsl:
    agent: checker
    distribution: Ubuntu
    executable: /home/example/bin/kiro-cli
    delivery: true
    harness: {tools: [read]}
teams:
  qa:
    roles: {reviewer: checker}
""")
        with patch("subprocess.run") as spawn:
            plan = self.run_cli("setup")
            spawn.assert_not_called()
        self.assertEqual(plan["deployments"]["kas-wsl"]["harness_tools"], ["read"])
        self.assertEqual(plan["deployments"]["kas-wsl"]["host"], "local")
        self.assertIn("qa", plan["held"])
