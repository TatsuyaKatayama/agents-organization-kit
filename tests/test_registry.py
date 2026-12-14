import asyncio
from dataclasses import replace
from datetime import timedelta

from test_cli import OrganizationCase

from agokit.execution import Access, ExecutionContext, ToolExecutor
from agokit.ledger import connect
from agokit.organization import Organization
from agokit.registry import Binding, ToolRegistry, reconcile_call


class RegistryTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        self.start()
        self.org = Organization.load(self.root)
        with connect(self.org) as db:
            db.update_job(1, 1, "running")
        self.executor = ToolExecutor(lambda ctx, op: Access.ALLOW)
        self.ctx = self.executor.start(
            "measure",
            organization_id=self.org.name,
            config_version="v1",
            executor_id="secretary",
            requester_id="user",
            timeout=timedelta(seconds=30),
            project_id="test",
            job_id=1,
            attempt_id=1,
            request_id="job-1-1",
        )
        self.calls = []

        async def measure(ctx: ExecutionContext, n: int) -> int:
            self.calls.append(n)
            return "invalid" if n == 0 else n

        self.impl = {"trusted": Binding(measure, ("read",), readonly=True)}
        self.spec = "name: measure\ntype: basic\nhandler: trusted\npermissions: [read]\n"

    def test_typed_public_boundary(self):
        reg = ToolRegistry.build("v1", self.spec, self.impl)
        self.assertNotIn(
            "ctx", reg.list_available(self.ctx, lambda c, p: Access.ALLOW)[0]["input"]["properties"]
        )
        for args in [{"n": "1"}, {"n": True}, {"n": 1, "ctx": {}}, {}]:
            self.assertEqual(asyncio.run(self.executor.invoke(reg, self.ctx, args)).error, "input")
        self.assertEqual(self.calls, [])
        self.assertEqual(asyncio.run(self.executor.invoke(reg, self.ctx, {"n": 0})).error, "output")
        self.assertEqual(asyncio.run(self.executor.invoke(reg, self.ctx, {"n": 1})).value, 1)
        denied = ToolExecutor(lambda c, p: Access.DENY if p == "read" else Access.ALLOW)
        self.assertEqual(asyncio.run(denied.invoke(reg, self.ctx, {"n": 1})).status, "denied")
        with self.assertRaises(ValueError):
            ToolRegistry.build("v2", self.spec.replace("trusted", "missing"), self.impl)
        with self.assertRaises(ValueError):
            ToolRegistry.build("v2", self.spec + "timeout: 200", self.impl, previous=reg)
        with self.assertRaises(ValueError):
            ToolRegistry.build("v2", self.spec.replace("measure", "release_resources"), self.impl)

    def test_internal_control_works_when_full(self):
        internal = replace(self.impl["trusted"], internal=True)
        spec = self.spec.replace("measure", "release_resources") + "visibility: internal"
        reg = ToolRegistry.build("v1", spec, {"trusted": internal})
        ctx = replace(self.ctx, call_path=("release_resources",))
        self.assertEqual(reg.list_available(ctx, lambda c, p: Access.ALLOW), [])
        self.assertEqual(asyncio.run(self.executor.invoke(reg, ctx, {"n": 1})).status, "denied")
        result = asyncio.run(
            self.executor.invoke_internal(reg, ctx, {"n": 1}, available=lambda: False)
        )
        self.assertEqual(result.value, 1)

    def test_unknown_and_duplicate(self):
        reg = ToolRegistry.build(
            "v1", self.spec, {"trusted": replace(self.impl["trusted"], readonly=False)}
        )

        def run(token, n):
            return asyncio.run(
                self.executor.invoke(reg, self.ctx, {"n": n}, org=self.org, token=token)
            ).status

        self.assertEqual(run("a", 0), "unknown")
        self.assertEqual(run("a", 0), "unknown")
        self.assertEqual(run("b", 1), "hold")
        with connect(self.org) as ledger:
            reconcile_call(ledger, "a", "secretary", "log", completed=False)
        self.assertEqual(run("b", 1), "success")
        self.assertEqual(run("b", 1), "duplicate")
        self.assertEqual(self.calls, [0, 1])
