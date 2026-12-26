import hashlib
import tempfile
import unittest
from pathlib import Path

from agokit.execution import OnHold
from agokit.routing import RouteEngine

SOURCE = (Path(__file__).parents[1] / "docs/examples/workflow-example.yaml").read_text(
    encoding="utf8"
)
ROLES = {"developer", "architect", "lead", "owner"}


class RoutingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "routes.db"
        self.reopen()
        self.publish(SOURCE)
        self.engine.start("development", "job", "lead")

    def check(self, actor, op, *args):
        if op == "publish":
            return actor == "owner" and args[-1] == "signed"
        if op == "resolve":
            return (
                actor == {"team": "lead", "shared": "secretary", "owner": "owner"}[args[0]["scope"]]
            )
        if op == "due":
            return args[-1] == "today"
        if op == "approval":
            return args[-2] == "signed"
        return actor in ROLES

    def reopen(self):
        self.engine = RouteEngine(self.path, ROLES, self.check)
        self.addCleanup(self.engine.close)

    def publish(self, source, key=None):
        self.engine.publish(
            source, "owner", hashlib.sha256(source.encode()).hexdigest(), "signed", key
        )

    def send(self, actor, choice):
        return self.engine.dispatch(
            "job", actor, lambda view: {"choice": choice, "reason": "checked", "evidence": "signed"}
        )

    def test_paths(self):
        for actor, choice in [
            ("developer", "question"),
            ("architect", "discuss"),
            ("lead", "proposal"),
        ]:
            self.send(actor, choice)
        request = self.engine.actions("job", "owner")["request"]
        with self.assertRaises(PermissionError):
            self.engine.decide("owner", request, "approved", "vote", "minutes")
        self.send("owner", "approved")
        self.send("lead", "applied")
        self.send("developer", "done")
        self.assertEqual(
            [e["target"] for e in self.engine.history("job", "owner")],
            ["consult", "meeting", "decide", "apply", "implement", "$end"],
        )

    def test_uncertain_delivery(self):
        calls = []

        def send(view):
            calls.append(view["request"])
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.engine.dispatch("job", "developer", send)
        self.engine.close()
        self.reopen()
        with self.assertRaises(OnHold):
            self.engine.dispatch("job", "developer", send)
        self.assertEqual(len(calls), 1)
        self.engine.decide("developer", calls[0], "done", "reconciled")
        with self.assertRaises(OnHold):
            self.engine.decide("developer", calls[0], "done", "duplicate")

    def test_revision(self):
        e = self.engine

        def review(day):
            return e.open_review("lead", "development", "1", "routing", "shared", due=day)

        with self.assertRaises(PermissionError):
            review("tomorrow")
        key = review("today")
        self.assertEqual(key, review("today"))
        source = SOURCE.replace('"1"', '"2"')
        e.propose(key, "developer", source, "feedback")
        with self.assertRaises(PermissionError):
            e.resolve(key, "lead", "approved", "ok")
        e.resolve(key, "secretary", "approved", "ok")
        with self.assertRaises(OnHold):
            self.publish(source + "\n", key)
        self.publish(source, key)
        e.start("development", "new", "lead")
        for job, version in [("job", "1"), ("new", "2")]:
            self.assertEqual(e.actions(job, "developer")["request"][1], version)
        e.suspend("development", "1", "owner")
        with self.assertRaises(OnHold):
            self.send("developer", "done")

    def test_short_path(self):
        e = self.engine

        def review():
            return e.open_review("lead", "development", "1", "routing", "team", completed="job")

        with self.assertRaises(OnHold):
            review()
        with self.assertRaises(PermissionError):
            self.send("lead", "done")
        self.send("developer", "done")
        self.assertEqual(len(e.history("job", "owner")), 1)
        e.resolve(review(), "lead", "empty", "deadline")

    def test_verified_unsent(self):
        e = self.engine
        request = e.actions("job", "developer")["request"]
        with self.assertRaises(TimeoutError):
            e.dispatch("job", "developer", lambda view: self.fail_send())
        e.confirm_unsent("developer", request, "verified")
        with self.assertRaises(OnHold):
            e.decide("developer", request, "done", "late")
        self.send("developer", "done")

    def fail_send(self):
        raise TimeoutError

    def test_empty_evidence(self):
        self.send("developer", "question")
        request = self.engine.actions("job", "architect")["request"]
        with self.assertRaises(OnHold):
            self.engine.decide("architect", request, "resolved", "answer", "   ")

    def test_start_guard(self):
        with self.assertRaises(PermissionError):
            self.engine.start("development", "other", "visitor")
        with self.assertRaises(OnHold):
            self.engine.start("development", "job", "lead")

    def test_unsent_does_not_exhaust_limit(self):
        for _ in range(3):
            request = self.engine.actions("job", "developer")["request"]
            with self.assertRaises(TimeoutError):
                self.engine.dispatch("job", "developer", lambda view: self.fail_send())
            self.engine.confirm_unsent("developer", request, "receipt")
        self.send("developer", "done")
