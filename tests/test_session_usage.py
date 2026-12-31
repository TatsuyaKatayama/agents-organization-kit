import sys
from pathlib import Path

import yaml
from test_cli import OrganizationCase

from examples.add_echo import add_echo


class ContinuationTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        self.run_cli("project", "create", "one")
        add_echo(self.root)

    def first(self, mode):
        self.runtime(mode)
        return self.run_cli("ask", "checker-local", "初回", "--project", "one")

    def runtime(self, mode):
        cmd = [sys.executable, str(Path(__file__).with_name("session_agent.py").resolve()), mode]
        config = {"protocol": "acp", "transport": "stdio", "command": cmd}
        Path("runtimes/echo.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    def resume(self, *extra, error=False):
        return self.run_cli("session", "resume", "1", "続き", *extra, error=error)

    def test_resume_accounting(self):
        self.first("resume")
        reply = self.resume()
        self.assertEqual(reply["mode"], "resume")
        self.assertEqual(reply["response"], "restored")
        history = self.run_cli("session", "history", "--project", "one", "--body")
        self.assertEqual(len(history), 4)
        self.assertEqual(history[-1]["workflow"], "resume")
        self.assertEqual(history[-1]["source"], 1)
        self.assertEqual(history[-1]["body"], "restored")
        self.assertIn("継続先", self.resume(error=True))
        usage = self.run_cli("usage", "--session", "2")
        self.assertEqual(usage["tokens"]["total_tokens"], 20)
        self.assertEqual(usage["session_costs"], {"USD": "0.3"})
        self.assertEqual(usage["turns"][1]["context"], {"used": 100, "size": 500})
        self.assertEqual(usage["turns_with_tokens"], 2)
        self.assertEqual(self.run_cli("usage", "--agent", "other")["turn_count"], 0)

    def test_load_filters_replay(self):
        self.first("load")
        result = self.resume()
        self.assertEqual(result["mode"], "load")
        self.assertEqual(result["response"], "restored")
        self.assertEqual(result["source"], 1)

    def test_stream_ignores_foreign_text_and_usage(self):
        result = self.first("stream")
        self.assertEqual(result["response"], "先頭と末尾")
        self.assertEqual(result["usage"]["context"], {"used": 100, "size": 500})
        self.assertEqual(self.run_cli("usage")["session_costs"], {"USD": "0.2"})
        job = self.run_cli("job", "show", str(result["job"]))
        events = [e["note"] for e in job["events"] if e["kind"] == "acp"]
        self.assertEqual(events.count("agent_message_chunk"), 1)
        self.assertNotIn("先頭", str(job))
        self.assertNotIn("other-message", str(job))

    def test_cancellation_after_partial_text_is_terminal(self):
        self.runtime("cancel")
        result = self.run_cli("ask", "checker-local", "依頼", "--project", "one", exit_code=1)
        self.assertEqual(result["response"], "partial")
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(self.run_cli("status")["jobs"], {"cancelled": 1})
        session = self.run_cli("session", "list")[0]
        self.assertEqual(session["stop_reason"], "cancelled")
        self.assertIsNotNone(session["closed_at"])
        self.assertIsNone(self.run_cli("usage")["tokens"])

    def test_changed_skill_requires_new_context(self):
        self.first("resume")
        skill = Path("skills/review/SKILL.md")
        skill.write_text(skill.read_text(encoding="utf-8") + "\n改訂版", encoding="utf-8")
        self.assertIn("構成", self.resume(error=True))
        self.assertEqual(len(self.run_cli("job", "list")), 1)
        handoff = self.resume("--handoff", "引継事項")
        self.assertEqual(handoff["mode"], "handoff")
        self.assertIn("改訂版", handoff["response"])
        self.assertIn("引継事項", handoff["response"])
        self.assertEqual(self.run_cli("usage")["session_count"], 2)

    def test_same_external_id_in_two_projects_keeps_separate_histories(self):
        self.first("resume")
        self.run_cli("project", "create", "two")
        other = self.run_cli("ask", "checker-local", "別件", "--project", "two")
        resumed = self.resume()
        self.assertEqual(resumed["external_id"], other["external_id"])
        data = self.run_cli("usage", "--session", str(resumed["session"]))
        self.assertEqual([t["project"] for t in data["turns"]], ["one", "one"])
        self.assertEqual(self.run_cli("usage", "--project", "two")["turn_count"], 1)
        self.assertEqual(self.run_cli("usage")["session_costs"], {"USD": "0.5"})

    def test_unsupported_requires_explicit_handoff(self):
        self.first("none")
        self.assertIn("--handoff", self.resume(error=True))
        fault = self.run_cli("job", "show", "2", "--detail")["last_fault"]
        self.assertEqual(fault["source"], "acp")
        self.assertEqual(fault["exception"], "RestoreUnsupported")
        response = self.resume("--handoff", "引き継ぎ用の条件")
        self.assertIn("引き継ぎ用の条件", response["response"])
        self.assertEqual(response["mode"], "handoff")
        self.assertEqual(self.run_cli("usage", "--session", "3")["turn_count"], 1)
        self.assertEqual(self.run_cli("usage", "--project", "one")["session_costs"], {"USD": "0.4"})

    def test_drift_blocks_resume(self):
        self.first("resume")
        self.runtime("load")
        self.assertIn("構成", self.resume(error=True))
        self.assertEqual(len(self.run_cli("session", "list")), 1)

    def test_no_usage_not_zero(self):
        self.run_cli("ask", "checker-local", "初回", "--project", "one")
        data = self.run_cli("usage")
        self.assertIsNone(data["session_costs"])
        self.assertIsNone(data["tokens"])
        self.assertEqual(data["turns_with_tokens"], 0)

    def test_observed_tools(self):
        import json

        reply = self.first("tools")
        view = self.run_cli("usage", "--tools", "--agent", "checker", "--days", "1")
        a, b = view["tools"]
        self.assertEqual((a["kind"], b["kind"]), ("read", "execute"))
        self.assertEqual((a["name"], a["completed"], a["count"]), ("read_file", 1, 1))
        self.assertEqual((b["name"], b["failed"]), (None, 1))
        self.assertNotIn("SECRET", json.dumps(view))
        self.assertNotIn("observed_tools", reply["usage"])
        self.assertEqual(self.run_cli("usage", "--tools", "--project", "other")["tools"], [])
        self.run_cli("usage", "--tools", "--days", "0", error=True)
