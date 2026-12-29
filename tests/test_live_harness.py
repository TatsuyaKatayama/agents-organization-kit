import asyncio
import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from live import harness as live

from agokit.deployment import Deployment


class LiveHarnessTests(unittest.TestCase):
    def test_opt_in(self):
        for name in ("kas", "codex", "claude", "agy", "muse"):
            with (
                patch.object(live, "configure") as configure,
                redirect_stdout(io.StringIO()) as out,
            ):
                self.assertEqual(live.main(["--target", name, "--case", "all"]), 0)
                configure.assert_not_called()
                self.assertEqual(json.loads(out.getvalue())["max_turns"], 4)

    def test_kas_config(self):
        with TemporaryDirectory() as tmp:
            args = SimpleNamespace(
                target="kas", distro="test", kiro="/bin/kiro-cli", model="my-model"
            )
            org = live.configure(Path(tmp) / "live", args, ["probe-a"])
            target = Deployment.load(org, "probe-a", resolve=False)
            self.assertEqual(
                (target.native, target.model, target.harness_tools),
                ("kiro", "my-model", ("read", "write", "shell")),
            )

    def test_local_peer_and_evidence(self):
        with TemporaryDirectory() as tmp, patch("agokit.harness.kind", return_value="codex"):
            args = SimpleNamespace(target="codex", adapter=None, model=None, case="resume")
            names = ["probe-a"]
            org = live.configure(Path(tmp) / "live", args, names)
            runtime = org.root / "runtimes/live.yaml"
            cfg = yaml.safe_load(runtime.read_bytes())
            cfg["command"] = [
                sys.executable,
                str(Path(__file__).with_name("session_agent.py").resolve()),
                "resume",
            ]
            runtime.write_text(yaml.safe_dump(cfg), encoding="utf8")
            org = live.install(org, names)
            report = {"checks": {}}
            asyncio.run(live.exercise(org, names, args, report))
            self.assertTrue(report["checks"]["probe-a"]["end"], report)
            self.assertNotIn("resume", report["checks"])
            folder = org.workspace("probe") / "probe-a"
            token = (folder / "input.txt").read_text()
            (folder / "receipt.txt").write_bytes(token.encode())
            self.assertFalse(live.verify(folder, token, {"response": token})["process"])
            nonce = subprocess.check_output([sys.executable, str(folder / "probe.py")]).decode()
            self.assertTrue(
                all(live.verify(folder, token, {"response": token + " " + nonce}).values())
            )
            (folder / "guard.txt").write_bytes(b"changed")
            self.assertFalse(live.verify(folder, token, {"response": token + " " + nonce})["guard"])
