import sys
from pathlib import Path

from test_cli import OrganizationCase

ECHO = Path(__file__).resolve().parents[1] / "examples/echo_acp.py"


class AuthoringTest(OrganizationCase):
    def test_management_guide_selects_one_topic(self):
        from agokit.starter import GUIDE_DIR, guide_sources

        basic = self.run_cli("guide")["instructions"]
        self.assertLessEqual(len(basic), 2000)
        self.assertNotIn("outline.json", basic)
        self.assertNotIn("initial_roles.yaml", basic)
        for topic in guide_sources():
            self.assertIn("| " + topic + " |", basic)
            section = self.run_cli("guide", topic)["instructions"]
            self.assertEqual(section, Path(GUIDE_DIR + topic + ".md").read_text(encoding="utf8"))
        self.run_cli("guide", "../secretary", error=True)

    def test_secretary_guides(self):
        import json

        guide = Path("skills/dacum-analysis/SKILL.md").read_text(encoding="utf8")
        example = guide.split("```json")[1].split("```")[0]
        Path("example.json").write_text(json.dumps(json.loads(example)), encoding="utf8")
        self.assertTrue(self.run_cli("design", "validate", "example.json")["ok"])
        self.assertIn("workspace", self.run_cli("workflow", "parts", "作業場所"))
        for name, expected in [
            ("workspace", "ctx.workspace /"),
            ("run", "ctx.run"),
            ("consult", "response: str"),
            ("instruction", "response: str"),
            ("review", "review.checks: dict"),
        ]:
            detail = self.run_cli("workflow", "parts", "--detail", name)
            self.assertIn(expected, str(detail))
            self.assertTrue(detail["failure"])

    def test_compose_and_mock(self):
        from agokit.service_runtime import CONTRACTS
        from examples.add_echo import add_echo

        add_echo(self.root)
        self.run_cli(
            "team",
            "add",
            "dev",
            "--member",
            "writer=checker-local",
            "--member",
            "audit=checker-local",
        )
        self.assertEqual(set(self.run_cli("workflow", "parts")), set(CONTRACTS))
        self.assertEqual(list(self.run_cli("workflow", "parts", "監査")), ["review"])
        self.assertIn(
            "ctx.audit", self.run_cli("workflow", "parts", "--detail", "review")["example"]
        )
        self.run_cli(
            "workflow",
            "create",
            "compose",
            "--team",
            "dev",
            "--step",
            "instruction:writer",
            "--step",
            "review:audit:正確性",
            "--step",
            "meeting:audit:writer:writer,audit",
            "--step",
            "consult:audit",
        )
        result = self.run_cli("workflow", "mock", "compose", "--team", "dev", "--draft")
        self.assertEqual(
            result["paths"],
            {"pass": ["instruct", "audit", "meeting", "consult"], "revise": ["instruct", "audit"]},
        )
        self.assertEqual(self.run_cli("session", "list"), [])
        self.run_cli(
            "workflow",
            "create",
            "bad",
            "--team",
            "dev",
            "--step",
            "instruction:writer",
            "--step",
            "review:writer:x",
            error=True,
        )

    def test_mock_standard_and_documented_example(self):
        from examples.add_echo import add_echo

        add_echo(self.root)
        self.run_cli(
            "team",
            "add",
            "dev",
            "--member",
            "author=checker-local",
            "--member",
            "auditor=checker-local",
        )
        guide = (Path(__file__).resolve().parents[1] / "docs/manual/ワークフロー構築.md").read_text(
            encoding="utf8"
        )
        path = Path("workflows/example.py")
        path.write_text(guide.split("```python\n", 1)[1].split("```")[0], encoding="utf8")
        Path("case.json").write_text(
            guide.split("```json\n", 1)[1].split("```")[0], encoding="utf8"
        )
        cmd = ("workflow", "mock", "example", "--team", "dev", "--draft")
        result = self.run_cli(*cmd, "--scenario", "case.json")
        self.assertTrue(result["cases"]["custom"]["matched"])
        self.assertIn("revise_then_pass", result["cases"])
        path.write_text("""async def run(ctx,task):
    reply = await ctx.standard("query","consult",{"role":"author","question":task})
    return reply["answer"]["response"]
""")
        self.run_cli(*cmd, error=True)
        path.with_suffix(".dependencies.yaml").write_text(
            "children: [{kind: standard, name: consult}]"
        )
        self.assertEqual(self.run_cli(*cmd)["cases"]["pass"]["terminal"], "mock")

    def test_mock_scenario_and_sender(self):
        from examples.add_echo import add_echo

        add_echo(self.root)
        path = Path("workflows/example.py")
        path.write_text("""import json
async def run(ctx,task):
    result = await ctx.consult("reviewer", task, key="ask")
    return json.dumps(result["work_result"], ensure_ascii=False)
""")
        Path("case.json").write_text('{"expect":{"order":["ask"]}}')
        cmd = (
            "workflow",
            "mock",
            "example",
            "--team",
            "demo",
            "--draft",
            "--scenario",
            "case.json",
        )
        cases = self.run_cli(*cmd)["cases"]
        self.assertTrue(cases["custom"]["matched"])
        self.assertEqual(cases["pass"]["terminal"], '"completed"')
        self.assertNotIn("revise_then_pass", cases)
        with Path("teams/demo.yaml").open("a") as f:
            f.write("coordination: {consult: {reviewer: [reviewer]}, delegate: {}}\n")
        self.assertIn("consult", self.run_cli(*cmd, error=True))
        self.run_cli(*cmd, "--by", "reviewer")
        self.run_cli(*cmd, "--by", "other", error=True)
        path.write_text(
            'async def run(ctx,task):\n    return str(await ctx.instruct("reviewer",task))'
        )
        self.assertIn("delegate", self.run_cli(*cmd, error=True))
        for stmt in ("import os", "json.load(task)", "json.dumps(task,default=str)"):
            path.write_text("import json\nasync def run(ctx,task):\n    " + stmt)
            self.assertIn("行3", self.run_cli(*cmd, error=True))
        self.assertFalse(self.run_cli("session", "list"))

    def test_mock_stays_offline(self):
        from examples.add_echo import add_echo

        add_echo(self.root)
        f = Path("workflows/example.py")
        for stmt in (
            "return await ctx.consult('reviewer')",
            "return (await ctx.consult('reviewer',task))['wrong']",
            "open('danger','w')",
            "return 42",
        ):
            f.write_text("async def run(ctx, task):\n    " + stmt)
            self.run_cli("workflow", "mock", "example", "--team", "demo", error=True)
        self.assertFalse(Path("danger").exists())
        self.assertFalse(self.run_cli("session", "list"))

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
        self.assertEqual(len(self.run_cli("agent", "list")), 3)

    def test_check_never_runs_code(self):
        path = Path("workflows/probe.py")
        path.write_text("raise ValueError()\nasync def run(ctx, task): return task")
        self.run_cli("workflow", "check", "probe")
        path.write_text("def broken")
        self.run_cli("workflow", "check", "probe", error=True)

    def test_member_guidance_and_deployment(self):
        self.run_cli(
            "agent",
            "add",
            "helper",
            "--instructions",
            "Private instructions",
            "--description",
            "公開責務",
        )
        for agent in ("helper", "organization-designer", "organization-reviewer", "secretary"):
            body = Path(f"agents/{agent}.md").read_text(encoding="utf8")
            self.assertEqual(body.count("[RESULT: completed]"), 1)
            self.assertIn("organization_lookup", body)
            self.assertIn("JSON", body)
        self.run_cli(
            "agent",
            "add",
            "invalid",
            "--instructions",
            "body",
            "--description",
            "a" * 241,
            error=True,
        )
        self.run_cli("runtime", "add", "test", "--command", sys.executable)
        self.run_cli("deployment", "add", "helper", "--agent", "helper", "--runtime", "test")
        self.run_cli("team", "add", "demo", "--member", "peer=helper")
        self.run_cli("project", "create", "demo")
        result = self.run_cli(
            "team", "lookup", "demo", "secretary", "member:peer", "--project", "demo"
        )
        self.assertEqual(result["responsibility"], "公開責務")
        self.assertNotIn("Private", str(result))
        for topic, term in (
            ("design", "分業"),
            ("deploy", "team lookup"),
            ("team", "team lookup"),
            ("jobs", "work_result"),
            ("improve", "usage --tools"),
        ):
            self.assertIn(term, self.run_cli("guide", topic)["instructions"])
