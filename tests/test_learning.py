from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from test_cli import OrganizationCase

from agokit.candidates import SkillManager
from agokit.changes import ChangeManager
from agokit.deployment import Deployment
from agokit.execution import Access, OnHold
from agokit.learning import KnowledgeManager
from agokit.ledger import connect
from agokit.mediation import CommunicationManager, Denied
from agokit.organization import Organization
from agokit.runtime import DeploymentManager
from examples.add_echo import add_echo


def allow(*args):
    return Access.ALLOW


class LearningTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        add_echo(self.root)
        self.org = Organization.load(self.root)
        self.owner = self.org.secretary
        self.t = datetime.now(UTC)
        self.day = timedelta(days=1)
        self.period = (self.t - self.day, self.t + self.day, self.t + 2 * self.day)
        with connect(self.org) as db:
            db.create_project("test")
            db.open_session("test")
            db.create_job("check", 1)
            c = CommunicationManager(db, allow)
            c.send("q", 1, 1, self.owner, "checker", "review", ["A", "B"])

    def test_responsibility(self):
        with connect(self.org) as db:
            m = KnowledgeManager(db, allow)
            args = ("test", "team", ["checker"], "periodic", *self.period)
            with self.assertRaises(ValueError):
                m.schedule(*args)
            db.db.execute("INSERT INTO reporting VALUES (?,?)", ("checker", self.owner))
            key = m.schedule(*args)
            self.assertEqual(m.overdue(self.owner, self.t + 3 * self.day)[0]["id"], key)
            key = m.schedule("test", "personal", [self.owner], "manual", *self.period)
            m.record(key, self.owner, "observation", "fact", "source", refs=["A"])
            with self.assertRaises(OnHold):
                m.record(key, self.owner, "conclusion", "ok", "review")
            m.record(key, "user", "conclusion", "ok", "review")

    def test_missing_evidence_and_withdrawal(self):
        with connect(self.org) as db:
            m = KnowledgeManager(db, allow)
            k = m.schedule("test", "team", ["checker"], "close", *self.period, owner=self.owner)
            obs = m.record(k, self.owner, "observation", "route", "delivery", request="q")
            self.assertTrue(m.evidence(k, self.owner, allow_pending=True)["pending"])
            with self.assertRaises(OnHold):
                m.record_knowledge(obs, self.owner, "knowledge", "condition")
            c = CommunicationManager(db, allow)
            c.receive("q", "checker")
            c.receive("q", "checker", open_refs=True)
            info = m.evidence(k, self.owner)
            self.assertEqual(info["routes"][0]["recipient"], "checker")
            item = m.record_knowledge(obs, self.owner, "knowledge", "condition")
            self.assertEqual(m.share(item, self.owner, "reader", "review")["content"], "knowledge")
            m.check = lambda a, o, s: Access.DENY if a == "reader" and "B" in s else Access.ALLOW
            with self.assertRaises(Denied):
                m.share(item, self.owner, "reader", "review")

    def test_change(self):
        run = self.run_cli("quality", "run", "demo")
        with connect(self.org) as db:
            rule = ["old"]
            m = ChangeManager(db, allow, lambda: rule[0])
            k = m.schedule("test", "team", ["checker"], "periodic", *self.period, owner=self.owner)
            m.record(k, self.owner, "observation", "error", "test", refs=["A"])
            h = m.record(k, self.owner, "hypothesis", "instructions", "test")
            s = SkillManager(db, allow)
            candidate = s.stage("review", {"demo": run["id"]})
            s.review(candidate, self.owner, "passed")
            base = (self.t - self.day, self.t, 12, "d1", "logs")
            args = (
                h,
                candidate,
                "checker",
                self.owner,
                "delay",
                "average",
                base,
                self.t + self.day,
            )
            a, b, c = [m.submit(*args) for _ in range(3)]
            m.decide(a, "user", "approve", "tested")
            m.decide(a, "user", "withdraw", "revoked")
            with self.assertRaises(ValueError):
                m.decide(a, self.owner, "apply", "old")
            m.decide(b, "user", "approve", "ok")
            m.decide(c, "user", "approve", "ok")
            rule[0] = "new"
            with self.assertRaises(OnHold):
                m.decide(b, self.owner, "apply", "changed rules")
            rule[0] = "old"
            path = self.root / "skills/review/SKILL.md"
            saved = path.read_bytes()
            path.write_bytes(saved + b"changed")
            with self.assertRaises(OnHold):
                m.decide(b, self.owner, "apply", "stale")
            path.write_bytes(saved)
            m.decide(b, self.owner, "apply", "approved")
            with self.assertRaises(OnHold):
                m.decide(c, self.owner, "apply", "stale")
            self.assertEqual(m.production("review", "checker")["change"], b)
            start = datetime.now(UTC)
            end = start + timedelta(hours=1)
            m.production("review", "checker")
            with patch("agokit.changes.now", return_value=(start + self.day).isoformat()):
                result = m.evaluate_effect(
                    b, self.owner, (start, end, 9, "d2", "logs"), ["difficulty"]
                )
            self.assertEqual(result["delta"], -3)
            dep = Deployment.load(self.org, "checker-local")
            DeploymentManager(db).current(dep)
            with (self.root / "skills/review/SKILL.md").open("a") as f:
                f.write("tampered")
            with self.assertRaises(OnHold):
                DeploymentManager(db).current(dep)
