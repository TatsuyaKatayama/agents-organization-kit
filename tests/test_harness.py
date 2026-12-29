"""Offline native deployment and ACP handoff tests."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_cli import OrganizationCase

from agokit import delivery, harness, probes
from agokit.deployment import Deployment
from agokit.ledger import connect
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
        for native in (None, "codex", "kiro", "agy", "claude"):
            with self.subTest(native=native), patch("agokit.harness.kind", return_value=native):
                key = self.run_cli("setup")["candidate"]
                deployed = self.run_cli(
                    "deployment", "distribute", self.name, "--candidate", key, "--apply"
                )
                dest = Path(deployed["path"])
                if native:
                    dest = dest / (".claude" if native == "claude" else ".agents")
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
        self.assertEqual(agent["tools"], ["@builtin"])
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

    @patch("agokit.harness.kind", return_value="kiro")
    def test_kiro_access_manifest(self, _):
        org = Organization.load(self.root)
        path = Path("deployments/checker-local.yaml")
        original = path.read_text()
        default = self.run_cli("setup")
        self.assertEqual(default["deployments"][self.name]["harness_tools"], ["@builtin"])
        # A candidate created before harness_tools was displayed cannot widen access.
        del default["deployments"][self.name]["harness_tools"]
        with connect(org) as ledger:
            ledger.db.execute(
                "UPDATE setup_plans SET report=? WHERE id=?",
                (json.dumps(default), default["candidate"]),
            )
        with patch("agokit.delivery.transfer") as transfer:
            error = self.run_cli(
                "deployment",
                "distribute",
                self.name,
                "--candidate",
                default["candidate"],
                "--apply",
                error=True,
            )
            self.assertIn("公開ツール", error)
            transfer.assert_not_called()
        for tools in ([], ["read"], ["read", "write", "shell"]):
            path.write_text(original + "harness: {tools: " + json.dumps(tools) + "}\n")
            candidate = self.run_cli("setup")["candidate"]
            self.assertNotEqual(candidate, default["candidate"])
            result = self.run_cli(
                "deployment", "distribute", self.name, "--candidate", candidate, "--apply"
            )
            self.assertEqual(result["harness_tools"], tools)
            role = Path(result["path"]) / ".kiro/agents/agokit-checker.json"
            self.assertEqual(json.loads(role.read_bytes())["tools"], tools)
        for bad in [
            "null",
            "{tool: [read]}",
            "{tools: read}",
            "{tools: [read, read]}",
            "{tools: ['*']}",
            "{tools: ['@builtin', read]}",
        ]:
            path.write_text(original + "harness: " + bad + "\n")
            with self.assertRaisesRegex(ValueError, "harness"):
                Deployment.load(org, self.name)

    def test_unsupported_harness(self):
        path = Path("deployments/checker-local.yaml")
        for enabled in ("true", "false"):
            path.write_text(
                f"agent: checker\nhost: local\nruntime: echo\ndelivery: {enabled}\nharness: {{tools: [read]}}\n"
            )
            with self.assertRaisesRegex(ValueError, "harness"):
                Deployment.load(Organization.load(self.root), self.name)

    def test_kiro_workspace(self):
        conn = AsyncMock()
        conn.new_session.return_value = SimpleNamespace(
            modes=SimpleNamespace(current_mode_id="agokit-checker")
        )
        asyncio.run(
            harness.new_session(
                conn, "/role", SimpleNamespace(agent="checker"), native="kiro", project="/work"
            )
        )
        conn.new_session.assert_awaited_once_with(
            cwd="/role",
            mcp_servers=[],
            kiro={"modeId": "agokit-checker"},
            additional_directories=["/work"],
        )

    @patch("agokit.harness.kind", return_value="kiro")
    def test_workspace_trial_uses_staged_kiro_role(self, _):
        org = Organization.load(self.root)
        target = Deployment.load(org, self.name)
        self.run_cli("project", "create", "demo")
        staged = str(self.root / "stage")
        conn = AsyncMock()
        conn.initialize.return_value = SimpleNamespace(protocol_version=probes.PROTOCOL_VERSION)
        conn.new_session.return_value = SimpleNamespace(
            session_id="s", modes=SimpleNamespace(current_mode_id="agokit-checker")
        )

        async def select(conn, info, session, client, target):
            client.usage["model"] = {}

        with (
            patch("agokit.probes.spawn_agent_process") as spawn,
            patch("agokit.probes.models.select", select),
            patch("agokit.setup.SetupService.workspace_trial", return_value={}) as trial,
        ):
            spawn.return_value.__aenter__.return_value = (conn, None)
            asyncio.run(probes.probe_workspace(org, target, "demo", "trial", asset_path=staged))
            self.assertEqual(spawn.call_args.kwargs["cwd"], Path(staged))
            project = str(org.workspace("demo"))
            self.assertEqual(trial.call_args.args[-1].cwd, project)
            conn.new_session.assert_awaited_once_with(
                cwd=staged,
                mcp_servers=[],
                kiro={"modeId": "agokit-checker"},
                additional_directories=[project],
            )
