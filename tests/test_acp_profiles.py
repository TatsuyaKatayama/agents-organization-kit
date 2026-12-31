"""Exercise real distribution and ACP framing with a local, non-billable peer."""

import sys
from pathlib import Path
from unittest.mock import patch

import yaml
from test_cli import OrganizationCase

from agokit import harness
from agokit.deployment import Deployment
from agokit.organization import Organization
from examples.add_echo import add_echo

COMMANDS = {
    "kiro": ["kiro-cli", "acp"],
    "codex": ["codex-acp"],
    "claude": ["claude-agent-acp"],
    "muse": ["muse", "acp", "--trust-workspace"],
    "agy": ["agy", "acp"],
}


class ProfileTests(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        with Path("deployments/checker-local.yaml").open("a") as f:
            f.write("delivery: true\n")

    def test_commands(self):
        for native, (exe, *args) in COMMANDS.items():
            with self.subTest(native=native):
                for cmd in (
                    [exe, *args],
                    [rf"C:\Tools\{exe}.exe", *args],
                    ["wsl.exe", "-d", "test", "--exec", "/bin/" + exe, *args],
                ):
                    self.assertEqual(harness.kind(cmd), native)
        self.assertEqual(harness.kind(["antigravity", "acp"]), "agy")
        self.assertEqual(harness.kind(["node", "/opt/claude-agent-acp/dist/index.js"]), "claude")
        for argv in (
            ["agy"],
            ["muse", "chat"],
            ["claude"],
            ["codex"],
            ["node", "/opt/claude-agent-acp-old/index.js"],
        ):
            self.assertIsNone(harness.kind(argv))

    def test_muse_requires_explicit_trust_only_for_native_delivery(self):
        org = Organization.load(self.root)
        with patch("agokit.deployment.command", return_value=["muse", "acp"]):
            with self.assertRaisesRegex(ValueError, "trust-workspace"):
                Deployment.load(org, "checker-local")
            path = Path("deployments/checker-local.yaml")
            path.write_text(path.read_text().replace("delivery: true", "delivery: false"))
            self.assertIsNone(Deployment.load(org, "checker-local").native)

    def exercise(self, native):
        peer = Path(__file__).with_name("session_agent.py").resolve()
        mode = "load" if native == "kiro" else "resume"
        cmd = [sys.executable, str(peer), mode, native, *COMMANDS[native][1:]]
        Path("runtimes/echo.yaml").write_text(
            yaml.safe_dump({"protocol": "acp", "transport": "stdio", "command": cmd}),
            encoding="utf8",
        )
        # Only replace executable recognition. The peer runs over real stdio.
        with patch("agokit.harness.kind", return_value=native):
            self.run_cli("workflow", "create", "route", "--team", "demo", "--step", "reviewer")
            key = self.run_cli("setup")["candidate"]
            name = "checker-local"
            d = self.run_cli("deployment", "distribute", name, "--candidate", key, "--apply")
            root = Path(d["path"])
            self.assertTrue(
                self.run_cli("deployment", "test", name, "--candidate", key, "--connect")["ok"]
            )
            self.run_cli("setup", "--apply", key)
            self.run_cli("start")
            self.run_cli("project", "create", "demo")
            first = self.run_cli("ask", name, "first", "--project", "demo")
            self.assertIn("first", first["response"])
            self.assertNotIn("Interim note.", first["response"])
            events = self.run_cli("session", "history", "--project", "demo", "--body")
            self.assertEqual(events[-2]["kind"], "progress")
            self.assertEqual(events[-1]["selection"]["method"], "tool_boundary")
            self.assertNotIn("確認する", first["response"])
            self.assertNotIn("判定手順", first["response"])
            reply = self.run_cli("session", "resume", str(first["session"]), "again")
            self.assertEqual((reply["mode"], reply["response"]), (mode, "restored"))
            self.assertEqual(self.run_cli("usage")["turns_with_tokens"], 2)
            flow = self.run_cli(
                "workflow", "run", "route", "inspect", "--team", "demo", "--project", "demo"
            )
            self.assertIn("inspect", flow["response"])
            self.assertNotIn("判定手順", flow["response"])
            calls = self.run_cli("usage", "--tools")["tools"]
            self.assertEqual(sum(c["completed"] for c in calls if c["kind"] == "read"), 3)
            view = Path("workspaces/demo/.agokit-roles") / root.name[:24]
            skill = next(view.rglob("SKILL.md"))
            skill.write_text("tampered")
            with patch("agokit.dispatch.spawn_agent_process") as launch:
                self.run_cli("ask", name, "again", "--project", "demo", error=True)
                launch.assert_not_called()

    def test_agy(self):
        self.exercise("agy")

    def test_muse(self):
        self.exercise("muse")

    def test_claude(self):
        self.exercise("claude")

    def test_codex(self):
        self.exercise("codex")

    def test_kiro(self):
        self.exercise("kiro")
