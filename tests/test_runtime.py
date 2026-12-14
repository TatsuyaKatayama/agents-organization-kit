from unittest.mock import patch

from test_cli import OrganizationCase

from agokit import hosts, usage
from agokit.deployment import Deployment
from agokit.execution import Access, OnHold
from agokit.ledger import connect
from agokit.organization import Organization
from agokit.resources import ResourceManager
from agokit.runtime import RuntimeManager
from examples.add_echo import add_echo


def allow(*args):
    return Access.ALLOW


class RuntimeTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.org = Organization.load(self.root)
        self.name = "checker-local"
        self.target = Deployment.load(self.org, self.name)
        self.rev = self.target.summary()["revision"]
        with connect(self.org) as db:
            db.create_project("test")
            db.open_session("test", "checker")
            db.create_job("work", 1)
            RuntimeManager(db, allow).activate(self.name, self.rev, 0, "admin", "qa")

    def test_ssh(self):
        (self.root / "hosts").mkdir(exist_ok=True)
        (self.root / "hosts/lan.yaml").write_text(
            "alias: compute\naddress: 192.168.0.6\nnetwork: 192.168.0.0/24\nuser: worker\nport: 22\nroot: /work\n"
        )
        (self.root / "deployments/remote.yaml").write_text(
            "agent: checker\nhost: lan\nruntime: remote\n"
        )
        (self.root / "runtimes/remote.yaml").write_text(
            "protocol: acp\ntransport: stdio\ncommand: [/bin/agent, acp]\n"
        )
        target = Deployment.load(self.org, "remote")
        config = "hostname 192.168.0.6\nuser worker\nport 22\nforwardagent no\n"
        with connect(self.org) as db, patch("agokit.hosts.subprocess.run") as ssh:
            m = RuntimeManager(db, allow)
            with self.assertRaises(OnHold):
                m.current(target)
            ssh.return_value.stdout = config
            m.activate("remote", target.summary()["revision"], 0, "admin", "ok")
            args, path = hosts.launch(target.remote, target.command, "test")
            self.assertEqual(path, "/work/test")
            self.assertIn("StrictHostKeyChecking=yes", args)
            self.assertNotIn("compute", args)
            self.assertIn("192.168.0.6", args)
            for altered in (config.replace("0.6", "0.7"), config + "proxyjump other\n", ""):
                ssh.return_value.stdout = altered
                with self.assertRaises(ValueError):
                    hosts.launch(target.remote, target.command, "test")

    def test_generation_and_scope(self):
        with connect(self.org) as db:
            m = RuntimeManager(db, allow)
            m.attest(self.name, 1, "review", None, "series", True, "test")
            m.select("checker", self.name, ["review"], series="series")
            with self.assertRaises(OnHold):
                m.select("checker", self.name, ["review"], series="other")
            with self.assertRaises(OnHold):
                m.select(self.org.secretary, self.name, [])
            sid, j, *_ = usage.begin(db, self.target, "test", "task", None, None, None)
            db.bind_acp(sid, "id")
            db.end_acp(j, sid, "end_turn", "completed")
            m.activate(self.name, self.rev, 1, "admin", "restore", restore=1)
            with self.assertRaises(OnHold):
                m.activate(self.name, self.rev, 1, "admin", "stale")
            with self.assertRaises(ValueError):
                usage.begin(db, self.target, "test", "task", None, sid, None)
            with self.assertRaises(OnHold):
                m.select("checker", self.name, ["review"], series="series")

    def test_disconnect(self):
        args = ("request", 1, 1, self.name, 1, 1, ["observe"], "manual check")
        with connect(self.org) as db:
            r = ResourceManager(db)
            r.set_resource_policy("core", 1)
            r.reserve_resources(1, 1, "task", {"core": 1})
            m = RuntimeManager(db, allow)
            m.reserve(*args)
        with connect(self.org) as db:
            m = RuntimeManager(db, allow)
            r = ResourceManager(db)
            m.observe("request", "checker", "running", "sent")
            m.observe("request", "checker", "unknown", "disconnect")
            with self.assertRaises(OnHold):
                m.reserve(*args)
            with self.assertRaises(ValueError):
                r.release_resources(1, job=1, attempt=1, stopped=True, evidence="disconnect")
            with self.assertRaises(OnHold):
                m.observe("request", "checker", "finished", "obs", manifest="v1")
            self.assertEqual(r.get_resources()["held"]["core"], 1)
            m.observe("request", "admin", "finished", "verified", manual=True, manifest="v1")
            self.assertFalse(r.get_resources()["held"])
            self.assertEqual(db.reasons(1, 1), ["dependency"])
            with self.assertRaises(ValueError):
                m.transfer("request", "checker", "old", "old")
            self.assertFalse(m.transfer("request", "checker", "v1", "old"))
            self.assertTrue(m.transfer("request", "checker", "v1", "v1"))
            self.assertEqual(db._job(1)["state"], "pending")
            with self.assertRaises(OnHold):
                m.reserve(*args)
