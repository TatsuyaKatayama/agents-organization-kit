import sys
from pathlib import Path

import yaml
from test_cli import OrganizationCase

from examples.add_echo import add_echo


class EnvironmentTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.run_cli("project", "create", "demo")

    def test_probe_and_run(self):
        tool = Path("tools/python-version.yaml")
        config = {
            "command": [sys.executable, "-c", "import os;print(os.path.basename(os.getcwd()))"],
            "probe": [sys.executable, "--version"],
            "expect": "Python 3.",
        }
        tool.write_text(yaml.safe_dump(config), encoding="utf-8")
        checked = self.run_cli("deployment", "check", "checker-local", "--probe")
        self.assertTrue(checked["ok"])
        self.assertEqual(checked["tools"], ["python-version"])
        args = ("tool", "run", "checker-local", "python-version", "--project", "demo")
        self.assertEqual(self.run_cli(*args)["output"], "demo")
        config["expect"] = "incompatible"
        tool.write_text(yaml.safe_dump(config), encoding="utf-8")
        self.run_cli(*args, error=True)
        self.assertEqual(self.run_cli("status")["jobs"], {"completed": 1, "failed": 1})

    def test_deny_unknown_and_missing_tools(self):
        self.run_cli("tool", "run", "checker-local", "other", "--project", "demo", error=True)
        Path("tools/python-version.yaml").write_text(
            "command: [missing-binary-agokit-999]", encoding="utf-8"
        )
        self.run_cli("ask", "checker-local", "test", "--project", "demo", error=True)
        self.assertEqual(self.run_cli("session", "list"), [])

    def test_nonzero_exit_and_timeout_are_distinct(self):
        for script, state in [
            ("raise SystemExit(7)", "failed"),
            ("import time; time.sleep(30)", "unknown"),
        ]:
            with self.subTest(state=state):
                config = {"command": [sys.executable, "-c", script]}
                Path("tools/python-version.yaml").write_text(
                    yaml.safe_dump(config), encoding="utf-8"
                )
                args = ("tool", "run", "checker-local", "python-version", "--project", "demo")
                if state == "unknown":
                    self.assertIn("時間切れ", self.run_cli(*args, "--timeout", "1", error=True))
                else:
                    result = self.run_cli(*args, exit_code=1)
                    self.assertEqual(result["exit_code"], 7)
                    self.assertFalse(result["ok"])
                self.assertEqual(self.run_cli("job", "list")[-1]["state"], state)
                self.assertEqual(self.run_cli("status")["open_sessions"], 0)
