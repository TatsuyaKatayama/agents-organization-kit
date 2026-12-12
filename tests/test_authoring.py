import sys
from pathlib import Path

from test_cli import OrganizationCase

ECHO = Path(__file__).resolve().parents[1] / "examples/echo_acp.py"


class AuthoringTest(OrganizationCase):
    def test_author_and_run(self):
        self.run_cli("skill", "add", "verify", "--instructions", "照合する")
        self.run_cli("agent", "add", "worker", "--skill", "verify", "--instructions", "確認担当")
        self.run_cli("runtime", "add", "local", "--command", sys.executable, str(ECHO))
        self.run_cli("deployment", "add", "worker-local", "--agent", "worker", "--runtime", "local")
        self.assertEqual(self.run_cli("agent", "show", "worker")["deployments"], ["worker-local"])
        self.run_cli("team", "add", "demo", "--member", "reviewer=worker-local")
        self.run_cli("workflow", "create", "check", "--team", "demo", "--step", "reviewer")
        self.run_cli("workflow", "create", "nested", "--team", "demo", "--step", "@check")
        self.run_cli("workflow", "check", "nested")
        self.assertEqual(self.run_cli("session", "list"), [])
        self.run_cli("project", "create", "test")
        result = self.run_cli(
            "workflow", "run", "nested", "確認", "--team", "demo", "--project", "test"
        )
        self.assertIn("照合する", result["response"])
        self.assertEqual(len(self.run_cli("job", "list")), 3)

    def test_creation_rejects_unknowns_and_collisions(self):
        self.run_cli(
            "agent", "add", "worker", "--skill", "unknown", "--instructions", "work", error=True
        )
        self.assertFalse(Path("agents/worker.md").exists())
        self.run_cli("agent", "add", "Secretary", "--instructions", "work", error=True)
        self.run_cli("skill", "add", "../bad", "--instructions", "work", error=True)
        self.assertIn("workflow create", self.run_cli("guide")["instructions"])
        self.assertEqual(len(self.run_cli("agent", "list")), 1)

    def test_check_never_runs_code(self):
        path = Path("workflows/probe.py")
        path.write_text("raise ValueError()\nasync def run(ctx, task): return task")
        self.run_cli("workflow", "check", "probe")
        path.write_text("def broken")
        self.run_cli("workflow", "check", "probe", error=True)
