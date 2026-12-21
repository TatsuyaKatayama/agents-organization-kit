import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import yaml
from test_cli import OrganizationCase

from agokit.coordination import reconcile
from agokit.decisions import ApprovalManager, ApprovalTarget, DecisionManager
from agokit.execution import Access, OnHold, ToolExecutor, VersionRef
from agokit.ledger import connect
from agokit.organization import Organization
from agokit.permissions import PermissionManager
from examples.add_echo import add_echo


class DecisionTests(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.path = Path("teams/demo.yaml")
        self.team = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        self.team["coordination"] = {"decision": {"delegates": ["reviewer"]}}
        self.path.write_text(yaml.safe_dump(self.team), encoding="utf-8")
        self.org = Organization.load(self.root)
        self.run_cli("project", "create", "demo")
        Path("workflows/simple.py").write_text("async def run(ctx, task): return task")
        self.run_cli("workflow", "run", "simple", "input", "--project", "demo", "--team", "demo")
        self.policy = Mock(return_value=Access.ALLOW)
        self.tools = ToolExecutor(self.policy)
        self.ctx = self.tools.start(
            "publish",
            timeout=timedelta(minutes=5),
            organization_id=self.org.name,
            config_version="r1",
            project_id="demo",
            requester_id="user",
            executor_id="secretary",
            job_id=1,
            attempt_id=1,
            request_id="r1",
            target_refs=(VersionRef("artifact", "A", "v2"),),
            purpose_id="review",
            recipient_id="checker",
        )
        self.args = {"value": "private-input"}
        self.target = ApprovalTarget.for_operation(self.ctx, self.args)
        self.use = self.tools.new_use_id()

    def approve(self, role="secretary", **kwargs):
        with connect(self.org) as ledger:
            approvals = ApprovalManager(ledger)
            request = approvals.request_approval(self.target, **kwargs)
            self.assertEqual(approvals.resolve_approval(request, role, True, "ok"), "approved")
            return request

    def dispatch(self, request, handler, ctx=None, use=None, **args):
        return asyncio.run(
            self.tools.execute_approved(
                self.org, ctx or self.ctx, request, use or self.use, handler, **(args or self.args)
            )
        )

    def test_requests_aggregate_and_answer_once(self):
        with connect(self.org) as ledger:
            approvals = ApprovalManager(ledger)
            request = approvals.request_approval(self.target)
            self.assertEqual(approvals.request_approval(self.target), request)
            self.assertEqual(
                [r["id"] for r in approvals.get_pending_requests(1, "secretary")], [request]
            )
            PermissionManager(ledger).grant_delegation(1, "secretary", "reviewer", "absence")

        def answer(role):
            with connect(self.org) as ledger:
                return ApprovalManager(ledger).resolve_approval(request, role, True, "yes")

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(answer, role) for role in ("secretary", "reviewer")]
        self.assertEqual(sum(f.exception() is None for f in results), 1)
        self.assertIsInstance(next(f.exception() for f in results if f.exception()), ValueError)
        with connect(self.org) as ledger:
            self.assertEqual(ApprovalManager(ledger).get_pending_requests(1, "secretary"), [])
            self.assertEqual(len(ledger.show_job(1)["decisions"]), 1)

    def test_decision_evidence_and_withdrawal(self):
        with connect(self.org) as ledger:
            manager = DecisionManager(ledger)
            key = manager.record_decision(1, "secretary", "adopt", "C1", evidence=["evaluation:2"])
            self.assertEqual(manager.get_decision(key)["evidence"], ["evaluation:2"])
            requests = ApprovalManager(ledger)
            first = requests.request_approval(self.target)
            requests.withdraw(first, "secretary", "recheck")
            self.assertNotEqual(requests.request_approval(self.target), first)
            with self.assertRaises(ValueError):
                requests.resolve_approval(first, "secretary", True, "late")

    def test_target_binding_and_exactly_one_use(self):
        request = self.approve()
        handler = Mock(return_value="result")
        for change in (
            {"purpose_id": "other"},
            {"recipient_id": "planner"},
            {"attempt_id": 2},
            {"target_refs": (VersionRef("artifact", "A", "v3"),)},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.dispatch(request, handler, replace(self.ctx, **change))
        with self.assertRaises(ValueError):
            self.dispatch(request, handler, value="edited")
        with self.assertRaises(ValueError):
            self.dispatch(request, handler, approval_id=42)
        self.policy.return_value = Access.DENY
        with self.assertRaises(ValueError):
            self.dispatch(request, handler)
        handler.assert_not_called()
        self.policy.return_value = Access.ALLOW
        self.assertEqual(self.dispatch(request, handler), "result")
        self.assertIsNone(self.dispatch(request, handler))
        with self.assertRaises(ValueError):
            self.dispatch(request, handler, use=self.tools.new_use_id())
        handler.assert_called_once()
        job = self.run_cli("job", "show", "1")
        self.assertNotIn("private-input", json.dumps(job))
        self.assertEqual([r["state"] for r in job["uses"]], ["completed"])

    def test_delegation_revoked_after_approval_and_granted_again(self):
        def grant():
            self.run_cli(
                "workflow",
                "delegate",
                "1",
                "--by",
                "secretary",
                "--to",
                "reviewer",
                "--reason",
                "absence",
            )

        grant()
        request = self.approve("reviewer")
        self.run_cli("workflow", "revoke", "1", "--by", "secretary", "--reason", "return")
        handler = Mock()
        with self.assertRaises(ValueError):
            self.dispatch(request, handler)
        grant()
        with self.assertRaises(ValueError):
            self.dispatch(request, handler)
        handler.assert_not_called()
        with connect(self.org) as ledger:
            manager = ApprovalManager(ledger)
            manager.withdraw(request, "secretary", "re-approve")
            self.assertEqual(len(ledger.show_job(1)["decisions"]), 1)

    def test_expiry_checked_at_use(self):
        request = self.approve(expires_at=datetime.now(UTC) + timedelta(hours=1))
        with (
            patch("agokit.decisions.now", return_value="2099-01-01T00:00:00+00:00"),
            self.assertRaises(ValueError),
        ):
            self.dispatch(request, Mock())

    def test_uncertain_dispatch_blocks_until_reconciled(self):
        request = self.approve()
        handler = Mock(side_effect=ConnectionError)
        with self.assertRaises(ConnectionError):
            self.dispatch(request, handler)
        self.assertEqual(self.run_cli("status", "--snapshot")["jobs"][0]["state"], "unknown")
        with self.assertRaisesRegex(ValueError, "承認"):
            reconcile(self.org, 1, "secretary", "succeeded", "log:7")
        with self.assertRaises(OnHold):
            self.dispatch(request, handler)
        with connect(self.org) as ledger:
            self.assertIs(
                PermissionManager(ledger).evaluate_decision(1, "secretary").access, Access.HOLD
            )
            manager = ApprovalManager(ledger)
            with self.assertRaises(OnHold):
                manager.request_approval(self.target)
            with self.assertRaises(ValueError):
                manager.reconcile(self.use, "reviewer", True, "log:7")
            manager.reconcile(self.use, "secretary", True, "log:7")
        self.assertEqual(self.run_cli("status", "--snapshot")["jobs"][0]["reasons"], ["approval"])
        self.assertIsNone(self.dispatch(request, handler))
        handler.assert_called_once()

    def test_unknown_workflow_cannot_vote_or_delegate(self):
        with connect(self.org) as ledger:
            ledger.db.execute("UPDATE jobs SET state='unknown' WHERE id=1")
            ledger.db.execute(
                "INSERT INTO operation_calls(id,kind,state,job,attempt) VALUES('w','workflow','unknown',1,1)"
            )
        for action in (("decide", "1", "accept"), ("delegate", "1", "--to", "reviewer")):
            error = self.run_cli(
                "workflow", *action, "--by", "secretary", "--reason", "try", error=True
            )
            self.assertIn("照合", error)
        self.assertEqual(self.run_cli("job", "show", "1")["decisions"], [])
        args = ("workflow", "reconcile", "1", "succeeded", "--evidence", "run:42", "--by")
        self.run_cli(*args, "reviewer", error=True)
        self.assertEqual(self.run_cli(*args, "secretary")["state"], "approval")
        with connect(self.org) as ledger:
            receipt = ledger.rows("SELECT * FROM recoveries WHERE id='operation_calls:w'")[0]
            self.assertEqual(receipt["actor"], self.org.secretary)
            self.assertEqual(receipt["evidence"], "run:42")
            self.assertEqual(receipt["outcome"], "succeeded")
        self.run_cli(*args, "secretary", error=True)
        self.run_cli("workflow", "decide", "1", "accept", "--reason", "confirmed")
        job = self.run_cli("job", "show", "1")
        self.assertEqual(job["state"], "completed")
        self.assertEqual(job["uses"][0]["state"], "completed")
        self.assertIn("reconciliation", [event["kind"] for event in job["events"]])

    def test_nonfinal_response_is_not_success(self):
        request = self.approve()
        handler = Mock(return_value={"state": "unknown"})
        with self.assertRaises(OnHold):
            self.dispatch(request, handler)
        with connect(self.org) as ledger:
            ApprovalManager(ledger).reconcile(self.use, "secretary", False, "failure:2")
        with self.assertRaises(ValueError):
            self.dispatch(request, handler, use=self.tools.new_use_id())
        handler.assert_called_once()

    def test_consumption_rolls_back_with_local_transaction(self):
        request = self.approve()
        with self.assertRaises(RuntimeError), connect(self.org) as ledger:
            ApprovalManager(ledger).consume(request, self.target, self.use, local=True)
            raise RuntimeError("commit failed")
        self.assertEqual(self.dispatch(request, Mock(return_value=7)), 7)
