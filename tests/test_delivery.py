from pathlib import Path
from unittest.mock import patch

from test_cli import OrganizationCase

from agokit.ledger import connect
from agokit.organization import Organization
from examples.add_echo import add_echo


class DeliveryTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.name = "checker-local"
        self.definition = Path("deployments/checker-local.yaml")
        self.definition.write_text(self.definition.read_text() + "delivery: true\n")
        Path("skills/base").mkdir()
        Path("skills/base/SKILL.md").write_text("---\nname: base\n---\nBase")
        Path("skills/review/SKILL.md").write_text(
            "---\nname: review\nrequires: [base]\n---\nReview"
        )
        self.key = self.run_cli("setup")["candidate"]
        self.distribute = ("deployment", "distribute", self.name, "--candidate", self.key)
        self.test_cmd = ("deployment", "test", self.name, "--candidate", self.key, "--connect")
        self.apply = ("setup", "--apply", self.key)

    def test_deploy(self):
        preview = self.run_cli(*self.distribute)
        self.assertEqual(
            set(preview["files"]),
            {
                "agents/checker.md",
                "skills/base/SKILL.md",
                "skills/review/SKILL.md",
                "tools/python-version.yaml",
                "environments/local-tools.yaml",
            },
        )
        preview_cmd = "agokit " + " ".join(self.distribute)
        self.assertEqual(
            self.run_cli("setup")["next_actions"], [preview_cmd, preview_cmd + " --apply"]
        )
        with patch("agokit.setup.probes.probe") as probe:
            for mode in ("--connect", "--prompt"):
                error = self.run_cli(*self.test_cmd[:-1], mode, "--test-id", "early", error=True)
                self.assertIn(preview_cmd, error)
            probe.assert_not_called()
        with connect(Organization.load(self.root)) as ledger:
            self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM setup_tests").fetchone()[0], 0)
        root = Path(self.run_cli(*self.distribute, "--apply")["path"])
        self.assertEqual(root, Path(self.run_cli(*self.distribute, "--apply")["path"]))
        self.assertEqual(
            self.run_cli("setup")["next_actions"], ["agokit " + " ".join(self.test_cmd)]
        )
        self.run_cli(*self.test_cmd, "--test-id", "early")
        self.assertEqual(self.run_cli("setup")["next_actions"], ["agokit " + " ".join(self.apply)])
        self.run_cli(*self.apply)
        with patch("subprocess.run", side_effect=AssertionError):
            self.assertEqual(self.run_cli("status")["machines"][self.name]["state"], "ready")
        self.run_cli("start")
        self.run_cli("project", "create", "test")
        ask = ("ask", self.name, "hello", "--project", "test")
        self.assertIn(root.name, self.run_cli(*ask)["response"])
        with connect(Organization.load(self.root)) as ledger:
            ledger.db.execute("UPDATE machine_checks SET at='2020-01-01T00:00:00+00:00'")
        self.assertEqual(self.run_cli("status")["machines"][self.name]["state"], "expired")
        self.assertIn("standby", self.run_cli(*ask, error=True))
        self.run_cli("deployment", "standby", self.name)
        (root / "agents/checker.md").write_text("tampered")
        self.assertIn("配布先", self.run_cli(*ask, error=True))
        self.assertFalse(self.run_cli("deployment", "standby", self.name, exit_code=1)["ok"])

    def test_only_affected_deployment(self):
        Path("agents/other.md").write_text("---\nid: other\nskills: []\n---\nOther")
        Path("deployments/second.yaml").write_text(
            self.definition.read_text().replace("agent: checker", "agent: other")
        )
        key = self.run_cli("setup")["candidate"]
        for name in (self.name, "second"):
            self.run_cli("deployment", "distribute", name, "--candidate", key, "--apply")
            self.run_cli("deployment", "test", name, "--candidate", key, "--connect")
        self.run_cli("setup", "--apply", key)
        Path("skills/base/SKILL.md").write_text("---\nname: base\n---\nRevised")
        plan = self.run_cli("setup")
        self.assertIn(self.name, str(plan["next_actions"]))
        self.assertNotIn("second", str(plan["next_actions"]))
        self.assertTrue(plan["deployments"]["second"]["reuse_delivery"])
        with connect(Organization.load(self.root)) as ledger:
            ledger.db.execute(
                "UPDATE setup_tests SET at='2020-01-01T00:00:00+00:00' WHERE deployment='second'"
            )
        expired = self.run_cli("setup")
        self.assertIn("deployment test second", str(expired["next_actions"]))
        self.assertNotIn("distribute second", str(expired["next_actions"]))

    def test_initial_update(self):
        result = self.run_cli("update")
        self.assertTrue(result["initial"])
        self.assertEqual(result["distributed"], [self.name])
        self.assertEqual(result["tested"], [self.name])
        self.assertEqual(self.run_cli("status")["state"], "closed")
        self.assertEqual(self.run_cli("update")["state"], "unchanged")
        self.assertEqual(self.run_cli("start")["generation"], 1)

    def test_initial_failure(self):
        with patch("agokit.setup.probes.probe", return_value=False):
            self.assertIn("接続確認失敗", self.run_cli("update", error=True))
        self.assertIsNone(Organization.load(self.root).home)
        self.assertTrue(self.run_cli("update")["initial"])

    def test_update_intake(self):
        self.run_cli(*self.distribute, "--apply")
        self.run_cli(*self.test_cmd)
        self.run_cli(*self.apply)
        first = self.run_cli("start")
        self.run_cli("project", "create", "demo")
        approved = self.run_cli(
            "workflow", "run", "request", "pending", "--team", "demo", "--project", "demo"
        )
        self.assertEqual(approved["state"], "approval")
        pending = self.run_cli("status")["pending"]["jobs"]
        self.definition.write_text(self.definition.read_text() + "tools: [python-version]\n")
        with patch("agokit.update.delivery.transfer", side_effect=ValueError("unreachable")):
            self.assertIn("unreachable", self.run_cli("update", error=True))
        restored = self.run_cli("status")
        self.assertEqual(restored["config"], first["config"])
        self.assertEqual(restored["service"]["state"], "ready")
        self.assertEqual(restored["generation"], 2)
        from agokit.intake import activity

        with activity(Organization.load(self.root), "ask", ["busy"]):
            self.assertIn("実行中", self.run_cli("update", error=True))
        self.assertEqual(self.run_cli("status")["generation"], 2)
        updated = self.run_cli("update")
        self.assertTrue(updated["restarted"])
        self.assertEqual(updated["generation"], 3)
        self.assertEqual(self.run_cli("status")["pending"]["jobs"], pending)
        self.assertEqual(self.run_cli("status")["service"]["state"], "ready")
        self.assertNotEqual(first["config"], updated["config"])
        self.assertEqual(self.run_cli("update")["state"], "unchanged")
        self.run_cli("stop", "--wait", "10")
        self.definition.write_text(self.definition.read_text() + "# closed\n")
        self.run_cli("update")
        self.assertEqual(self.run_cli("status")["state"], "closed")

    def test_incremental(self):
        original = self.run_cli(*self.distribute, "--apply")["path"]
        self.run_cli(*self.test_cmd)
        self.run_cli(*self.apply)
        generation = self.run_cli("status")["machines"][self.name]["generation"]
        Path("workflows/simple.py").write_text("async def run(ctx, task): return task")
        with patch("agokit.setup.probes.probe", side_effect=AssertionError):
            plan = self.run_cli("setup")
            key = plan["candidate"]
            self.assertEqual(plan["next_actions"], [f"agokit setup --apply {key}"])
            self.run_cli("setup", "--apply", key)
            self.assertEqual(self.run_cli("status")["machines"][self.name]["path"], original)
            self.assertEqual(
                self.run_cli("status")["machines"][self.name]["generation"], generation
            )
            Path("skills/base/SKILL.md").write_text("---\nname: base\n---\nRevised")
            plan = self.run_cli("setup")
            key = plan["candidate"]
            self.assertIn("deployment distribute", str(plan["next_actions"]))
            self.assertIn("全配置", self.run_cli("setup", "--apply", key, error=True))
            changed = self.run_cli(
                "deployment", "distribute", self.name, "--candidate", key, "--apply"
            )
            self.assertNotEqual(changed["path"], original)
            self.assertEqual(self.run_cli("setup")["next_actions"], [f"agokit setup --apply {key}"])
            self.run_cli("setup", "--apply", key)
            self.assertEqual(self.run_cli("status")["machines"][self.name]["path"], changed["path"])
            Path("workflows/simple.py").write_text("async def run(ctx, task): return 1")
            key = self.run_cli("setup")["candidate"]
            (Path(changed["path"]) / "agents/checker.md").write_text("tampered")
            self.assertIn("配布先", self.run_cli("setup", "--apply", key, error=True))
        self.definition.write_text(self.definition.read_text() + "model: another\n")
        self.assertNotIn("reuse_test", self.run_cli("setup")["deployments"][self.name])

    def test_failed_delivery_does_not_unlock_probe(self):
        actions = self.run_cli("setup")["next_actions"]
        with patch("agokit.delivery.transfer", side_effect=ValueError("unavailable")):
            self.run_cli(*self.distribute, "--apply", error=True)
        self.assertEqual(self.run_cli("setup")["next_actions"], actions)
        self.run_cli(*self.distribute, "--apply")
        with (
            patch("agokit.delivery.transfer", side_effect=ValueError("sensitive")),
            patch("agokit.setup.probes.probe") as probe,
        ):
            failed = self.run_cli(*self.test_cmd, exit_code=1)
            probe.assert_not_called()
        self.assertNotIn("sensitive", str(failed))
        self.assertEqual(failed["next_actions"], actions)
        self.assertEqual(self.run_cli("setup")["next_actions"], actions)
        self.assertIn("配布成功記録", self.run_cli(*self.test_cmd, error=True))

    def test_receipt_scope(self):
        self.run_cli(*self.distribute, "--apply")
        Path("deployments/second.yaml").write_text(self.definition.read_text())
        key = self.run_cli("setup")["candidate"]
        self.assertNotEqual(key, self.key)
        for name in (self.name, "second"):
            self.assertIn(
                "配布成功記録",
                self.run_cli(
                    "deployment", "test", name, "--candidate", key, "--connect", error=True
                ),
            )
            self.run_cli("deployment", "distribute", name, "--candidate", key, "--apply")

    def test_partial(self):
        Path("deployments/second.yaml").write_text(self.definition.read_text())
        key = self.run_cli("setup")["candidate"]
        for name in (self.name, "second"):
            deploy = ("deployment", "distribute", name, "--candidate", key, "--apply")
            root = Path(self.run_cli(*deploy)["path"])
            self.run_cli("deployment", "test", name, "--candidate", key, "--connect")
            if name == self.name:
                self.assertIn("全配置", self.run_cli("setup", "--apply", key, error=True))
        (root / "unexpected").write_text("extra")
        self.assertIn("配布先", self.run_cli("setup", "--apply", key, error=True))
        self.assertNotIn("generation", self.run_cli("status"))

    def test_registered_host(self):
        Path("hosts").mkdir(exist_ok=True)
        Path("hosts/lan.yaml").write_text(
            "alias: compute\naddress: 192.168.0.6\nnetwork: 192.168.0.0/24\nuser: worker\nport: 22\nroot: /work\n"
        )
        self.run_cli(
            "runtime",
            "add",
            "kas",
            "--command",
            "wsl.exe",
            "--distribution",
            "Ubuntu",
            "--exec",
            "/bin/kiro-cli",
            "acp",
        )
        rows = self.run_cli("deployment", "hosts", "--draft")
        self.assertEqual(rows[1]["address"], "192.168.0.6")
        self.assertEqual(rows[2]["distribution"], "Ubuntu")
        self.run_cli("runtime", "add", "linux", "--command", "/bin/agent", "acp")
        args = (
            "deployment",
            "add",
            "remote",
            "--agent",
            "checker",
            "--runtime",
            "linux",
            "--delivery",
            "--tool",
            "python-version",
            "--host",
        )
        self.run_cli(*args, "missing", error=True)
        self.run_cli(*args, "lan")
        plan = self.run_cli("setup")
        self.assertIn("deployment distribute remote", str(plan["next_actions"]))
        result = self.run_cli(
            "deployment", "distribute", "remote", "--candidate", plan["candidate"]
        )
        self.assertIn("tools/python-version.yaml", result["files"])
        self.assertEqual(result["host"], "lan")
        self.assertNotIn("hosts/lan.yaml", result["files"])
