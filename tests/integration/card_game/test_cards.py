"""Integration tests. Only the reasoning of ACP peers is simulated."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from agokit.coordination import delegate, vote
from agokit.deployment import Deployment
from agokit.dispatch import ask, resume_session
from agokit.environments import run_tool
from agokit.ledger import connect
from agokit.organization import Organization, initialize
from agokit.packages import build, install, restore
from agokit.quality import impact
from agokit.usage import report
from agokit.workflows import run_workflow

from .cards import audit, confirm_children, execute, trace
from .organization import PLAYERS, POLICIES, deal, setup

CARDS = (4, 9, 2, 7)
TASK = json.dumps({"players": PLAYERS})
READ = json.dumps({"op": "read"})


class CardTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.org = setup(self.base / "source")

    def play(self, mode, cards=CARDS, project=None, org=None):
        org = org or self.org
        project = project or mode
        deal(org, project, cards)
        job, selected = asyncio.run(execute(org, project, mode))
        return audit(org, project, mode, job, selected, cards)

    def pending(self, mode):
        deal(self.org, mode, CARDS)
        job = asyncio.run(run_workflow(self.org, "select", mode, mode, TASK))["job"]
        confirm_children(self.org, job)
        return job

    def test_all_teams(self):
        self.assertEqual(len(POLICIES), 9)
        for mode in POLICIES:
            with self.subTest(team=mode):
                result = self.play(mode)
                self.assertEqual(result["selected"], ["B", "D"])
                usage = report(self.org, project=mode)
                self.assertEqual(usage["turn_count"], result["acp"])
                self.assertIsNone(usage["tokens"])

    def test_same_group_keeps_both_winners(self):
        result = self.play("hierarchy", [8, 9, 2, 1])
        self.assertEqual(result["selected"], ["B", "A"])

    def test_ties_in_ring(self):
        self.assertEqual(self.play("peer", [6] * 4)["selected"], ["A", "B"])

    def test_all_teams_handle_a_different_deal_and_tie_at_cutoff(self):
        for mode in POLICIES:
            with self.subTest(team=mode):
                result = self.play(mode, [5, 5, 8, 1])
                self.assertEqual(result["selected"], ["C", "A"])

    def test_concurrent_projects_keep_hands_and_session_histories_separate(self):
        deal(self.org, "first", CARDS)
        deal(self.org, "second", [17, 1, 2, 3])

        async def read_both():
            return await asyncio.gather(
                *(ask(self.org, "A", project, READ, timeout=10) for project in ("first", "second"))
            )

        first, second = asyncio.run(read_both())
        self.assertNotEqual(first["external_id"], second["external_id"])
        for project, reply, number in [("first", first, 4), ("second", second, 17)]:
            self.assertEqual(
                json.loads(reply["response"])["report"], {"player": "A", "value": number}
            )
            rows, sessions = trace(self.org, project)
            self.assertEqual([r["id"] for r in rows], [reply["job"]])
            self.assertEqual([s["id"] for s in sessions], [reply["session"]])
            self.assertTrue(sessions[0]["closed_at"])

    def test_wrong_member_cannot_take_a_second_seat_on_council(self):
        path = self.org.root / "teams/council.yaml"
        team = yaml.safe_load(path.read_text(encoding="utf-8"))
        team["members"]["B"] = "A"
        path.write_text(yaml.safe_dump(team), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "複数の決裁枠"):
            self.play("council")
        self.assertEqual(trace(self.org, "council"), ([], []))

    def test_no_secretary_proposal_in_bottomup(self):
        deal(self.org, "case", CARDS)
        with self.assertRaisesRegex(ValueError, "起案権"):
            asyncio.run(run_workflow(self.org, "select", "case", "bottomup", TASK))
        self.assertEqual(trace(self.org, "case")[0], [])

    def test_denied_contact_stops_before_acp(self):
        path = self.org.root / "teams/peer.yaml"
        team = yaml.safe_load(path.read_text(encoding="utf-8"))
        team["coordination"]["consult"]["A"] = []
        path.write_text(yaml.safe_dump(team), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "consult"):
            self.play("peer")
        rows, sessions = trace(self.org, "peer")
        self.assertEqual([r["state"] for r in rows], ["failed", "failed"])
        self.assertTrue(all(s["closed_at"] for s in sessions))
        self.assertEqual(report(self.org)["turn_count"], 0)
        from agokit.conversation import history

        events = history(self.org, "peer", body=True)
        self.assertFalse(any(e["kind"] == "request" for e in events))
        denial = next(e for e in events if e.get("state") == "denied")
        self.assertFalse(denial["sent"])
        self.assertIn("consult", denial["reason"])
        self.assertNotIn("body", denial)

    def test_procedure_and_tool_restrictions(self):
        deal(self.org, "case", CARDS)
        with self.assertRaisesRegex(ValueError, "procedures"):
            asyncio.run(run_workflow(self.org, "unit", "case", "procedure", '{"step":"sort"}'))
        with self.assertRaisesRegex(ValueError, "割り当てられていない"):
            run_tool(self.org, "A", "sort-two", "case")
        self.assertEqual(trace(self.org, "case")[0], [])

    def test_majority_uses_rule_at_job_creation(self):
        path = self.org.root / "teams/council.yaml"
        original = path.read_text(encoding="utf-8")
        path.write_text(original.replace("unanimous", "majority"), encoding="utf-8")
        job = self.pending("council")
        path.write_text(original, encoding="utf-8")
        states = [vote(self.org, job, p, p != "B", "採決")["state"] for p in PLAYERS]
        self.assertEqual(states, ["approval", "approval", "approval", "completed"])

    def test_late_disconnect_blocks_approval(self):
        deal(self.org, "case", CARDS, {"D": "exit"})
        with self.assertRaisesRegex(ValueError, "ACP 通信"):
            asyncio.run(execute(self.org, "case", "topdown"))
        rows, sessions = trace(self.org, "case")
        self.assertEqual(
            [r["state"] for r in rows], ["waiting", "approval", "approval", "approval", "unknown"]
        )
        with self.assertRaisesRegex(ValueError, "未終了"):
            vote(self.org, rows[0]["id"], "secretary", True, "未確定")
        self.assertTrue(all(s["closed_at"] for s in sessions))
        self.assertFalse((self.org.workspace("case") / "selection.json").exists())

    def test_missing_required_skill(self):
        path = self.org.root / "agents/clerk.md"
        source = path.read_text(encoding="utf-8").replace(", comparison", "")
        path.write_text(source, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "必須スキル不足"):
            self.play("qualified", org=Organization.load(self.org.root))
        self.assertEqual(trace(self.org, "qualified")[0], [])

    def test_required_artifact(self):
        job = self.pending("output")
        path = self.org.workspace("output") / "selection.json"
        saved = path.rename(path.with_suffix(".saved"))
        with self.assertRaisesRegex(ValueError, "必須成果物"):
            vote(self.org, job, "secretary", True, "確認")
        saved.rename(path)
        self.assertEqual(vote(self.org, job, "secretary", True, "確認")["state"], "completed")

    def test_council_rejects_duplicate_and_unanimity_fails(self):
        job = self.pending("council")
        with self.assertRaisesRegex(ValueError, "決裁権"):
            vote(self.org, job, "secretary", True, "越権")
        self.assertEqual(vote(self.org, job, "A", True, "賛成")["state"], "approval")
        with self.assertRaisesRegex(ValueError, "投票済み"):
            vote(self.org, job, "A", True, "重複")
        self.assertEqual(vote(self.org, job, "B", False, "反対")["state"], "failed")
        with connect(self.org) as db:
            self.assertEqual([v["role"] for v in db.show_job(job)["votes"]], ["A", "B"])

    def test_delegation_transfers_vote(self):
        job = self.pending("delegated")
        with self.assertRaisesRegex(ValueError, "委譲"):
            delegate(self.org, job, "secretary", "A", "対象外")
        delegate(self.org, job, "secretary", "clerk", "正式な委譲")
        with self.assertRaisesRegex(ValueError, "決裁権"):
            vote(self.org, job, "secretary", True, "二重決裁")
        self.assertEqual(vote(self.org, job, "clerk", True, "確認")["state"], "completed")

    def test_refusal_and_disconnect(self):
        for fault, state, reason in [
            ("refuse", "failed", "declined"),
            ("exit", "unknown", "ACP 通信"),
        ]:
            with self.subTest(fault=fault):
                deal(self.org, fault, CARDS, {"A": fault})
                with self.assertRaisesRegex(ValueError, reason):
                    asyncio.run(execute(self.org, fault, "topdown"))
                rows, sessions = trace(self.org, fault)
                self.assertEqual(
                    [r["state"] for r in rows], ["waiting" if fault == "exit" else "failed", state]
                )
                self.assertTrue(all(s["closed_at"] for s in sessions))
                self.assertFalse((self.org.workspace(fault) / "selection.json").exists())

    def test_contacts_never_enter_saved_skills(self):
        deal(self.org, "case", CARDS)
        task = json.dumps({"op": "relay", "reports": [{"player": "A", "value": 9}]})
        target = Deployment.load(self.org, "B")
        contacts = {"A": "前の担当"}
        self.assertIn("前の担当", target.prompt(task, contacts=contacts))
        first = asyncio.run(ask(self.org, "B", "case", task, contacts=contacts, timeout=10))
        saved = self.org.workspace("case") / ".hands/B" / first["external_id"]
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8")), target.skills)
        second = asyncio.run(resume_session(self.org, first["session"], task, timeout=10))
        self.assertEqual(second["mode"], "load")
        for result in (first, second):
            self.assertEqual(
                [x["player"] for x in json.loads(result["response"])["reports"]], ["A", "B"]
            )
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8")), target.skills)

    def test_restore_session_after_new_deal(self):
        deal(self.org, "case", CARDS)
        first = asyncio.run(ask(self.org, "A", "case", READ, timeout=10))
        path = self.org.workspace("case") / ".hands/A/card.json"
        path.write_text(json.dumps({"value": 17}), encoding="utf-8")
        second = asyncio.run(resume_session(self.org, first["session"], READ, timeout=10))
        self.assertEqual(second["mode"], "load")
        self.assertEqual(first["external_id"], second["external_id"])
        self.assertNotEqual(first["session"], second["session"])
        self.assertEqual(
            [json.loads(x["response"])["report"]["value"] for x in (first, second)], [4, 17]
        )
        usage = report(self.org, session=first["session"])
        self.assertEqual((usage["turn_count"], usage["session_count"]), (2, 1))
        with self.assertRaisesRegex(ValueError, "継続先"):
            asyncio.run(resume_session(self.org, first["session"], READ))

    def test_skill_update_and_package_rollback(self):
        self.assertEqual(set(impact(self.org, "comparison")["teams"]), set(POLICIES))
        dest = self.base / "target"
        initialize(dest)
        original = self.base / "original.zip"
        before = build(self.org, "qualified", original)
        install(Organization.load(dest), original.read_bytes())
        self.play("qualified", [5] * 4, "before", Organization.load(dest))
        skill = self.org.root / "skills/comparison/SKILL.md"
        changed = skill.read_text(encoding="utf-8").replace("ascending", "descending")
        skill.write_text(changed, encoding="utf-8")
        revision = self.base / "changed.zip"
        after = build(self.org, "qualified", revision)
        self.assertNotEqual(before["revision"], after["revision"])
        install(Organization.load(dest), revision.read_bytes(), update=True)
        # Both the clerk in the installed team and the relay team on the source
        # now use the modified skill. The independent oracle must catch both.
        for org, mode in [(Organization.load(dest), "qualified"), (self.org, "peer")]:
            with self.subTest(team=mode), self.assertRaisesRegex(AssertionError, "選抜結果"):
                self.play(mode, [5] * 4, "after", org)
        self.assertEqual(
            restore(Organization.load(dest), "qualified")["revision"], before["revision"]
        )
        self.play("qualified", [5] * 4, "restored", Organization.load(dest))


if __name__ == "__main__":
    unittest.main()
