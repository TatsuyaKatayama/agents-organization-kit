import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import yaml
from acp.schema import PermissionOption
from test_cli import OrganizationCase

from agokit.dispatch import ActivityClient
from agokit.organization import Organization
from examples.add_echo import add_echo


class AcpTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.session, self.parent = self.start()

    def ask(self, error=False, *options):
        return self.run_cli(
            "ask",
            "checker-local",
            "確認してください",
            "--project",
            "test",
            "--parent",
            self.parent,
            *options,
            error=error,
        )

    def change_runtime(self, command):
        spec = {"protocol": "acp", "transport": "stdio", "command": command}
        Path("runtimes/echo.yaml").write_text(yaml.safe_dump(spec), encoding="utf-8")

    def test_stdio_delegation_and_review(self):
        before = self.run_cli("deployment", "list")[0]
        self.assertEqual(before["skills"], ["review"])
        self.assertEqual(self.run_cli("status")["open_sessions"], 1)
        reply = self.ask()
        self.assertEqual(reply["state"], "approval")
        self.assertEqual(reply["stop_reason"], "end_turn")
        self.assertIn("workspace=test", reply["response"])
        self.assertIn("合否とその根拠", reply["response"])
        self.assertIn("確認してください", reply["response"])
        self.assertNotIn("agokit-management", reply["response"])
        acp = self.run_cli("session", "list")[-1]
        self.assertEqual(acp["external_id"], "demo-1")
        self.assertEqual(acp["deployment"], "checker-local")
        self.assertEqual(acp["revision"], before["revision"])
        self.assertIsNotNone(acp["closed_at"])
        job = str(reply["job"])
        details = self.run_cli("job", "show", job)
        self.assertEqual(details["parent"], int(self.parent))
        self.assertIn("agent_message_chunk", [e["note"] for e in details["events"]])
        self.assertNotIn("合否とその根拠", str(details))
        self.run_cli("job", "attach", job, "--session", self.session)
        self.run_cli("job", "update", job, "completed", "--session", self.session)
        self.run_cli("job", "update", self.parent, "completed", "--session", self.session)

    def test_shared_skill_dependencies(self):
        before = self.run_cli("deployment", "show", "checker-local")
        path = Path("skills/review/SKILL.md")
        path.write_text("---\nname: review\nrequires: [base, base]\n---\nCHECK", encoding="utf-8")
        self.assertIn("base", self.ask(True))
        common = Path("skills/base/SKILL.md")
        common.parent.mkdir()
        common.write_text("---\nname: base\n---\nBASIC", encoding="utf-8")
        after = self.run_cli("deployment", "show", "checker-local")
        self.assertEqual(after["skills"], ["base", "review"])
        self.assertNotEqual(before["revision"], after["revision"])
        self.assertEqual(self.ask()["response"].count("BASIC"), 1)
        common.write_text("---\nname: base\nrequires: [review]\n---\nBASIC", encoding="utf-8")
        self.assertIn("循環", self.ask(True))

    def test_invalid_deployment_has_no_side_effects(self):
        self.change_runtime("python echo.py")
        self.assertIn("command", self.ask(True))
        Path("deployments/checker-local.yaml").write_text(
            "agent: checker\nhost: remote\nruntime: echo\n", encoding="utf-8"
        )
        self.assertIn("local", self.ask(True))
        self.assertEqual(len(self.run_cli("session", "list")), 1)
        self.assertEqual(len(self.run_cli("job", "list")), 1)

    def test_timeout_is_unknown_and_closed(self):
        self.change_runtime([sys.executable, "-c", "import time; time.sleep(10)"])
        self.assertIn("時間切れ", self.ask(True, "--timeout", "1"))
        self.assertEqual(self.run_cli("job", "list")[-1]["state"], "unknown")
        row = self.run_cli("session", "list")[-1]
        self.assertEqual(row["stop_reason"], "timeout")
        self.assertIsNotNone(row["closed_at"])

    def test_failed_handshake(self):
        self.change_runtime([sys.executable, "-c", "raise SystemExit(2)"])
        self.ask(True, "--timeout", "5")
        (entry,) = self.run_cli("session", "history", "--project", "test", "--body")
        self.assertEqual(entry["kind"], "not_sent")
        self.assertNotIn("body", entry)
        self.assertEqual(self.run_cli("job", "list")[-1]["state"], "failed")
        self.assertEqual(self.run_cli("status")["open_sessions"], 1)

    def test_permission_not_granted_automatically(self):
        client = ActivityClient(Organization.load(self.root), int(self.session), int(self.parent))
        client.external_id = "app-001"
        outcome = asyncio.run(client.request_permission("app-001", None, []))
        self.assertEqual(outcome.outcome.outcome, "cancelled")
        events = self.run_cli("job", "show", self.parent)["events"]
        self.assertEqual(events[-1]["note"], "permission_cancelled")

    def test_permission_choices(self):
        def option(key, kind="allow_once"):
            return PermissionOption(option_id=key, name=key, kind=kind)

        def send(keys, session="s"):
            return asyncio.run(client.request_permission(session, None, keys)).outcome

        for choices in (
            ["cancel", "keep-iterating"],
            ["keep-iterating", "cancel"],
            ["a", "b"],
            ["keep-iterating"],
        ):
            client = ActivityClient(
                Organization.load(self.root), int(self.session), int(self.parent)
            )
            client.external_id = "s"
            client.connection = AsyncMock()
            ordinary = [
                option("deny", "reject_once"),
                option("accept"),
                option("always", "allow_always"),
            ]
            self.assertEqual(send(ordinary, "other").outcome, "cancelled")
            self.assertEqual(send(ordinary).option_id, "accept")
            client.connection.cancel.assert_not_called()
            self.assertEqual(send([option(k) for k in choices]).outcome, "cancelled")
            self.assertEqual(send(ordinary).outcome, "cancelled")
            client.connection.cancel.assert_awaited_once_with(session_id="s")
            events = self.run_cli("job", "show", self.parent)["events"]
            self.assertEqual(events[-1]["note"], "permission_ambiguous")

    def test_ambiguous_choice_cancels_turn(self):
        self.change_runtime(
            [
                sys.executable,
                str(Path(__file__).with_name("session_agent.py").resolve()),
                "question",
            ]
        )
        reply = self.run_cli(
            "ask", "checker-local", "confirm", "--project", "test", "--timeout", "10", exit_code=1
        )
        self.assertEqual(reply["state"], "cancelled")
        self.assertEqual(reply["stop_reason"], "permission_ambiguous")

    def test_result_is_independent(self):
        from unittest.mock import patch

        async def turn(client, dep, cwd, task):
            client.attempted = True
            client.chunks.extend(["cannot proceed\n[RES", "ULT: blocked]\n"])
            return "end_turn"

        with patch("agokit.dispatch.turn", turn):
            reply = self.ask()
        self.assertEqual(reply["state"], "approval")
        self.assertEqual(reply["work_result"], "blocked")
        self.assertEqual(reply["response"], "cannot proceed")
        self.assertEqual(self.run_cli("job", "show", str(reply["job"]))["work_result"], "blocked")
        self.assertEqual(self.run_cli("usage")["turns"][0]["work_result"], "blocked")

    def test_result_format(self):
        from agokit.dialogue import work_result

        for status in ("completed", "partial", "blocked", "waiting", "unknown"):
            self.assertEqual(
                work_result('{"ok":true}\r\n[RESULT: ' + status + "]\n"), (status, '{"ok":true}')
            )
        for bad in (
            "",
            "done",
            "[RESULT: ok]",
            "[RESULT: completed]\nmore",
            "[RESULT: partial]\n[RESULT: completed]",
            "inline [RESULT: blocked]",
        ):
            self.assertEqual(work_result(bad), ("unknown", bad))
