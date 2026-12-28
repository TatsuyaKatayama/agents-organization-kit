import asyncio
from unittest.mock import patch

from test_cli import OrganizationCase

from agokit import dispatch
from agokit.execution import Access
from agokit.ledger import read_only
from agokit.organization import Organization
from examples.add_echo import add_echo


class ConversationTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.run_cli("project", "create", "demo")
        self.org = Organization.load(self.root)

    def history(self, *args):
        return self.run_cli("session", "history", "--project", "demo", *args)

    def test_ask_and_incremental_read(self):
        self.assertEqual(self.history(), [])
        with patch("agokit.dispatch.bounded_prompt", wraps=dispatch.bounded_prompt) as send:
            answer = self.run_cli("ask", "checker-local", "one", "--project", "demo")
            summary = self.history()
            self.assertEqual([e["kind"] for e in summary], ["request", "response"])
            self.assertTrue(all("body" not in e for e in summary))
            (first,) = self.history("--body", "--limit", "1")
            (last,) = self.history("--body", "--after", str(first["id"]))
            self.assertEqual(first["workflow"], "ask")
            self.assertEqual(first["body"], "one")
            self.assertEqual(last["body"], answer["response"])
            self.assertEqual(last["job"], answer["job"])
            self.assertEqual(last["usage"], answer["usage"])
            self.assertEqual(last["work_result"], answer["work_result"])
            self.assertEqual(last["agent"], "checker")
            self.assertEqual(send.await_count, 1)
        self.run_cli("project", "create", "other")
        self.assertEqual(self.run_cli("session", "history", "--project", "other", "--body"), [])
        self.run_cli("session", "history", "--project", "demo", "--limit", "0", error=True)

    def test_service_agent_uses_standard_ask(self):
        from agokit.ledger import connect
        from agokit.operations import OperationService
        from agokit.service_queue import Queue
        from agokit.service_runtime import execute

        key = self.run_cli("setup")["candidate"]
        self.run_cli("deployment", "test", "checker-local", "--candidate", key, "--connect")
        self.run_cli("setup", "--apply", key)
        org = Organization.load(self.root)
        with connect(org) as db:
            ops = OperationService(db)
            ops.start()
            queue = Queue(db)
            queue.enqueue(
                {
                    "schema": 1,
                    "id": "assign",
                    "procedure": "agent/checker-local",
                    "project": "demo",
                    "inputs": {"task": "draft"},
                }
            )
            row = queue.get("assign")
        result = asyncio.run(execute(org, row))
        request, reply = self.history("--body")
        self.assertEqual((request["run"], request["workflow"]), ("assign", "ask"))
        self.assertEqual(reply["body"], result["response"])

    def test_workflow_context(self):
        result = self.run_cli(
            "workflow", "run", "review", "two", "--team", "demo", "--project", "demo"
        )
        events = self.history("--body")
        self.assertEqual([r["kind"] for r in events], ["start", "request", "response", "finish"])
        start, request, reply, finish = events
        self.assertTrue(all(e["run"] == start["run"] for e in events))
        self.assertEqual(request["parent_job"], result["job"])
        self.assertEqual(request["role"], "reviewer")
        self.assertEqual(request["stage"], "相談")
        self.assertEqual(start["workflow"], "consult")
        self.assertEqual(reply["body"], result["response"])
        self.assertEqual(finish["state"], "completed")

    def test_parallel_runs_keep_separate_context_and_skip_replay(self):
        from agokit.library import WorkflowLibrary

        async def consult(params, key):
            reply = await dispatch.ask(self.org, "checker-local", "demo", params["question"])
            return {"job": reply["job"], "response": reply["response"]}

        lib = WorkflowLibrary(
            self.root / "runs",
            actor="secretary",
            operations={"consult": consult},
            authorize=lambda *_: True,
            journal=(self.org, "demo"),
        )

        async def run(key):
            return await lib.run(key, "consult", {"question": key, "role": "reviewer"})

        async def parallel():
            a, b = await asyncio.gather(run("first"), run("second"))
            self.assertEqual(a, await run("first"))
            return a, b

        results = asyncio.run(parallel())
        history = self.history("--body")
        self.assertEqual(len(history), 8)
        for result in results:
            start, request, reply, end = [e for e in history if e["run"] == result["run"]]
            self.assertEqual(request["body"], result["run"])
            self.assertEqual(reply["body"], result["answer"]["response"])
            self.assertEqual(start["kind"], "start")
            self.assertEqual(end["kind"], "finish")

    def test_direct_core_and_protected_content(self):
        asyncio.run(
            dispatch.ask(
                self.org,
                "checker-local",
                "demo",
                "sensitive",
                refs=("file",),
                check=lambda *_: Access.ALLOW,
            )
        )
        entries = self.history("--body")
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(row["content"] == "protected" and "body" not in row for row in entries))
        with read_only(self.org) as ledger:
            self.assertFalse(
                ledger.db.execute(
                    "SELECT 1 FROM conversation_events WHERE body IS NOT NULL"
                ).fetchone()
            )
        answer = asyncio.run(dispatch.ask(self.org, "checker-local", "demo", "public"))
        self.assertEqual(self.history("--body")[-1]["body"], answer["response"])
