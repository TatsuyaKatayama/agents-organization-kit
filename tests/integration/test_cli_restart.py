"""Every command starts a new Python process, as it would from a secretary's CLI."""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from examples.add_echo import add_echo


class RestartTest(unittest.TestCase):
    def command(self, cwd, *args):
        process = subprocess.run(
            [sys.executable, "-m", "agokit", "--json", *args],
            cwd=cwd,
            check=False,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        return json.loads(process.stdout)

    def test_find_pending_work_and_decide_from_workspace_after_restart(self):
        base = Path(self.enterContext(TemporaryDirectory()))
        root = base / "実験 チーム"
        self.command(base, "init", str(root))
        add_echo(root)
        self.command(root, "project", "create", "case")
        run = self.command(
            root,
            "workflow",
            "run",
            "request",
            "引き継ぎ確認",
            "--team",
            "demo",
            "--project",
            "case",
        )
        self.assertIn("引き継ぎ確認", run["response"])
        cwd = root / "workspaces/case"
        waiting = self.command(cwd, "job", "list", "--state", "approval")
        self.assertEqual([job["id"] for job in waiting], [run["job"]])
        self.command(
            cwd,
            "workflow",
            "decide",
            str(run["job"]),
            "accept",
            "--by",
            "secretary",
            "--reason",
            "再開後に確認",
        )
        status = self.command(root, "status")
        self.assertEqual(status["jobs"], {"completed": 3})
        self.assertEqual(status["open_sessions"], 0)
        history = self.command(cwd, "job", "show", str(run["job"]))
        self.assertEqual(history["votes"][0]["role"], "secretary")
        self.assertEqual(history["events"][-1]["note"], "再開後に確認")
