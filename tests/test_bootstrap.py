from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from test_cli import OrganizationCase

from agokit.bootstrap import Bootstrap, Requirement, ScriptDriver, diagnose
from agokit.execution import OnHold
from agokit.ledger import read_only
from agokit.organization import Organization
from agokit.setup import SetupService
from examples.add_echo import add_echo


class BootstrapTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        p = Path("deployments/checker-local.yaml")
        p.write_text(p.read_text() + "delivery: true\n")
        self.name = "checker-local"
        self.org = Organization.load(self.root)
        self.key = SetupService(self.org).plan()["candidate"]
        self.driver = Mock()
        self.driver.checkpoint.return_value = True
        self.driver.rollback.return_value = True
        self.driver.isolated.return_value = True
        self.driver.sharing.return_value = True
        self.ready = set()
        self.driver.inspect.side_effect = lambda t, r: "ok" if r.name in self.ready else "missing"
        self.driver.install.return_value = "recoverable"
        self.parent = Bootstrap(
            self.org,
            self.key,
            "test",
            "install",
            {self.name: "C"},
            [
                Requirement(k, self.name, k, "1", "check", "1", "pin")
                for k in ("common", "individual")
            ],
            self.driver,
            datetime.now(UTC) + timedelta(minutes=5),
            policy_id="test",
            recovery_policy=lambda t, r: {
                "deployment": t.name,
                "expires": self.parent.expires.isoformat(),
                "revoked": False,
                "procedure": r.procedure,
                "operation": "install",
                "version": r.version,
                "evidence": "test",
            },
        )

    def test_workspace_prevents_apply_until_passed(self):
        self.ready.update(["common", "individual"])
        self.parent.workspace_roles = {self.name: "submit"}
        self.parent.digest = self.parent._digest()

        async def challenge(org, target, project, trial, **kw):
            return {"decision": "pass", "actor": target.name, "trial": trial}

        with patch("agokit.probes.probe_workspace", return_value={"decision": "hold"}) as probe:
            with self.assertRaises(OnHold):
                self.parent.run(self.parent.digest)
            self.assertEqual(probe.call_count, 1)
        with patch("agokit.probes.probe_workspace", side_effect=challenge):
            result = self.parent.stage(self.parent.digest, "common", finish=True)
            self.assertTrue(result["finished"])
            self.assertFalse(result["applied"])
            with read_only(self.org) as db:
                self.assertFalse(db.db.execute("select 1 from construction").fetchone())

    def test_recovery_policy_checked_before_dispatch(self):
        for granted, online in ((False, True), (True, False)):
            self.parent.recovery_policy = lambda *args, granted=granted: granted
            with (
                patch("agokit.probes.probe", return_value=online),
                patch.object(self.parent, "change") as change,
            ):
                with self.assertRaises(OnHold):
                    target = Mock()
                    target.name = self.name
                    self.parent.delegate_recovery(target, self.parent.items[0])
                change.assert_not_called()

    def test_missing_policy_and_offline(self):
        target = Mock()
        target.name = self.name
        self.parent.owner = "test"
        item = self.parent.items[0]
        for policy, online in (
            (None, True),
            (self.parent.recovery_policy, False),
            (self.parent.recovery_policy, OSError()),
        ):
            self.parent._recoverable.add(item)
            with (
                patch.object(self.parent, "recovery_policy", policy),
                patch("agokit.probes.probe", side_effect=[online]),
                patch.object(self.parent, "change") as change,
                self.assertRaises(OnHold),
            ):
                self.parent.delegate_recovery(target, item)
            change.assert_not_called()

    def test_common_approval_and_revocation(self):
        from dataclasses import replace

        from agokit.connections import ConnectionRegistry, configuration_lock
        from agokit.intake import claim_file
        from agokit.ledger import connect

        item = replace(self.parent.items[0], procedure="a" * 64)
        self.parent.items = [item, self.parent.items[1]]
        self.parent.digest = self.parent._digest()
        self.parent.connections = ConnectionRegistry(self.org, Mock())
        self.ready.add("common")

        def reconnect():
            return self.parent.reconnect("C", item, "session")

        with claim_file(self.org, "setup-application"), self.assertRaises(OnHold):
            SetupService(self.org).apply(self.key)
        self.parent.stage(self.parent.digest, "common")
        with configuration_lock(self.org, "C", "common"):
            self.assertEqual(reconnect()["reason"], "conflict")
        self.assertEqual(reconnect()["decision"], "pass")
        self.assertEqual(
            self.parent.reconnect("C", self.parent.items[1], "session")["reason"], "denied"
        )
        with connect(self.org) as db:
            db.db.execute(
                "INSERT INTO construction_events SELECT 'revoked',owner,deployment,item,actor,'revoked',at FROM construction_events WHERE actor LIKE 'common:%' LIMIT 1"
            )
        self.assertEqual(reconnect()["reason"], "missing")

    def test_denied_recovery(self):
        for change in (
            {"revoked": True},
            {"deployment": "other"},
            {"evidence": ""},
            {"operation": "write"},
            {"expires": "2001-01-01T00:00:00+00:00"},
            {"expires": "bad"},
        ):
            item = self.parent.items[0]
            target = Mock()
            target.name = self.name
            self.parent.owner = "test"
            self.parent._recoverable.add(item)
            with (
                patch.object(
                    self.parent,
                    "recovery_policy",
                    return_value={**self.parent.recovery_policy(target, item), **change},
                ),
                patch.object(self.parent, "change") as install,
                self.assertRaises(OnHold),
            ):
                self.parent.delegate_recovery(target, item)
            install.assert_not_called()

    def test_trial_exception_can_retry(self):
        self.ready.add("common")
        self.parent.workspace_roles = {self.name: "read"}
        self.parent.digest = self.parent._digest()

        async def ok(org, target, project, trial, **kw):
            return {"decision": "pass", "trial": trial, "actor": target.name}

        with (
            patch("agokit.probes.probe_workspace", side_effect=OSError()),
            self.assertRaises(OnHold),
        ):
            self.parent.stage(self.parent.digest, "common", finish=True)
        with patch("agokit.probes.probe_workspace", side_effect=ok):
            self.assertTrue(
                self.parent.stage(self.parent.digest, "common", finish=True)["finished"]
            )

    def test_stage(self):
        def agent(t, r, token):
            self.ready.add(r.name)
            return True

        with patch.object(self.parent, "agent", side_effect=agent) as run:
            for phase, count in (("definitions", 0), ("common", 1), ("individual", 2), ("test", 2)):
                result = self.parent.stage(self.parent.digest, phase)
                self.assertFalse(result["applied"])
                self.assertEqual(run.call_count, count)
            self.parent.run(self.parent.digest)
            self.assertEqual(run.call_count, 2)

    def test_install(self):
        def agent(t, r, token):
            self.ready.add(r.name)
            return True

        with patch.object(self.parent, "agent", side_effect=agent) as run:
            self.parent.run(self.parent.digest)
        self.assertEqual(run.call_count, 2)
        import json

        rows = [
            json.loads(p.read_text(encoding="utf8"))
            for p in (self.root / ".agokit/setup-audit").glob("*.json")
        ]
        (row,) = [r for r in rows if r["operation"] == "recovery"]
        self.assertEqual(row["session"], run.call_args_list[0].args[2])
        self.assertEqual(row["reservation"] + "-acp", row["session"])
        self.assertEqual(row["resources"], {"operations": 1})
        self.assertEqual(row["lock"], "acquired")
        self.assertEqual(row["machine"], "C")
        self.assertEqual(row["reason"], "ok")
        self.assertEqual(row["sha256"], self.parent.items[0].sha256)
        self.assertEqual(row["procedure"], self.parent.items[0].procedure)
        self.assertTrue(row["online"] and row["started"] and row["ended"] and row["checked"])
        self.assertEqual(row["grant"]["deployment"], self.name)
        self.driver.install.assert_called_once()
        self.assertEqual(self.run_cli("status")["machines"][self.name]["state"], "ready")
        with read_only(self.org) as db:
            self.assertEqual(
                db.db.execute(
                    "SELECT count(*) FROM construction_events WHERE actor IN ('agent','standard')"
                ).fetchone()[0],
                3,
            )

    def test_hold_and_resume(self):
        self.driver.install.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.parent.run(self.parent.digest)
        self.assertTrue((self.root / ".agokit-staging").is_dir())
        self.assertFalse((self.root / ".agokit-assets").exists())
        with self.assertRaises(OnHold):
            self.parent.run(self.parent.digest)
        self.parent.recover(self.parent.digest, "inspected")
        self.ready.update(["common", "individual"])
        self.parent.run(self.parent.digest)
        self.driver.install.assert_called_once()

    def test_reject(self):
        with self.assertRaises(OnHold):
            self.parent.run("wrong")
        self.driver.install.return_value = "hold"
        with patch.object(self.parent, "agent") as run, self.assertRaises(OnHold):
            self.parent.run(self.parent.digest)
        run.assert_not_called()
        self.driver.restored.return_value = True
        self.parent.recover(self.parent.digest, "old verified", abort=True)

    def test_no_project_and_no_python(self):
        with (
            patch("agokit.hosts.launch", return_value=(["ssh", "host", "cd project"], "cwd")),
            patch("subprocess.run", return_value=Mock(stdout=b"Linux")) as call,
        ):
            self.assertEqual(diagnose({}), "Linux")
            self.assertEqual(call.call_args.args[0][-1], "exec /bin/sh -eu -s")
        script = b'print("ok")'
        key = ScriptDriver.pin(script)
        driver = ScriptDriver(
            {key: (script, b"")},
            isolated=None,
            sharing=None,
            restored=None,
            environment=None,
            checkpoint=None,
            rollback=None,
        )
        self.assertEqual(
            driver.inspect(Mock(remote=None, command=["python"]), Mock(procedure=key)), "ok"
        )

    def test_receipts(self):
        import hashlib

        from agokit.exchange import Exchange
        from agokit.execution import Access

        self.run_cli("project", "create", "test")
        root = self.root / "shares"
        p = root / "incoming" / "test" / "author" / "report" / "v1"
        p.parent.mkdir(parents=True)
        p.write_bytes(b"report")
        exchange = Exchange(
            self.org,
            root,
            lambda who, op, key: (
                Access.ALLOW
                if (who, op) in {("author", "submit"), ("review", "read")}
                else Access.DENY
            ),
        )
        key = ("test", "author", "report", "v1")
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        with self.assertRaises(ValueError):
            exchange.receive(*key, "bad", 6)
        rid = exchange.receive(*key, digest, 6)
        self.assertEqual(exchange.receive(*key, digest, 6), rid)
        with self.assertRaises(ValueError):
            exchange.receive(*key, "changed", 6)
        with self.assertRaises(PermissionError):
            exchange.deliver("other", rid)
        self.assertEqual(exchange.deliver("review", rid), digest)
        with (
            patch.object(Path, "unlink", side_effect=PermissionError),
            self.assertRaises(PermissionError),
        ):
            exchange.revoke("review", rid)
        with self.assertRaises(PermissionError):
            exchange.deliver("review", rid)
        exchange.revoke("review", rid)
        with self.assertRaises(PermissionError):
            exchange.deliver("review", rid)
        self.assertFalse((root / "outgoing" / "test" / "review" / rid).exists())

    def test_agent_prompt(self):
        import yaml

        from examples import add_echo as demo

        source = Path(demo.__file__).with_name("echo_acp.py")
        proc = self.root / "answer.py"
        proc.write_text(
            source.read_text(encoding="utf8")
            .replace('update(f"workspace={Path.cwd().name}\\n")', "pass")
            .replace('update(params["prompt"][0]["text"])', 'update("AGOKIT_OK")'),
            encoding="utf8",
        )
        p = self.root / "runtimes" / "echo.yaml"
        data = yaml.safe_load(p.read_text())
        data["command"][-1] = str(proc)
        p.write_text(yaml.safe_dump(data))
        key = SetupService(self.org).plan()["candidate"]
        self.ready.add("common")
        checks = iter(["missing", "ok", "ok"])
        self.driver.inspect.side_effect = lambda t, r: "ok" if r.phase == "common" else next(checks)
        parent = Bootstrap(
            self.org,
            key,
            "test",
            "install",
            self.parent.machines,
            self.parent.items,
            self.driver,
            self.parent.expires,
        )
        parent.run(parent.digest)
        self.driver.install.assert_not_called()

    def test_sftp_paths(self):
        from agokit.exchange import SftpClient

        client = SftpClient("192.168.1.1", "alpha", 2022)
        path = self.root / "local file"
        path.write_bytes(b"data")

        def transfer(folder, line):
            if line.startswith("put"):
                self.assertEqual(line, "put upload /submit/tool/v1")
                self.assertEqual((Path(folder) / "upload").read_bytes(), b"data")
            else:
                self.assertEqual(line, "get /read/receipt download")
                (Path(folder) / "download").write_bytes(b"data")

        with patch.object(client, "_batch", side_effect=transfer):
            digest, size = client.submit(path, "tool", "v1")
            client.fetch("receipt", digest, size, self.root / "copy")
            with self.assertRaises(ValueError):
                client.fetch("receipt", "bad", size, self.root / "wrong")
            with self.assertRaises(ValueError):
                client.fetch("../receipt", digest, size, self.root / "wrong")
        self.assertFalse((self.root / "wrong").exists())

    def test_guard(self):
        from agokit.ledger import connect
        from agokit.operations import OperationService

        self.driver.install.return_value = "hold"
        with self.assertRaises(OnHold):
            self.parent.run(self.parent.digest)
        with connect(self.org) as db, self.assertRaisesRegex(OnHold, "構築中"):
            OperationService(db).start()
        with self.assertRaisesRegex(OnHold, "構築中"):
            SetupService(self.org).apply(self.key)

    def test_active_version_survives_failure(self):
        from agokit.delivery import distribute

        svc = SetupService(self.org)
        original = Path(distribute(self.org, self.name, self.key, True)["path"])
        svc.test(self.key, self.name, "connect", None)
        svc.apply(self.key)
        old = Organization.load(self.root)
        with (self.root / "agents/checker.md").open("a", encoding="utf8") as f:
            f.write("new instructions")
        candidate = SetupService(old).plan()["candidate"]
        parent = Bootstrap(
            old,
            candidate,
            "test",
            "install",
            self.parent.machines,
            self.parent.items,
            self.driver,
            self.parent.expires,
        )
        self.driver.install.return_value = "hold"
        with self.assertRaises(OnHold):
            parent.run(parent.digest)
        self.assertEqual(Organization.load(self.root).root, old.root)
        self.assertTrue(original.exists())
        self.assertEqual(len(list(original.parent.iterdir())), 1)
        self.driver.rollback.return_value = False
        with self.assertRaises(OnHold):
            parent.recover(parent.digest, "partial", abort=True)
        self.driver.rollback.return_value = True
        self.driver.restored.return_value = True
        parent.recover(parent.digest, "ok", abort=True)
        self.driver.checkpoint.assert_called_once()
        self.driver.restored.assert_called_once()
        self.assertEqual(Organization.load(self.root).root, old.root)

    def test_budget_denial_prevents_install(self):
        from agokit.budgets import BudgetManager
        from agokit.execution import Access
        from agokit.ledger import connect
        from agokit.mediation import Denied

        at = datetime.now(UTC)
        with connect(self.org) as db:
            BudgetManager(db, lambda *args: Access.ALLOW).define(
                "install",
                "operations",
                at - timedelta(minutes=1),
                at + timedelta(minutes=10),
                "owner",
                "limit",
                hard=0,
                normal=0,
            )
        with self.assertRaises(Denied):
            self.parent.run(self.parent.digest)
        self.driver.install.assert_not_called()
