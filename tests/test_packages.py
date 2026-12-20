import json
import zipfile
from contextlib import chdir
from pathlib import Path

from test_cli import OrganizationCase

from agokit.packages import manifest
from examples.add_echo import add_echo


class DistributionTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.one = self.root.parent / "v1.zip"
        self.two = self.root.parent / "v2.zip"
        self.dest = self.root.parent / "consumer"
        self.run_cli("init", str(self.dest))
        self.start()
        self.info = self.run_cli("package", "build", "demo", str(self.one))
        self.skill = Path("skills/review/SKILL.md")

    def test_minimal_portable_archive(self):
        keys = self.info["files"]
        self.assertIn("workflows/request.py", keys)
        self.assertIn(self.skill.as_posix(), keys)
        self.assertIn("tests/demo.yaml", keys)
        self.assertIn("tools/python-version.yaml", keys)
        self.assertIn("workflows/request.dependencies.yaml", keys)
        self.assertIn("workflows/contract.dependencies.yaml", keys)
        self.assertEqual(len(keys), 14)
        self.assertNotIn("agents/secretary.md", keys)
        self.assertNotIn(".agokit/management.db", keys)
        self.run_cli("package", "build", "demo", str(self.two))
        self.assertEqual(self.one.read_bytes(), self.two.read_bytes())
        with chdir(self.dest):
            self.run_cli("package", "install", str(self.one))
            self.assertEqual(len(self.run_cli("team", "list")), 1)
            self.assertEqual(self.run_cli("job", "list"), [])

    def test_update_and_restore(self):
        old = self.skill.read_bytes()
        self.skill.write_bytes(old + b"\nnew rule")
        self.run_cli("package", "build", "demo", str(self.two))
        with chdir(self.dest):
            self.run_cli("package", "install", str(self.one))
            self.run_cli("package", "install", str(self.two), error=True)
            self.run_cli("package", "install", str(self.two), "--update")
            self.assertTrue(self.skill.read_bytes().endswith(b"new rule"))
            self.run_cli("package", "restore", "demo")
            self.assertEqual(self.skill.read_bytes(), old)
            self.skill.write_bytes(old + b"\nlocal")
            self.run_cli("package", "install", str(self.two), "--update", error=True)
            self.assertTrue(self.skill.read_bytes().endswith(b"local"))

    def test_updating_one_team_preserves_another_teams_shared_skill(self):
        second = self.root.parent / "second.zip"
        Path("teams/second.yaml").write_bytes(Path("teams/demo.yaml").read_bytes())
        self.run_cli("package", "build", "second", str(second))
        original = self.skill.read_bytes()
        self.skill.write_bytes(original + b"\nchanged rule")
        Path("workflows/request.py").write_text("unexpected change", encoding="utf-8")
        self.run_cli("package", "build", "demo", str(self.two))
        with chdir(self.dest):
            self.run_cli("package", "install", str(self.one))
            self.run_cli("package", "install", str(second))
            previous = Path("workflows/request.py").read_bytes()
            message = self.run_cli("package", "install", str(self.two), "--update", error=True)
            self.assertIn("競合", message)
            self.assertEqual(self.skill.read_bytes(), original)
            self.assertEqual(Path("workflows/request.py").read_bytes(), previous)
            self.assertEqual(Path(".agokit/packages/demo.zip").read_bytes(), self.one.read_bytes())
            self.assertEqual(len(self.run_cli("team", "list")), 2)

    def test_checksum_and_traversal(self):
        with zipfile.ZipFile(self.one) as archive:
            data = {p: archive.read(p) for p in archive.namelist() if p != "manifest.json"}
        for rewrite in (False, True):
            data["skills/../../escape.txt"] = b"outside"
            info = manifest("demo", data) if rewrite else self.info
            with zipfile.ZipFile(self.two, "w") as out:
                out.writestr("manifest.json", json.dumps(info))
                for name, content in data.items():
                    out.writestr(name, content)
            with chdir(self.dest):
                self.run_cli("package", "install", str(self.two), error=True)
                self.assertFalse((self.dest.parent / "escape.txt").exists())
                self.assertFalse(Path("teams/demo.yaml").exists())
