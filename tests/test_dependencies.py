from pathlib import Path
from unittest.mock import patch

from test_cli import OrganizationCase

from agokit.authoring import workflow_check, workflow_create
from agokit.dependencies import DependencyHold, inspect_plan, sha
from agokit.ledger import connect
from agokit.library import VERSION
from agokit.organization import Organization
from agokit.service_runtime import pinned, verify_pin
from examples.add_echo import add_echo


class Dependencies(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.run_cli("project", "create", "demo")
        self.org = Organization.load(self.root)
        self.folder = Path("workflows")
        self.define("leaf")

    def define(self, name, children="", body="return task"):
        (self.folder / f"{name}.py").write_text(f"async def run(ctx,task):\n    {body}\n")
        if children:
            (self.folder / f"{name}.dependencies.yaml").write_text("children: [" + children + "]")

    def run_parent(self, error=True):
        return self.run_cli(
            "workflow",
            "run",
            "parent",
            "leaf",
            "--team",
            "demo",
            "--project",
            "demo",
            "--by",
            "secretary",
            error=error,
        )

    def test_managed_parent_requires_approved_pair(self):
        from agokit.configuration import load_version
        from agokit.dependencies import build
        from agokit.setup import SetupService
        from agokit.workflows import Team

        candidate = self.run_cli("setup")
        org = load_version(self.root, candidate["config"])
        team = Team.load(org, "demo")
        with connect(org) as db, self.assertRaisesRegex(DependencyHold, "UNAPPROVED"):
            build(db, org, "request", team, "demo")
        SetupService(self.org).apply(candidate["candidate"])
        with connect(org) as db:
            self.assertEqual(
                build(db, org, "request", team, "demo").records["approved_config"],
                candidate["config"],
            )
            (org.root / "workflows/request.dependencies.yaml").write_text(
                "children: [{name: review}] # swap"
            )
            with self.assertRaisesRegex(DependencyHold, "DEPENDENCY_CHANGED"):
                build(db, org, "request", team, "demo")

    def test_relative_root_and_standard_cycle(self):
        org = Organization.load(Path("."))
        self.assertEqual(inspect_plan(org, "leaf").root, "leaf")
        self.define(
            "parent", "{kind: standard, name: user_workflow, inputs: {name: parent, team: demo}}"
        )
        self.assertIn("DEPENDENCY_CYCLE", self.run_parent())

    def test_standard_dynamic_shape(self):
        self.define(
            "parent",
            "{kind: standard, name: user_workflow, inputs: {name: leaf, team: demo}}",
            """return await ctx.standard('x','user_workflow',{'name':'review','team':'demo'})""",
        )
        self.assertIn("CANDIDATE_OUTSIDE_PIN", self.run_parent())

    def test_preflight_before_effects(self):
        self.define("parent", "{name: mid}", "await ctx.consult('reviewer', task)\n    return task")
        self.define("mid", "{name: missing}")
        with (
            patch("agokit.dispatch.ask") as send,
            patch("agokit.library.Step.effect") as submit,
            patch("agokit.budgets.BudgetManager.reserve") as reserve,
        ):
            self.assertIn("parent → mid → missing", self.run_parent())
            self.assertEqual((send.call_count, submit.call_count, reserve.call_count), (0, 0, 0))
        self.assertEqual(self.run_cli("job", "list"), [])

    def test_diamond_limit_cycle(self):
        self.define("parent", "{name: left},{name: right}")
        for name in ("left", "right"):
            self.define(name, "{name: leaf}")
        self.assertEqual(
            workflow_check(self.org, "parent")["dependencies"], ["leaf", "left", "right"]
        )
        limits = self.folder / "dependency_limits.yaml"
        for setting in ("references: 4", "candidates: 1"):
            limits.write_text(setting)
            with self.assertRaises(DependencyHold):
                inspect_plan(self.org, "parent")
        limits.write_text("{}")
        self.define("leaf", "{name: parent}")
        self.assertIn("DEPENDENCY_CYCLE", self.run_parent())

    def test_dynamic_unlisted_and_alias(self):
        self.define("parent", body="return await ctx.run(task,task)")
        self.assertIn("DEPENDENCY_UNDECLARED", self.run_parent())
        self.define("parent", "{name: review}", "alias=ctx\n    return await alias.run(task,task)")
        self.assertTrue(workflow_check(self.org, "parent")["warnings"])
        self.assertIn("CANDIDATE_OUTSIDE_PIN", self.run_parent())
        self.assertEqual(len(self.run_cli("job", "list")), 1)

    def test_swapped_before_child(self):
        self.define(
            "parent",
            "{name: leaf}",
            "from pathlib import Path\n    Path('workflows/leaf.py').write_text('async def run(ctx,task): return 1')\n    return await ctx.run(task,task)",
        )
        self.assertIn("DEPENDENCY_CHANGED", self.run_parent())
        self.assertEqual(len(self.run_cli("job", "list")), 1)

    def test_service_standard_grandchild(self):
        self.define("parent", "{name: leaf}")
        spec = {
            "project": "demo",
            "procedure": "standard/sequence",
            "inputs": {
                "steps": [
                    {
                        "name": "user_workflow",
                        "version": VERSION,
                        "inputs": {"name": "parent", "team": "demo", "task": "private text"},
                    }
                ]
            },
        }
        with connect(self.org) as db:
            row = {"pin": pinned(db, spec)}
            self.assertNotIn("private text", row["pin"])
            verify_pin(db, row, spec)
            (self.folder / "leaf.dependencies.yaml").write_text("children: []")
            with self.assertRaisesRegex(ValueError, "leaf"):
                verify_pin(db, row, spec)
            db.db.execute(
                "INSERT INTO invalid_versions VALUES ('workflow','leaf',?,'test','today')",
                (sha((self.folder / "leaf.py").read_bytes()),),
            )
            with self.assertRaisesRegex(DependencyHold, "失効"):
                pinned(db, spec)

    def test_generate_and_repeat(self):
        workflow_create(self.org, "parent", "demo", ["@leaf", "@leaf"])
        self.assertEqual(self.run_parent(False)["response"], "leaf")
        self.assertEqual(len(self.run_cli("job", "list")), 3)
