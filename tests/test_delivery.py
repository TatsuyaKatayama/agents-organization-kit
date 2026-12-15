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
        self.assertFalse(self.run_cli(*self.test_cmd, exit_code=1)["ok"])
        root = Path(self.run_cli(*self.distribute, "--apply")["path"])
        self.assertEqual(root, Path(self.run_cli(*self.distribute, "--apply")["path"]))
        self.run_cli(*self.test_cmd)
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
