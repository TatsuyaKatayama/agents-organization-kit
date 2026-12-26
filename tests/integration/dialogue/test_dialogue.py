import shutil
import sys
from pathlib import Path
from unittest.mock import patch

from acp import spawn_agent_process
from test_cli import OrganizationCase

HERE = Path(__file__).resolve().parent
PEER = [sys.executable, "-I", "-S", str(HERE / "peer.py")]
KAS = ["--exec", "/mock/kiro-cli", "acp", "--agent-engine", "v3", "--auth-method", "cli"]


class DialogueTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        self.behavior = "normal"
        self.wsl = str(self.root / "wsl.exe")
        which = shutil.which
        self.enterContext(
            patch(
                "agokit.deployment.shutil.which",
                lambda exe: self.wsl if exe == "wsl.exe" else which(exe),
            )
        )
        self.translate = self.enterContext(
            patch("agokit.wsl._query", return_value="/mnt/mock/案件 A")
        )
        self.enterContext(patch("agokit.dispatch.spawn_agent_process", self.spawn))
        self.run_cli("project", "create", "demo")
        self.run_cli("skill", "add", "number", "--instructions", "整数のみ返す。")
        for role, instructions, command in (
            ("codex", "初回は3を足す。次は初回の入力を足す。", [*PEER, "codex", "normal"]),
            ("kas", "初回は2倍する。次は初回の入力を引く。", ["wsl.exe", "-d", "mock", *KAS]),
        ):
            self.run_cli("agent", "add", role, "--instructions", instructions, "--skill", "number")
            self.run_cli("runtime", "add", role, "--command", *command)
            self.run_cli("deployment", "add", role, "--agent", role, "--runtime", role)
        self.run_cli("team", "add", "pair", "--member", "codex=codex", "--member", "kas=kas")
        shutil.copyfile(HERE / "relay.py", self.root / "workflows/relay.py")

    def spawn(self, client, *argv, **kwargs):
        # Replace the OS boundary only. Both peers still run through the real ACP SDK.
        if argv[0] == self.wsl:
            self.assertEqual(list(argv[1:]), ["-d", "mock", "--cd", "/mnt/mock/案件 A", *KAS])
            argv = [*PEER, "kas", self.behavior]
        else:
            self.assertEqual(list(argv), [*PEER, "codex", "normal"])
        return spawn_agent_process(client, *argv, **kwargs)

    def compile_route(self):
        path = self.root / "route.yaml"
        shutil.copyfile(HERE.parents[2] / "docs/examples/workflow-generated.yaml", path)
        args = ["assess", "--source", str(path), "--team", "pair"]
        generated = self.run_cli("workflow", "generate", *args)
        self.assertEqual(self.run_cli("job", "list"), [])
        auth = ["--tested", generated["candidate"], "--approval", "a1", "--tests", "suite"]
        self.run_cli("workflow", "publish", *args, *auth, "--by", "kas", error=True)
        self.run_cli("workflow", "publish", *args, *auth, "--by", "secretary")
        path.unlink()
        return Path(generated["file"])

    def test_generated_uses_only_selected_peers(self):
        self.compile_route()
        for task, expected, count in [("1", "2", 1), ("11", "15", 3)]:
            result = self.run_cli(
                "workflow", "run", "assess", task, "--project", "demo", "--team", "pair"
            )
            self.assertEqual(result["response"], expected)
            self.assertEqual(self.run_cli("usage", "--project", "demo")["turn_count"], count)

    def test_generated_tampering_and_withdrawal(self):
        path = self.compile_route()
        self.run_cli("workflow", "check", "assess")
        path.write_text("raise AssertionError", encoding="utf8")
        self.run_cli("workflow", "check", "assess", error=True)
        args = ["workflow", "run", "assess", "1", "--project", "demo", "--team", "pair"]
        self.run_cli(*args, error=True)
        self.run_cli("workflow", "withdraw", "assess", "--by", "secretary")
        (self.root / "workflows/assess.py").write_text("raise AssertionError", encoding="utf8")
        self.run_cli(*args, error=True)
        self.assertEqual(self.run_cli("job", "list"), [])

    def relay(self, error=False):
        return self.run_cli(
            "workflow", "run", "relay", "41", "--project", "demo", "--team", "pair", error=error
        )

    def test_secretary_can_relay_via_cli_without_a_workflow(self):
        first = self.run_cli("ask", "codex", "17", "--project", "demo")
        self.assertEqual(first["response"], "20")
        second = self.run_cli("ask", "kas", first["response"], "--project", "demo")
        self.assertEqual(second["response"], "40")
        third = self.run_cli("session", "resume", str(first["session"]), second["response"])
        self.assertEqual((third["mode"], third["response"]), ("resume", "57"))
        last = self.run_cli("session", "resume", str(second["session"]), third["response"])
        self.assertEqual((last["mode"], last["response"]), ("load", "37"))
        self.assertTrue(all(job["parent"] is None for job in self.run_cli("job", "list")))
        self.assertEqual(self.run_cli("status")["open_sessions"], 0)

    def test_two_distinct_conversations_and_one_job_tree(self):
        result = self.relay()
        self.assertEqual(result["response"], "85")
        self.assertEqual(self.translate.call_count, 2)
        parent, *children = self.run_cli("job", "list")
        self.assertEqual(parent["id"], result["job"])
        self.assertTrue(all(job["parent"] == parent["id"] for job in children))
        self.assertEqual([job["title"] for job in children], ["41", "44", "88", "129"])
        rows = [s for s in self.run_cli("session", "list") if s["deployment"]]
        a, b, c, d = rows
        self.assertEqual([s["mode"] for s in rows], ["new", "new", "resume", "load"])
        for first, last, role in [(a, c, "codex"), (b, d, "kas")]:
            self.assertEqual(first["external_id"], f"{role}-only")
            self.assertEqual(last["external_id"], first["external_id"])
            self.assertEqual(last["source"], first["id"])
            self.assertEqual(last["root"], first["id"])
        usage = self.run_cli("usage", "--project", "demo")
        self.assertEqual(usage["session_count"], 2)
        self.assertEqual(usage["turns_with_tokens"], 2)
        self.assertIsNone(self.run_cli("usage", "--agent", "kas")["tokens"])
        self.assertEqual(self.run_cli("status")["open_sessions"], 0)
        self.assertEqual(self.run_cli("status")["jobs"], {"approval": 5})

    def test_do_not_forward_a_cancelled_numeric_answer(self):
        self.behavior = "cancel"
        self.assertIn("完了しませんでした", self.relay(error=True))
        self.assertEqual(
            self.run_cli("status")["jobs"], {"unknown": 1, "approval": 1, "cancelled": 1}
        )
        self.assertEqual(self.run_cli("status")["open_sessions"], 0)

    def test_do_not_forward_unexpected_text(self):
        self.behavior = "invalid"
        self.assertIn("整数ではありません", self.relay(error=True))
        self.assertEqual(self.run_cli("usage")["turn_count"], 2)
        self.assertEqual(self.run_cli("status")["open_sessions"], 0)

    def test_reject_crossed_histories_before_starting_second_peer(self):
        (self.root / "workflows/relay.py").write_text(
            "async def run(ctx, task):\n"
            "    first = await ctx.consult('codex', task)\n"
            "    await ctx.consult('kas', first['response'], source=first['session'])\n",
            encoding="utf-8",
        )
        self.assertIn("担当者と一致しません", self.relay(error=True))
        self.translate.assert_not_called()
        self.assertEqual(self.run_cli("usage")["turn_count"], 1)
        self.assertEqual(self.run_cli("status")["open_sessions"], 0)

    def test_continuation_still_requires_team_consult_permission(self):
        first = self.run_cli("ask", "codex", "41", "--project", "demo")
        with (self.root / "teams/pair.yaml").open("a", encoding="utf-8") as file:
            file.write("coordination:\n  consult: {secretary: [kas]}\n")
        (self.root / "workflows/relay.py").write_text(
            "async def run(ctx, task):\n"
            f"    await ctx.consult('codex', task, source={first['session']})\n",
            encoding="utf-8",
        )
        self.assertIn("consult で許可されていません", self.relay(error=True))
        self.assertEqual(self.run_cli("usage")["turn_count"], 1)
        self.assertEqual(self.run_cli("status")["open_sessions"], 0)

    def propose(self, value):
        self.behavior = "proposal"
        shutil.copyfile(HERE / "propose.py", self.root / "workflows/propose.py")
        self.run_cli(
            "team",
            "add",
            "field",
            "--member",
            "codex=codex",
            "--member",
            "kas=kas",
            "--proposer",
            "kas",
        )
        with (self.root / "teams/field.yaml").open("a", encoding="utf-8") as file:
            file.write("coordination:\n  consult: {kas: [kas, codex]}\n")
        args = ("workflow", "run", "propose", value, "--project", "demo", "--team", "field")
        self.assertIn("起案権", self.run_cli(*args, "--by", "secretary", error=True))
        return self.run_cli(*args, "--by", "kas")

    def test_proposer_requests_advice_then_revises_before_secretary_decides(self):
        result = self.propose("41")
        self.assertEqual(result["response"], "44")
        parent, *children = self.run_cli("job", "list")
        self.assertEqual([job["agents"] for job in children], ["kas", "codex", "kas"])
        self.assertEqual([job["title"] for job in children], ["41", "82", "85"])
        self.assertEqual(self.run_cli("status")["jobs"], {"approval": 4})
        for job in [*children, parent]:
            args = ("workflow", "decide", str(job["id"]), "accept", "--reason", "照合済み", "--by")
            self.assertIn("決裁権", self.run_cli(*args, "kas", error=True))
            self.run_cli(*args, "secretary")
        self.assertEqual(self.run_cli("status")["jobs"], {"completed": 4})

    def test_proposer_can_skip_consultation(self):
        result = self.propose("17")
        self.assertEqual(result["response"], "34")
        self.assertEqual(self.run_cli("usage")["turn_count"], 1)
        self.assertEqual(self.run_cli("usage", "--agent", "codex")["turn_count"], 0)
        self.assertEqual(self.run_cli("status")["jobs"], {"approval": 2})
