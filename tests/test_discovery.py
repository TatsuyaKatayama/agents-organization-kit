import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import test_workflow_gate as fixtures

from agokit.discovery import DiscoveryService, search_visible, snippet
from agokit.execution import Access, ExecutionContext
from agokit.publication import PROCEDURE, PublicationRegistry, install
from agokit.registry import ToolRegistry
from agokit.workflow_gate import interact
from agokit.workflows import run_workflow


class DiscoveryTest(fixtures.OrganizationCase):
    def test_excerpts_are_only_built_up_to_the_limit(self):
        docs = {
            str(i): {
                "name": str(i),
                "version": "1",
                "kind": "doc",
                "category": "docs",
                "purpose": "help",
                "aliases": [],
                "excerpt": "help",
            }
            for i in range(100)
        }
        with patch("agokit.discovery.snippet", wraps=snippet) as render:
            result = search_visible(docs, "help", True)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["items"]), 5)
        self.assertLessEqual(render.call_count, 6)

    def setUp(self):
        super().setUp()
        self.run_cli("project", "create", "test")
        self.run_cli("runtime", "add", "engine", "--command", "python")
        self.run_cli("skill", "add", "verify", "--instructions", "review")
        self.run_cli("agent", "add", "alpha", "--skill", "verify", "--instructions", "ok")
        self.run_cli("deployment", "add", "alpha", "--agent", "alpha", "--runtime", "engine")
        self.run_cli("team", "add", "team", "--member", "alpha=alpha")
        self.org = fixtures.Organization.load(self.root)
        install(self.org)
        self.registry = ToolRegistry("1", {})
        self.admin = PublicationRegistry(self.org, self.registry)
        self.denied = set()
        self.service = DiscoveryService(
            self.org,
            self.registry,
            lambda c, p: Access.DENY if p in self.denied else Access.ALLOW,
            "team",
        )
        self.ctx = ExecutionContext(
            organization_id=self.org.name,
            config_version="1",
            requester_id=self.org.secretary,
            executor_id=self.org.secretary,
            role_id="secretary",
            project_id="test",
            call_path=("search_docs",),
            deadline=datetime.now(UTC) + timedelta(minutes=2),
        )

    def draft(self, **kw):
        return self.admin.prepare(
            "test",
            "team",
            **dict(
                {
                    "name": "manual",
                    "kind": "doc",
                    "version": "v1",
                    "readers": ["secretary"],
                    "expires": self.ctx.deadline.isoformat(),
                    "category": "指南",
                    "purpose": "目的",
                    "tests": "sample",
                    "excerpt": "first\nＡＢＣ" + "本" * 220,
                },
                **kw,
            ),
        )

    def run_pub(self, token, resume=None):
        return asyncio.run(run_workflow(self.org, PROCEDURE, "test", "team", token, resume=resume))

    def approve(self, token):
        start = self.run_pub(token)
        for action in ("request", "approved"):
            interact(self.org, start["job"], "secretary", action, start["event"], "ok")
        return start["job"]

    def test_concepts(self):
        from agokit.knowledge import reading

        for bad in ("MINT-01", ["unknown"], ["MINT-01", "MINT-01"]):
            with self.assertRaises(ValueError):
                self.draft(concept_ids=bad)
        token = self.draft(
            concept_ids=["MINT-07", "COORD-01"], technical_uses=["SSH"], excerpt=reading("MINT-07")
        )
        self.run_pub(token, self.approve(token))

        def find(q):
            return self.service.search_docs(self.ctx, q)["status"]

        self.assertEqual(find("相互調整 & SSH"), "ok")
        self.assertEqual(find("COORD-01 & MINT-07"), "ok")
        self.assertEqual(find("相互調整 & GPU"), "empty")
        self.admin.revoke(token)
        self.assertEqual(find("相互調整"), "empty")

    def test_doc(self):
        token = self.draft()

        def search():
            return self.service.search_docs(self.ctx, "abc")

        self.assertEqual(search()["status"], "empty")
        job = self.approve(token)
        self.assertEqual(search()["status"], "empty")
        result = self.run_pub(token, job)
        self.assertEqual(result["response"], "active")
        hit = search()["items"][0]
        self.assertEqual(hit["line"], 2)
        self.assertEqual(len(hit["excerpt"]), 200)
        self.assertEqual(
            set(self.service.tools().tools),
            {"search_docs", "search_capabilities", "inspect_capability", "organization_lookup"},
        )
        self.denied.add("discovery.read.manual")
        self.assertEqual(search()["status"], "empty")
        self.denied.clear()
        self.assertEqual(
            self.service.search_docs(replace(self.ctx, executor_id="fake"), "abc")["status"],
            "unavailable",
        )
        self.assertEqual(self.service.search_docs(self.ctx, "a" * 129)["status"], "invalid")
        self.admin.revoke(token)
        self.assertEqual(search()["status"], "empty")
        with self.assertRaises(ValueError):
            self.admin.build(token)

    def test_approval_rollback_and_recovery(self):
        from unittest.mock import patch

        from agokit.ledger import connect, read_only

        token = self.draft()
        job = self.approve(token)
        with (
            patch("agokit.publication.commit_publication", side_effect=ValueError("abort")),
            self.assertRaises(ValueError),
        ):
            self.run_pub(token, job)
        with read_only(self.org) as db:
            self.assertEqual(db.db.execute("SELECT count(*) FROM approval_uses").fetchone()[0], 0)
        with (
            patch.object(PublicationRegistry, "build", side_effect=ValueError("lost")),
            self.assertRaises(ValueError),
        ):
            self.run_pub(token, job)
        self.assertEqual(self.admin.refresh()[token], "active")
        self.assertEqual(self.service.search_docs(self.ctx, "abc")["status"], "ok")
        with self.assertRaises(ValueError):
            self.run_pub(token, job)
        with connect(self.org) as db:
            self.assertEqual(db.db.execute("SELECT count(*) FROM approval_uses").fetchone()[0], 1)
            db.db.execute("UPDATE publications SET use_id=NULL")
        self.assertEqual(self.service.search_docs(self.ctx, "abc")["status"], "empty")

    def test_workflow(self):
        path = self.org.root / "workflows" / "sample.py"
        path.write_text("async def run(ctx,task): return task", encoding="utf8")
        token = self.draft(
            name="sample",
            kind="workflow",
            excerpt="",
            aliases=["利用"],
            concept_ids=["MINT-07", "COORD-01"],
            technical_uses=["SSH"],
            related=["secret"],
            example="use",
            constraints="review",
        )
        self.run_pub(token, self.approve(token))
        found = self.service.search_capabilities(self.ctx, "利用")
        self.assertEqual(found["items"][0]["name"], "sample")
        detail = self.service.inspect_capability(self.ctx, "sample", "v1")["items"][0]
        self.assertEqual((detail["related"], detail["example"]), ([], "use"))
        self.assertEqual(detail["concept_ids"], ["MINT-07", "COORD-01"])
        self.assertEqual(
            self.service.search_capabilities(self.ctx, "相互調整 & SSH")["status"], "ok"
        )
        self.denied.add("discovery.read.sample")
        self.assertEqual(self.service.search_capabilities(self.ctx, "MINT-07")["status"], "empty")
        self.denied.clear()
        self.assertEqual(
            self.service.inspect_capability(self.ctx, "sample", "old")["status"], "unavailable"
        )
        path.write_text("# drift", encoding="utf8")
        self.assertEqual(self.service.search_capabilities(self.ctx, "利用")["status"], "empty")
        self.assertEqual(self.admin.refresh()[token], "hidden")

    def test_tool(self):
        from agokit.gate_tools import registry

        reg = registry(self.org)
        self.admin.registry = self.service.registry = reg
        token = self.draft(name="meeting", kind="tool", excerpt="", tests="test_workflow_gate")
        self.assertEqual(self.run_pub(token, self.approve(token))["response"], "building")
        self.service.tools()
        self.assertEqual(self.service.search_capabilities(self.ctx, "meeting")["status"], "ok")
        self.denied.add("route.meeting")
        self.assertEqual(self.service.search_capabilities(self.ctx, "meeting")["status"], "empty")
        self.denied.clear()
        self.service.registry = self.registry
        self.assertEqual(self.service.search_capabilities(self.ctx, "meeting")["status"], "empty")

    def test_cli(self):
        import json

        self.run_cli("catalog", "install")
        self.run_cli("workflow", "check", PROCEDURE)
        path = self.root / "draft.json"
        path.write_text(
            json.dumps(
                {
                    "project": "test",
                    "team": "team",
                    "kind": "doc",
                    "name": "help",
                    "version": "1",
                    "category": "help",
                    "purpose": "help",
                    "tests": "ok",
                    "expires": self.ctx.deadline.isoformat(),
                    "readers": ["secretary"],
                    "excerpt": "sample",
                }
            ),
            encoding="utf8",
        )
        token = self.run_cli("catalog", "prepare", str(path))["token"]
        self.assertEqual(self.run_cli("catalog", "refresh"), {})
        self.run_cli("catalog", "revoke", token)

    def test_bridge(self):
        import json
        from unittest.mock import patch

        from agokit.bridge import RequestBridge
        from agokit.dispatch import ask
        from agokit.execution import ToolExecutor
        from agokit.ledger import connect

        token = self.draft(readers=["alpha"])
        self.run_pub(token, self.approve(token))
        bridge = RequestBridge(
            self.service.tools(),
            ToolExecutor(self.service.check),
            {"alpha": {"search_docs": {"here": self.service.scope()}}},
            self.service,
        )

        async def turn(client, dep, cwd, task):
            client.external_id = "ext" + str(client.job)
            with connect(self.org) as db:
                db.bind_acp(client.session, client.external_id)
            hint = bridge.present(client, dep, task)
            self.assertIn("指南", hint)
            self.assertNotIn("ＡＢＣ", hint)
            self.assertLessEqual(len(hint) - len(task), 400)
            client.chunks.append(
                json.dumps(
                    {
                        "agokit_request": {
                            "request_id": client.request,
                            "operation": "search_docs",
                            "target": "here",
                            "args": {"query": "abc"},
                        }
                    }
                )
            )
            if block:
                self.denied.add("discovery.docs")
            return "end_turn"

        for block in (False, True):
            with patch("agokit.dispatch.turn", turn):
                result = asyncio.run(
                    ask(self.org, "alpha", "test", "task", bridge=bridge, route_role="alpha")
                )
            self.assertEqual(result["management"].status, "denied" if block else "success")

        with self.assertRaisesRegex(ValueError, "役割別"):
            asyncio.run(ask(self.org, "alpha", "test", "again", source=result["session"]))

    def test_directory_request(self):
        import json
        from unittest.mock import patch

        from agokit.bridge import RequestBridge
        from agokit.dispatch import ask
        from agokit.execution import ToolExecutor
        from agokit.ledger import connect

        bridge = RequestBridge(
            self.service.tools(),
            ToolExecutor(self.service.check),
            {"alpha": {"organization_lookup": {"here": self.service.scope()}}},
            self.service,
        )

        async def turn(client, dep, cwd, task):
            client.external_id = "org-query"
            with connect(self.org) as db:
                db.bind_acp(client.session, client.external_id)
            self.assertIn("organization_lookup", bridge.present(client, dep, task))
            client.chunks.append(
                json.dumps(
                    {
                        "agokit_request": {
                            "request_id": client.request,
                            "operation": "organization_lookup",
                            "target": "here",
                            "args": {"query": "member:alpha"},
                        }
                    }
                )
            )
            return "end_turn"

        with patch("agokit.dispatch.turn", turn):
            result = asyncio.run(
                ask(self.org, "alpha", "test", "task", bridge=bridge, route_role="alpha")
            )
        self.assertEqual(result["management"].value["role"], "alpha")

    def test_directory_scope(self):
        from dataclasses import replace

        ctx = replace(
            self.ctx, call_path=("organization_lookup",), target_refs=(self.service.scope(),)
        )
        self.assertTrue(self.service.allowed(ctx, "organization_lookup", self.service.scope()))
        self.denied.add("discovery.organization")
        self.assertFalse(self.service.allowed(ctx, "organization_lookup", self.service.scope()))

    def test_expiry_and_output_budget(self):
        from unittest.mock import patch

        from agokit.discovery import bounded
        from agokit.publication import canonical

        token = self.draft()
        self.run_pub(token, self.approve(token))
        with patch("agokit.publication.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.ctx.deadline
            self.assertEqual(self.service.search_docs(self.ctx, "abc")["status"], "empty")
        for size, count in ((5, 5), (900, 2)):
            result = bounded([{"name": "項" * size}] * 8)
            self.assertLessEqual(len(canonical(result)), 2000)
            self.assertEqual(len(result["items"]), count)
            self.assertTrue(result["truncated"])

    def test_stage(self):
        from agokit.execution import VersionRef
        from agokit.gate_tools import registry

        self.service.registry = registry(self.org)
        start = self.run_pub(self.draft())
        ref = VersionRef("workflow_gate", str(start["job"]), start["event"])
        self.assertTrue(self.service.allowed(self.ctx, "request_approval", ref))
        self.assertFalse(self.service.allowed(self.ctx, "meeting", ref))
        interact(self.org, start["job"], "secretary", "request", start["event"], "ok")
        self.assertFalse(self.service.allowed(self.ctx, "request_approval", ref))

    def test_assigned_skill(self):
        from agokit.workflows import Team, _deployment

        agent, ref = _deployment(self.org, Team.load(self.org, "team"), "alpha")
        token = self.draft(name="verify", kind="skill", excerpt="", readers=["alpha", "secretary"])
        self.run_pub(token, self.approve(token))
        actor = replace(self.ctx, executor_id=agent, role_id="alpha", deployment_ref=ref)

        def find(ctx):
            return self.service.search_capabilities(ctx, "verify")["status"]

        self.assertEqual(find(actor), "ok")
        self.assertEqual(find(self.ctx), "empty")
        self.assertEqual(find(replace(actor, project_id="other")), "empty")
        self.assertEqual(find(replace(actor, organization_id="other")), "unavailable")
        self.assertEqual(find(replace(actor, config_version="old")), "offline")
        self.assertEqual(find(replace(actor, deadline=datetime.now(UTC))), "unavailable")
        (self.org.root / "skills" / "verify" / "SKILL.md").unlink()
        self.assertEqual(find(actor), "offline")

    def test_generated_withdrawal(self):
        from agokit.compiler import generate, publish, withdraw

        path = self.root / "route.yaml"
        path.write_text(
            'name: verify\nversion: "1"\nstart: build\nsteps:\n  build: {role: alpha, kind: work, choices: {done: $end}}\n',
            encoding="utf8",
        )
        args = (self.org, "verify", path, "team")
        publish(*args, "secretary", generate(*args)["candidate"], "approval", "tests")
        token = self.draft(name="verify", kind="workflow", excerpt="")
        self.run_pub(token, self.approve(token))
        self.assertEqual(self.service.search_capabilities(self.ctx, "verify")["status"], "ok")
        withdraw(self.org, "verify", "secretary")
        self.assertEqual(self.service.search_capabilities(self.ctx, "verify")["status"], "empty")

    def test_revoke_and_failed_rebuild(self):
        import sqlite3
        from unittest.mock import Mock, patch

        from agokit.publication import publish

        token = self.draft()
        job = self.approve(token)
        self.run_pub(token, job)
        for error in (RuntimeError(), sqlite3.OperationalError()):
            with patch("agokit.publication.valid_source", side_effect=error):
                if isinstance(error, RuntimeError):
                    self.assertEqual(self.admin.build(token), "hidden")
                else:
                    with self.assertRaises(sqlite3.OperationalError):
                        self.admin.build(token)
            self.assertEqual(self.service.search_docs(self.ctx, "abc")["status"], "empty")
            self.assertEqual(self.admin.refresh()[token], "active")
        self.admin.revoke(token)
        ctx = Mock(org=self.org, project="test", job=job)
        ctx.execution.parent_job_id = None
        ctx.team.name = "team"
        with self.assertRaisesRegex(ValueError, "公開対象"):
            asyncio.run(publish(ctx, token))
        ctx.gate.assert_not_called()
