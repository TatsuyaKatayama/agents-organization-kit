import json
import unittest
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

from test_cli import OrganizationCase

from agokit.execution import Access, OnHold, TaskRef, ToolExecutor, VersionRef
from examples.add_echo import add_echo

LIMIT = timedelta(seconds=30)
CASE = VersionRef("artifact", "A", "v2")
RULE = VersionRef("criteria", "C1", "v1")
C1 = TaskRef("analysis", "v2", "C1")


class ExecutionTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 14, tzinfo=UTC)
        self.check = Mock(return_value=Access.ALLOW)
        self.tools = ToolExecutor(self.check, clock=lambda: self.now)
        self.base = {
            "organization_id": "demo",
            "config_version": "v3",
            "requester_id": "user",
            "executor_id": "secretary",
            "timeout": LIMIT,
        }

    def root(self, **fields):
        return self.tools.start(
            "instruct",
            **self.base,
            job_id=1,
            request_id="r1",
            attempt_id=1,
            project_id="p",
            version_refs=(RULE,),
            **fields,
        )

    def test_standalone_read_and_argument_boundary(self):
        ctx = self.tools.start("get_status", **self.base)
        self.assertIsNone(ctx.job_id)
        self.assertIsNone(ctx.session_id)
        self.assertIsNone(ctx.project_id)
        handler = Mock(return_value="ok")
        for key in (
            "executor_id",
            "permissions",
            "approval",
            "ctx",
            "target_refs",
            "decision_maker_id",
            "config_version",
            "delegation_refs",
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.tools.execute(ctx, handler, **{key: "spoof"})
        handler.assert_not_called()
        self.assertEqual(self.tools.execute(ctx, handler, query="private"), "ok")
        handler.assert_called_once_with(ctx, query="private")
        self.assertNotIn("private", json.dumps(ctx.history()))

    def test_children_keep_constraints_but_not_identity_or_authority(self):
        tasks = [C1, TaskRef("analysis", "v2", "C2")]
        root = self.root(
            decision_maker_id="secretary", delegation_refs=("d1",), session_id=5, task_refs=tasks
        )
        tasks.clear()
        self.assertEqual(len(root.task_refs), 2)
        with self.assertRaises(FrozenInstanceError):
            root.task_refs[0].task_id = "C3"
        root.history()["task_refs"][0]["task_id"] = "C3"
        self.assertEqual(root.task_refs[0], C1)
        worker = self.tools.child(
            root,
            "generate",
            job_id=2,
            request_id="r2",
            attempt_id=1,
            executor_id="foamer",
            timeout=LIMIT * 2,
            target_refs=(CASE,),
        )
        self.assertEqual(worker.requester_id, "secretary")
        self.assertEqual(worker.deadline, root.deadline)
        self.assertEqual(worker.task_refs, ())
        self.assertIsNone(worker.session_id)
        self.assertIsNone(worker.decision_maker_id)
        self.assertEqual(worker.delegation_refs, ())
        checker = self.tools.child(
            worker,
            "verify",
            job_id=3,
            request_id="r3",
            attempt_id=1,
            executor_id="ofChecker",
            timeout=LIMIT / 2,
            task_refs=(C1,),
            target_refs=(CASE,),
        )
        self.assertEqual(checker.call_path, ("instruct", "generate", "verify"))
        self.assertEqual(checker.requester_id, "foamer")
        self.assertEqual((checker.root_job_id, checker.parent_job_id), (1, 2))
        self.assertEqual(checker.version_refs, (RULE,))
        self.assertEqual(checker.config_version, "v3")
        self.assertEqual(checker.deadline, self.now + LIMIT / 2)
        with self.assertRaises(ValueError):
            self.tools.child(
                root,
                "verify",
                job_id=4,
                request_id="r4",
                attempt_id=1,
                executor_id="ofChecker",
                timeout=LIMIT,
                version_refs=(replace(RULE, version="v2"),),
            )

    def test_resume_uses_remaining_time_and_checks_again(self):
        saved = self.root(session_id=1, delegation_refs=("d1", "d2"))
        paused = self.now + timedelta(seconds=10)
        self.now += timedelta(days=2)
        self.check.reset_mock()
        resumed = self.tools.resume(saved, paused_at=paused)
        self.assertEqual(resumed.deadline, self.now + timedelta(seconds=20))
        self.assertIsNone(resumed.session_id)
        self.assertEqual(resumed.job_id, saved.job_id)
        self.assertEqual(resumed.attempt_id, saved.attempt_id)
        self.assertEqual(resumed.call_path, saved.call_path)
        self.assertEqual(resumed.version_refs, saved.version_refs)
        self.assertEqual([c.args[1] for c in self.check.call_args_list], ["resume_job", "instruct"])
        self.check.return_value = Access.DENY
        with self.assertRaises(ValueError):
            self.tools.resume(saved, paused_at=paused)
        with self.assertRaises(TimeoutError):
            self.tools.resume(saved, paused_at=saved.deadline)

    def test_revoke_before_acceptance_and_recheck_new_use(self):
        approved = self.tools.start(
            "accept",
            **self.base,
            project_id="p",
            decision_maker_id="director",
            purpose_id="reproduce",
            target_refs=(CASE,),
            version_refs=(RULE,),
        )
        self.check.return_value = Access.DENY
        publish = Mock()
        with self.assertRaises(ValueError):
            self.tools.execute(approved, publish)
        publish.assert_not_called()
        self.check.return_value = Access.HOLD
        with self.assertRaises(OnHold):
            self.tools.start(
                "get_artifact",
                **self.base,
                project_id="other",
                purpose_id="wall",
                target_refs=(CASE,),
                version_refs=(RULE,),
            )
        current = self.check.call_args.args[0]
        self.assertEqual((current.project_id, current.purpose_id), ("other", "wall"))
        self.assertEqual(current.target_refs, (CASE,))


class WorkflowContextTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.run_cli("project", "create", "demo")

    def workflow(self, body, **options):
        Path("workflows/inspect_ctx.py").write_text(body, encoding="utf-8")
        return self.run_cli(
            "workflow",
            "run",
            "inspect_ctx",
            "private input",
            "--team",
            "demo",
            "--project",
            "demo",
            **options,
        )

    def test_workflow_adapter(self):
        Path("workflows/inspect_ctx.dependencies.yaml").write_text(
            "children: [{name: child, role: reviewer}]"
        )
        Path("workflows/child.py").write_text(
            "import json\nasync def run(ctx, task): return json.dumps(ctx.execution.history())"
        )
        result = self.workflow(
            "import json\nasync def run(ctx, task):\n"
            "    child = await ctx.run('child', task, role='reviewer')\n"
            "    return json.dumps([ctx.execution.history(), json.loads(child['response'])])"
        )
        root, child = json.loads(result["response"])
        self.assertEqual(root["job_id"], child["parent_job_id"])
        self.assertEqual(root["executor_id"], child["requester_id"])
        self.assertEqual(child["role_id"], "reviewer")
        self.assertEqual(child["config_version"], root["config_version"])
        self.assertNotEqual(root["session_id"], child["session_id"])
        self.assertNotIn("private input", json.dumps(self.run_cli("job", "list")))

    def test_old_role_cannot_write_after_transfer(self):
        Path("workflows/inspect_ctx.dependencies.yaml").write_text(
            "children: [{name: stale, role: reviewer}]"
        )
        Path("workflows/stale.py").write_text(
            "import yaml\nfrom pathlib import Path\nasync def run(ctx, task):\n"
            "    p = Path('teams/demo.yaml')\n"
            "    team = yaml.safe_load(p.read_text(encoding='utf-8'))\n"
            "    team['members']['other'] = team['members'].pop('reviewer')\n"
            "    team['proposers'] = ['secretary']\n"
            "    p.write_text(yaml.safe_dump(team), encoding='utf-8')\n"
            "    ctx.note('late write')\n"
            "    return 'ok'"
        )
        error = self.workflow(
            "async def run(ctx, task):\n"
            "    return (await ctx.run('stale', task, role='reviewer'))['response']",
            error=True,
        )
        self.assertIn("担当", error)
        self.assertNotIn("late write", json.dumps(self.run_cli("job", "show", "2")))
