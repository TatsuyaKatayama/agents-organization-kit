import json
import sqlite3
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from agokit.cli import main


class OrganizationCase(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(chdir(tmp))
        self.root = Path(tmp).resolve() / "解析組織"
        self.run_cli("init", str(self.root))
        self.enterContext(chdir(self.root))
        self.addCleanup(self.close_worker)

    def close_worker(self):
        from agokit.operations import control
        from agokit.organization import Organization
        from agokit.service_worker import alive

        if not (self.root / ".agokit/locks").exists():
            return
        try:
            org = Organization.load(self.root)
            if alive(org):
                control(org, "stop", None, wait=2)
        except (OSError, ValueError):
            pass

    def run_cli(self, *args, error=False, exit_code=0):
        """Errors use stderr. Completed commands can report a negative outcome on stdout."""
        out = StringIO()
        err = StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--json", *args])
        if error:
            self.assertEqual(code, 1, out.getvalue())
            self.assertFalse(out.getvalue())
            return json.loads(err.getvalue())["error"]
        self.assertEqual(code, exit_code, err.getvalue())
        return json.loads(out.getvalue())

    def start(self):
        self.run_cli("project", "create", "test")
        session = self.run_cli("session", "open", "test", "--external-id", "app-001")
        job = self.run_cli("job", "create", "境界条件の検証", "--session", str(session["id"]))
        return str(session["id"]), str(job["id"])


class CliTest(OrganizationCase):
    def test_minimal_organization(self):
        self.assertTrue(Path(".agokit/management.db").is_file())
        self.assertFalse(Path("agents/skills").exists())
        self.assertTrue(Path("skills/agokit-management/SKILL.md").is_file())
        status = self.run_cli("status")
        self.assertEqual(status["organization"], "解析組織")
        self.assertEqual(
            status["agents"],
            {
                "secretary": ["agokit-management", "agokit-workflows", "dacum-analysis"],
                "organization-reviewer": ["star-model-review"],
                "organization-designer": ["dacum-analysis", "agokit-workflows"],
            },
        )
        self.assertEqual(status["jobs"], {})
        self.assertEqual(status["open_sessions"], 0)

    def test_init_protects_existing_files(self):
        agent = Path("agents/secretary.md")
        agent.write_text("自分の指示", encoding="utf-8")
        self.run_cli("init", error=True)
        self.assertEqual(agent.read_text(encoding="utf-8"), "自分の指示")

    def test_requires_secretary_and_shared_skills(self):
        Path("skills/agokit-management/SKILL.md").unlink()
        self.assertIn("共有スキル", self.run_cli("status", error=True))
        Path("agents/secretary.md").unlink()
        self.assertIn("秘書", self.run_cli("status", error=True))

    def test_invalid_definition(self):
        agent = Path("agents/secretary.md")
        for bad in (
            "no header",
            "---\nid: wrong\n---",
            "---\nid: secretary\nskills: x\n---",
            "---\nid: secretary\nskills: [../invalid]\n---",
        ):
            with self.subTest(bad=bad):
                agent.write_text(bad, encoding="utf-8")
                self.run_cli("status", error=True)

    def test_workspace_boundaries(self):
        for bad in ("../escape", "nul", "con", "a/b", "C:\\a", "Test", ""):
            with self.subTest(bad=bad):
                self.run_cli("project", "create", bad, error=True)
        self.run_cli("session", "open", "test", error=True)
        self.assertEqual(self.run_cli("project", "list"), [])
        self.start()
        self.run_cli("project", "create", "test", error=True)
        self.run_cli("session", "open", "test", "--agent", "missing", error=True)
        with chdir(self.root / "workspaces/test"):
            self.assertEqual(self.run_cli("status")["root"], str(self.root))
            self.assertEqual(self.run_cli("session", "list")[0]["external_id"], "app-001")

    def test_multiple_jobs_per_session_and_child_completion(self):
        session, parent = self.start()
        child = self.run_cli(
            "job", "create", "差分を確認", "--parent", parent, "--session", session
        )
        self.run_cli("job", "update", parent, "completed", "--session", session, error=True)
        unchanged = self.run_cli("job", "show", parent)
        self.assertEqual(unchanged["state"], "pending")
        self.assertEqual(unchanged["children"], [child["id"]])
        self.assertEqual(len(unchanged["events"]), 1)
        self.run_cli("job", "update", str(child["id"]), "completed", "--session", session)
        self.run_cli("job", "update", parent, "completed", "--session", session)
        self.run_cli("job", "update", parent, "running", "--session", session, error=True)
        self.run_cli("job", "create", "追加", "--parent", parent, "--session", session, error=True)
        self.assertEqual(self.run_cli("status")["jobs"], {"completed": 2})

    def test_cross_project_operations_are_rejected(self):
        _, job = self.start()
        self.run_cli("project", "create", "other")
        other = str(self.run_cli("session", "open", "other")["id"])
        self.run_cli("job", "attach", job, "--session", other, error=True)
        self.run_cli("job", "update", job, "failed", "--session", other, error=True)
        self.run_cli("job", "create", "other", "--parent", job, "--session", other, error=True)
        self.assertEqual(self.run_cli("job", "list", "--project", "other"), [])
        self.assertEqual(len(self.run_cli("session", "list", "--project", "test")), 1)

    def test_handoff_and_history(self):
        first, job = self.start()
        Path("agents/ofChecker.md").write_text(
            "---\nid: ofChecker\nskills: [agokit-management]\n---\n検証担当", encoding="utf-8"
        )
        second = str(self.run_cli("session", "open", "test", "--agent", "ofChecker")["id"])
        self.run_cli("job", "update", job, "running", "--session", first)
        self.run_cli("session", "close", first)
        self.run_cli("job", "update", job, "completed", "--session", first, error=True)
        self.run_cli("job", "update", job, "completed", "--session", second, error=True)
        for _ in range(2):
            self.run_cli("job", "attach", job, "--session", second)
        self.run_cli("job", "update", job, "approval", "--session", second, "--note", "確認待ち")
        self.assertEqual(len(self.run_cli("job", "list", "--state", "approval")), 1)
        self.run_cli(
            "job", "update", job, "completed", "--session", second, "--artifact", "結果.md"
        )
        events = self.run_cli("job", "show", job)["events"]
        self.assertEqual(
            [e["kind"] for e in events], ["created", "updated", "attached", "updated", "updated"]
        )
        self.assertEqual(events[-2]["note"], "確認待ち")
        self.assertEqual(events[-1]["agent"], "ofChecker")
        self.assertEqual(events[-1]["artifact"], "結果.md")
        self.assertEqual(self.run_cli("session", "list")[-1]["last_activity"], events[-1]["at"])
        with sqlite3.connect(".agokit/management.db") as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        db.close()
