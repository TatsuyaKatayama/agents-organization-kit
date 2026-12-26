import asyncio
import json
from unittest.mock import patch

from test_cli import OrganizationCase

from agokit.knowledge import catalog
from agokit.ledger import read_only
from agokit.organization import Organization
from agokit.organization_review import CHECKS, owner_decision, review_organization
from agokit.run_store import digest
from agokit.work_analysis import analysis_tools, validate_work_analysis


class DesignTest(OrganizationCase):
    def test_knowledge(self):
        rows = catalog()
        self.assertEqual(len(rows), 15)
        full = self.run_cli("design", "knowledge")["items"]
        index = self.run_cli("design", "knowledge", "--index")["items"]
        self.assertEqual(full, list(rows.values()))
        self.assertEqual(index, [{"id": r["id"], "name": r["name"]} for r in full])
        self.assertEqual(
            self.run_cli("design", "knowledge", "mint-07", "--index")["items"], [index[6]]
        )
        for code, item in rows.items():
            self.assertTrue(set(item["related"]) <= rows.keys())
            self.assertIn("2001" if code == "COORD-06" else "1983", item["source"])
            self.assertTrue(item["summary"] and item["example"])
        self.assertEqual(self.run_cli("design", "knowledge", "MINT-07")["items"], [rows["MINT-07"]])
        self.assertIn("organization-reviewer", self.run_cli("status")["agents"])
        self.assertFalse(self.run_cli("design", "install")["added"])
        self.assertIn("独立", (self.root / "agents/secretary.md").read_text(encoding="utf8"))
        self.assertIn(
            "review-organization",
            (self.root / "skills/agokit-management/SKILL.md").read_text(encoding="utf8"),
        )

    def test_analysis(self):
        t = {
            "id": "x",
            "name": "build",
            "duty": "A",
            "basis": "source",
            "skills": ["python"],
            "criteria": "test",
            "dependencies": [],
        }
        d = {
            "analysis": "a",
            "job": "dev",
            "version": "1",
            "duties": [{"id": "A", "name": "Dev"}],
            "tasks": [t, dict(t, id="y", dependencies=["x"])],
        }
        path = self.root / "data.json"
        path.write_text(json.dumps(d), encoding="utf8")
        self.assertTrue(self.run_cli("design", "validate", str(path))["ok"])
        binding = analysis_tools("1").resolve("validate_work_analysis").binding
        self.assertTrue(binding.readonly)
        self.assertTrue(asyncio.run(binding.function(None, json.dumps(d)))["ok"])
        org = Organization.load(self.root)
        with read_only(org) as db:
            self.assertEqual(db.db.execute("SELECT COUNT(*) FROM task_analysis").fetchone()[0], 0)
        for change in (
            {"duty": "absent"},
            {"dependencies": ["missing"]},
            {"dependencies": ["y"]},
            {"id": "y"},
            {"skills": []},
            {"basis": " "},
        ):
            bad = dict(d, tasks=[t | change, d["tasks"][1]])
            self.assertTrue(validate_work_analysis(bad), change)
        self.assertEqual(self.run_cli("design", "record", str(path))["count"], 2)
        self.assertIn("登録済み", self.run_cli("design", "record", str(path), error=True))
        with read_only(org) as db:
            self.assertEqual(db.db.execute("SELECT COUNT(*) FROM task_analysis").fetchone()[0], 2)
            self.assertEqual(db.db.execute("SELECT COUNT(*) FROM task_links").fetchone()[0], 1)

    def prepare(self):
        self.run_cli("project", "create", "test")
        self.run_cli("runtime", "add", "engine", "--command", "python")
        for name in ("secretary", "organization-reviewer", "organization-designer"):
            self.run_cli("deployment", "add", name, "--agent", name, "--runtime", "engine")
        self.org = Organization.load(self.root)
        self.design = {"id": "team", "version": "1", "body": {"goal": "fast"}}
        self.reply = {
            "checks": dict.fromkeys(CHECKS, "pass"),
            "evidence": dict.fromkeys(CHECKS, "ref"),
            "sha256": digest(self.design),
        }

        async def ask(org, dep, project, prompt):
            return {
                "state": "approval",
                "stop_reason": "end_turn",
                "job": 42,
                "response": json.dumps(self.reply),
            }

        self.ask = self.enterContext(patch("agokit.dispatch.ask", side_effect=ask))

    def review(self, key, **kw):
        return asyncio.run(
            review_organization(
                self.org,
                "test",
                key,
                self.design,
                "secretary",
                "organization-reviewer",
                designer="organization-designer",
                expected_version=self.design["version"],
                expected_sha256=digest(self.design),
                **kw,
            )
        )

    def test_review_expected_version_sha_and_designer(self):
        self.prepare()

        def call(**kw):
            return asyncio.run(
                review_organization(
                    self.org, "test", "w2", self.design, secretary="secretary", **kw
                )
            )

        good = {
            "expected_version": "1",
            "expected_sha256": digest(self.design),
            "designer": "organization-designer",
            "reviewer": "organization-reviewer",
        }

        self.assertEqual(call(reviewer="organization-reviewer")["state"], "held")
        self.assertEqual(self.review("a")["state"], "owner_pending")
        self.assertEqual(self.ask.call_count, 1)

        # 三項目が揃い一致する場合は審査へ進む。
        self.assertEqual(call(**good)["state"], "owner_pending")
        self.assertEqual(self.ask.call_count, 2)

        # 期待版の不一致は held。dispatch しない。
        for bad in (
            dict(good, expected_version="2"),
            dict(good, expected_sha256="0" * 64),
        ):
            before = self.ask.call_count
            self.assertEqual(call(**bad)["state"], "held", bad)
            self.assertEqual(self.ask.call_count, before, bad)

        # 審査担当と設計担当の兼任は held。dispatch しない。
        before = self.ask.call_count
        self.assertEqual(
            call(**dict(good, designer="organization-reviewer", reviewer="organization-reviewer"))[
                "state"
            ],
            "held",
        )
        self.assertEqual(self.ask.call_count, before)

    def test_initial_plan_cli(self):
        from hashlib import sha256

        from agokit.bootstrap import ScriptDriver
        from agokit.deployment import Deployment
        from agokit.setup import SetupService

        self.prepare()
        names = ["secretary", "organization-designer", "organization-reviewer"]
        for name in names:
            path = self.root / "deployments" / (name + ".yaml")
            path.write_text(path.read_text(encoding="utf8") + "\ndelivery: true\n", encoding="utf8")
        org = Organization.load(self.root, draft=True)
        candidate = SetupService(org).plan()["candidate"]
        pin = ScriptDriver.pin(b"check")
        definitions = {
            name: {
                "agent": name,
                "version": Deployment.load(org, name, resolve=False).summary()["revision"],
                "sha256": sha256((org.root / "agents" / (name + ".md")).read_bytes()).hexdigest(),
            }
            for name in names
        }
        data = {
            "candidate": candidate,
            "machines": dict.fromkeys(names, "C"),
            "workspace_roles": dict.fromkeys(names, "read"),
            "definitions": definitions,
            "procedures": {pin: {"check": "check"}},
            "requirements": [
                {
                    "phase": "common",
                    "deployment": "secretary",
                    "name": "client",
                    "version": "1",
                    "acceptance": "ok",
                    "limit": "1",
                    "procedure": pin,
                }
            ],
            "expires": "2099-01-01T00:00:00+00:00",
            "project": "test",
            "contract": "install",
        }
        path = self.root / "config.json"
        path.write_text(json.dumps(data))
        args = ("service", "initial-setup-stage", "common", "config.json")
        self.assertFalse(self.run_cli(*args)["applied"])
        definitions["secretary"]["sha256"] = "a" * 64
        path.write_text(json.dumps(data))
        self.run_cli(*args, error=True)

    def test_standard_templates(self):
        designer = self.root / "agents/organization-designer.md"
        flow = self.root / "workflows/initial_setup.py"
        original = designer.read_bytes()
        designer.unlink()
        flow.write_text("# local edits", encoding="utf8")
        result = self.run_cli("design", "install")
        self.assertEqual(result["added"], ["agents/organization-designer.md"])
        self.assertEqual(designer.read_bytes(), original)
        self.assertIn("workflows/initial_setup.py", result["diff"])
        self.assertEqual(flow.read_text(encoding="utf8"), "# local edits")
        self.assertFalse(self.run_cli("design", "install")["added"])

    def test_review(self):
        self.prepare()
        self.assertEqual(self.review("a", authorize=lambda *a: False)["state"], "held")
        self.assertEqual(self.ask.call_count, 0)
        for _ in range(2):
            r = self.review("a")
            self.assertEqual(r["state"], "owner_pending", r)
        self.assertEqual(self.ask.call_count, 1)

        async def decision(p, key):
            return dict(p, actor="owner", choice="approve", evidence="signed")

        def approve():
            return asyncio.run(
                owner_decision(
                    self.org,
                    "test",
                    "a",
                    self.design,
                    owner="owner",
                    authorize=lambda *a: True,
                    decision=decision,
                )
            )

        self.assertEqual(approve()["branch"], "approve")
        self.design["version"] = "2"
        self.assertEqual(approve()["state"], "held")
        self.assertEqual(self.review("a")["state"], "held")
        self.assertEqual(self.ask.call_count, 1)

    def test_invalid_review(self):
        self.prepare()
        original = self.reply
        for i, bad in enumerate(
            [
                {"sha256": "other"},
                {"evidence": {}},
                {"checks": {}},
                {"checks": dict(original["checks"], 戦略=["x"])},
                {"checks": dict(original["checks"], 戦略="unknown")},
                {"evidence": dict(original["evidence"], 人材=" ")},
            ]
        ):
            self.reply = original | bad
            self.assertEqual(self.review(str(i))["state"], "held")
        self.ask.side_effect = TimeoutError()
        for _ in range(2):
            self.assertEqual(self.review("lost")["state"], "held")
        self.assertEqual(self.ask.call_count, 7)

    def test_revision(self):
        self.prepare()
        self.reply["checks"]["戦略"] = "fail"
        self.assertEqual(self.review("first")["state"], "revise")
        self.design["version"] = "2"
        self.reply["sha256"] = digest(self.design)
        self.reply["checks"]["戦略"] = "pass"
        self.assertEqual(self.review("bypass")["state"], "held")
        args = {"previous": "first", "diff": "changed", "impact": "goal"}
        self.assertEqual(self.review("bad", **args)["state"], "held")
        self.reply["disposition"] = {"戦略": "fixed"}
        self.assertEqual(self.review("good", **args)["state"], "owner_pending")
