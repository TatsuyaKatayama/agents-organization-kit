from test_cli import OrganizationCase

from agokit.artifacts import ArtifactManager, WorkspaceManager
from agokit.execution import Access, OnHold
from agokit.ledger import connect
from agokit.organization import Organization
from agokit.resources import ResourceManager


class ResourceTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        self.org = Organization.load(self.root)
        self.run_cli("project", "create", "test")

    def test_atomic_queue_and_recovery(self):
        with connect(self.org) as db:
            sid = db.open_session("test")["id"]
            for i in range(5):
                db.create_job(str(i), sid)
            rm = ResourceManager(db)
            for key in "abc":
                rm.set_resource_policy(key, 1)
            for i, (need, expected) in enumerate(
                [("a", "held"), ("ab", "waiting"), ("b", "waiting"), ("c", "held")], 1
            ):
                self.assertEqual(
                    rm.reserve_resources(i, 1, "token", dict.fromkeys(need, 1))["state"], expected
                )
            self.assertEqual(rm.reserve_resources(5, 1, "large", {"a": 2})["state"], "impossible")
            self.assertEqual(db._job(5)["state"], "failed")
        with connect(self.org) as db:
            rm = ResourceManager(db)
            with self.assertRaises(ValueError):
                rm.release_resources(1, job=1, attempt=1, stopped=False, evidence="disconnect")
            self.assertEqual(rm.get_resources()["held"], {"a": 1, "c": 1})
            for _ in range(2):
                rm.release_resources(1, job=1, attempt=1, stopped=True, evidence="stopped")
            self.assertEqual(db._job(2)["state"], "pending")
            self.assertEqual(db._job(3)["state"], "waiting")
            self.assertEqual(rm.get_resources()["held"], dict.fromkeys("abc", 1))

    def test_parent_lock_and_alternative_capacity(self):
        with connect(self.org) as db:
            sid = db.open_session("test")["id"]
            db.create_job("parent", sid)
            db.create_job("child", sid, 1)
            db.create_job("other", sid)
            rm = ResourceManager(db)
            rm.set_resource_policy("lock", 1)
            rm.reserve_resources(1, 1, "parent", {"lock": 1})
            with self.assertRaisesRegex(OnHold, "循環"):
                rm.reserve_resources(2, 1, "child", {"lock": 1})
            rm.set_resource_policy("lock", 2)
            rm.reserve_resources(3, 1, "other", {"lock": 1})
            self.assertEqual(rm.reserve_resources(2, 1, "child", {"lock": 1})["state"], "waiting")
            with self.assertRaisesRegex(OnHold, "循環"):
                rm.jobs.transition(
                    3,
                    attempt=1,
                    revision=db._job(3)["revision"],
                    command_id="dependency",
                    action="wait",
                    actor="secretary",
                    reason="approval",
                    target="job:2",
                )
            rm.release_resources(2, job=3, attempt=1, stopped=True, evidence="done")
            self.assertEqual(db._job(2)["state"], "pending")

    def test_acceptance(self):
        with connect(self.org) as db:
            sid = db.open_session("test")["id"]
            db.create_job("a", sid)
            db.update_job(1, sid, "running")
            path = WorkspaceManager(db).resolve_workspace(1, 1, create=True) / "out"
            path.write_text("ok")
            am = ArtifactManager(db, lambda actor, op, scope: Access.ALLOW)
            with self.assertRaises(ValueError):
                am.register_artifact(1, 1, "secretary", "case", "v2", ["../out"])
            am.register_artifact(1, 1, "secretary", "case", "v2", ["out"])
            db.update_job(1, sid, "completed")
            scope = ("test", "reproduction", "r1")
            with self.assertRaises(ValueError):
                am.record_evaluation(1, "secretary", *scope, "pass", "report")
            am.record_evaluation(1, "checker", *scope, "pass", "report")
            with self.assertRaises(OnHold):
                am.get_artifact(1, "reader", "other", "wall", "r1")
            am.accept(1, "director", *scope, expected=None)
            with self.assertRaises(ValueError):
                am.accept(1, "director", *scope, expected=None)
            path.write_text("bad")
            with self.assertRaises(ValueError):
                am.get_artifact(1, "director", *scope)
