"""Offline native deployment and ACP handoff tests."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_cli import OrganizationCase

from agokit import delivery, harness
from agokit.deployment import Deployment
from agokit.organization import Organization
from examples.add_echo import add_echo


class NativeTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.name = "checker-local"
        with Path("deployments/checker-local.yaml").open("a") as definition:
            definition.write("delivery: true\n")

    def test_management_references_are_files_only(self):
        from agokit.starter import GUIDE_DIR, guide_sources

        path = Path("deployments/checker-local.yaml")
        path.write_text(path.read_text().replace("agent: checker", "agent: secretary"))
        org = Organization.load(self.root)
        target = Deployment.load(org, self.name)
        self.assertEqual(list(target.skills), ["agokit-management"])
        self.assertLess(len(target.prompt("hello")), 2500)
        self.assertNotIn("outline.json", target.prompt("hello"))
        for native in (None, "codex", "kiro"):
            with self.subTest(native=native), patch("agokit.harness.kind", return_value=native):
                key = self.run_cli("setup")["candidate"]
                deployed = self.run_cli(
                    "deployment", "distribute", self.name, "--candidate", key, "--apply"
                )
                dest = Path(deployed["path"])
                if native:
                    dest = dest / ".agents"
                for topic in guide_sources():
                    name = GUIDE_DIR + topic + ".md"
                    self.assertEqual((dest / name).read_bytes(), Path(name).read_bytes())

    def test_recognition(self):
        self.assertEqual(
            harness.kind(
                ["node.exe", r"C:\node_modules\@agentclientprotocol\codex-acp\dist\index.js"]
            ),
            "codex",
        )
        self.assertEqual(harness.kind(["codex-acp"]), "codex")
        self.assertEqual(
            harness.kind(["wsl.exe", "-d", "test", "-e", "/bin/kiro-cli", "acp"]), "kiro"
        )
        self.assertIsNone(harness.kind(["echo", "codex-acp"]))

    def test_remote_role_directories(self):
        key = "b" * 64
        local = Path("workspaces/demo")
        cmd = ["wsl.exe", "-d", "test", "-e", "/bin/kiro-cli", "acp"]
        target = SimpleNamespace(remote=None, command=cmd)
        with patch("agokit.wsl._query", return_value="/mnt/c/案件 A/demo") as translate:
            root = harness.project_path(target, local)
            argv, cwd = harness.launch_role(target, root, "/home/user/.agokit-assets/" + key)
            self.assertEqual(argv[4], cwd)
            self.assertEqual(cwd, "/mnt/c/案件 A/demo/.agokit-roles/" + key[:24])
            translate.assert_called_once()
        target.remote = {"root": "/srv/projects"}
        target.command = ["/bin/kiro-cli", "acp"]
        with patch(
            "agokit.hosts.launch", return_value=(["ssh", "host", "command"], "/srv/projects/probe")
        ):
            root = harness.project_path(target, local)
            argv, cwd = harness.launch_role(target, root, "/srv/projects/.agokit-assets/" + key)
            self.assertEqual(cwd, "/srv/projects/demo/.agokit-roles/" + key[:24])
            self.assertEqual(argv[-1], f"cd {cwd} && exec /bin/kiro-cli acp")

    @patch("agokit.harness.kind", return_value="codex")
    def test_native_delivery_and_prompt(self, _):
        key = self.run_cli("setup")["candidate"]
        deployed = self.run_cli(
            "deployment", "distribute", self.name, "--candidate", key, "--apply"
        )
        root = Path(deployed["path"])
        self.assertIn("確認する", (root / "AGENTS.md").read_text(encoding="utf8"))
        self.assertIn(
            "判定手順", (root / ".agents/skills/review/SKILL.md").read_text(encoding="utf8")
        )
        self.run_cli("deployment", "test", self.name, "--candidate", key, "--connect")
        self.run_cli("setup", "--apply", key)
        self.run_cli("start")
        self.run_cli("project", "create", "demo")
        cmd = ("ask", self.name, "case input", "--project", "demo")
        with patch("agokit.delivery.transfer", wraps=delivery.transfer) as transfer:
            reply = self.run_cli(*cmd)["response"]
            self.assertEqual(transfer.call_count, 1)
        self.assertIn("case input", reply)
        self.assertIn("workspace=" + root.name[:24], reply)
        self.assertNotIn("確認する", reply)
        self.assertNotIn("合否", reply)
        view = Path("workspaces/demo/.agokit-roles") / root.name[:24]
        (view / "AGENTS.md").write_text("tampered")
        with patch("agokit.dispatch.spawn_agent_process") as launch:
            self.run_cli(*cmd, error=True)
            launch.assert_not_called()

    @patch("agokit.harness.kind", return_value="kiro")
    def test_mismatched_role_stops_before_prompt(self, _):
        org = Organization.load(self.root)
        target = Deployment.load(org, self.name)
        rendered = dict(harness.files(org.root, target, "kiro"))
        agent = json.loads(rendered[".kiro/agents/agokit-checker.json"])
        self.assertEqual(agent["resources"], ["skill://review"])
        self.assertEqual(target.prompt("work"), "work")
        conn = AsyncMock()
        conn.new_session.return_value = SimpleNamespace(
            modes=SimpleNamespace(current_mode_id="other")
        )
        with self.assertRaisesRegex(ValueError, "担当モード"):
            asyncio.run(harness.new_session(conn, "/project", target, native=target.native))
        conn.new_session.assert_awaited_once_with(
            cwd="/project", mcp_servers=[], kiro={"modeId": "agokit-checker"}
        )
        conn.prompt.assert_not_called()
