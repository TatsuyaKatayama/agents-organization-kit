import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from test_cli import OrganizationCase

from agokit import collection, output_probe
from agokit.library_adapters import collect_turn
from agokit.organization import Organization
from examples.add_echo import add_echo


class Files(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.org = SimpleNamespace(workspace=lambda project: self.root)

    def test_changes(self):
        root = self.root
        files = {"old": False, "new": True, "binary": False, "absent": True}
        (root / "old").write_text("same")
        (root / "binary").write_bytes(b"old")
        before = output_probe.snapshot(root, files)
        (root / "old").touch()
        (root / "binary").write_bytes(b"\0ab")
        (root / "new").write_bytes(("a" * 1048575 + "試験").encode())
        after = output_probe.snapshot(root, files)
        rows = collection.compare(
            [
                {"path": "old"},
                {"path": "new", "target_chars": 20},
                {"path": "binary", "target_bytes": 3},
                {"path": "absent"},
            ],
            before,
            after,
        )
        self.assertEqual([r["state"] for r in rows], ["unchanged", "created", "updated", "missing"])
        self.assertEqual(rows[1]["chars"], 1048577)
        self.assertTrue(rows[1]["over_target"])
        self.assertFalse(rows[2]["over_target"])

    def test_rejected(self):
        (self.root / "x").write_bytes(b"x")
        os.link(self.root / "x", self.root / "y")
        names = [
            "x",
            "y",
            "../x",
            "C:/x",
            "/x",
            ".git/config",
            ".GIT/config",
            ".agokit-roles/r/file",
            "a\\b",
            "./x",
        ]
        rows = output_probe.snapshot(self.root, dict.fromkeys(names, False))
        self.assertTrue(all(v["state"] == "invalid" for v in rows.values()))

    def test_remote_probe(self):
        target = SimpleNamespace(remote={"root": "/probe"})

        def launch(remote, cmd, project):
            return [sys.executable, *cmd[1:]], str(self.root)

        (self.root / "計算").write_bytes(b"secret-data")
        with patch("agokit.hosts.launch", side_effect=launch):
            rows = collection.snapshot(self.org, target, "demo", [{"path": "計算"}])
            self.assertEqual(rows["計算"]["bytes"], 11)
            self.assertNotIn("secret-data", str(rows))
        rows["計算"]["path"] = "unexpected"
        with (
            patch("agokit.hosts.launch", side_effect=launch),
            patch(
                "agokit.collection.subprocess.run",
                return_value=SimpleNamespace(stdout=json.dumps(rows)),
            ),
        ):
            rejected = collection.snapshot(self.org, target, "demo", [{"path": "計算"}])
            self.assertEqual(rejected["計算"], {"state": "unavailable"})
        with patch("agokit.hosts.launch", side_effect=OSError):
            rows = collection.snapshot(self.org, target, "demo", [{"path": "計算"}])
            self.assertEqual(rows["計算"]["state"], "unavailable")


class OutputWorkflow(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.run_cli("project", "create", "demo")
        self.org = Organization.load(self.root)

    def test_once(self):
        for result, extra, n in [
            ("completed", {}, 2),
            ("blocked", {}, 1),
            ("waiting", {}, 1),
            ("completed", {"resubmit": False}, 1),
        ]:
            calls = []

            async def send(text, source=None, calls=calls, result=result):
                calls.append(source)
                return {
                    "response": "提出: absent",
                    "stop_reason": "end_turn",
                    "job": 1,
                    "session": 7,
                    "work_result": result,
                }

            reply = asyncio.run(
                collect_turn(
                    self.org,
                    "checker-local",
                    "demo",
                    {"outputs": ["absent"], **extra},
                    "task",
                    send,
                )
            )
            self.assertEqual(calls, [None, 7][:n])
            self.assertEqual(reply["collection"]["files"][0]["state"], "missing")

    def test_real_workflow(self):
        async def turn(client, dep, cwd, task):
            from agokit.ledger import connect

            client.external_id = client.restore_id or "original"
            with connect(self.org) as db:
                db.bind_acp(client.session, client.external_id)
            if client.restore_id:
                self.assertEqual(client.restore_id, "original")
                self.assertNotIn("original-work", task)
                self.assertIn("再実行せず", task)
                self.assertNotIn("a.md", task)
                (cwd / "b.md").write_bytes(b"OK")
                client.chunks.append("submitted")
            else:
                self.assertIn("original-work", task)
                self.assertIn("src.md", task)
                (cwd / "a.md").write_bytes("完成".encode())
                client.chunks.append("提出: b.md")
            return "end_turn"

        Path("workflows/outputs.py").write_text(
            """import json
async def run(ctx,task):
    reply=await ctx.instruct("reviewer",task,inputs=["src.md"],outputs=[{"path":"a.md","target_chars":1},"b.md"])
    return json.dumps(reply)
""",
            encoding="utf8",
        )
        with patch("agokit.dispatch.turn", turn):
            r = self.run_cli(
                "workflow", "run", "outputs", "original-work", "--team", "demo", "--project", "demo"
            )
        report = json.loads(r["response"])
        self.assertEqual(report["outputs"], ["a.md", "b.md"])
        self.assertEqual(report["uncollected_outputs"], [])
        self.assertTrue(report["collection"]["files"][0]["over_target"])
        self.assertIn("resubmission", report["collection"])
        self.assertEqual(report["session"], report["collection"]["resubmission"]["session"])
        self.assertEqual(report["session"], r["sessions"]["reviewer"])
        self.assertNotEqual(report["session"], report["initial_session"])
        self.assertEqual(len(self.run_cli("job", "list")), 3)
