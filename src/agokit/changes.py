"""Current-policy review, atomic publication and comparable follow-up evidence."""

import json

from .execution import OnHold
from .goals import _number
from .learning import RetrospectiveManager
from .ledger import now
from .mediation import require
from .planning import _time, canonical


def verify_releases(ledger, target):
    """Reject local edits or package restores that differ from a managed release."""
    for skill in target.skills:
        row = ledger.db.execute(
            """SELECT c.content,c.revision FROM skill_releases r
            JOIN improvements i ON r.change_id=i.id JOIN candidates c ON i.candidate=c.id
            WHERE r.name=?""",
            (skill,),
        ).fetchone()
        if row:
            text = (ledger.org.root / "skills" / skill / "SKILL.md").read_text(encoding="utf-8-sig")
            if (
                text != json.loads(row["content"])["text"]
                or ledger.db.execute(
                    "SELECT 1 FROM invalid_versions WHERE kind='skill' AND object_id=? AND version=?",
                    (skill, row["revision"]),
                ).fetchone()
            ):
                raise OnHold("本番スキルの版を確認してください。")


def measurement(start, end, value, data, evidence):
    start, end = _time(start), _time(end)
    if start >= end or not _number(value) or not data or not evidence:
        raise ValueError("期間、実測値、データ版と根拠が必要です。")
    return {"start": start, "end": end, "value": value, "data": data, "evidence": evidence}


class ChangeManager(RetrospectiveManager):
    def __init__(self, ledger, check, current_rule):
        super().__init__(ledger, check)
        self.current_rule = current_rule

    def _candidate(self, key):
        row = self.db.execute(
            """SELECT c.* FROM candidates c JOIN candidate_reviews r ON r.candidate=c.id
            WHERE c.id=? AND c.kind='skill' AND NOT EXISTS
            (SELECT 1 FROM invalid_versions WHERE kind=c.kind AND object_id=c.name AND version=c.revision)""",
            (key,),
        ).fetchone()
        if not row:
            raise OnHold("有効な確認済み候補が必要です。")
        return row

    def _active(self, name):
        row = self.db.execute(
            "SELECT change_id FROM skill_releases WHERE name=?", (name,)
        ).fetchone()
        return row[0] if row else None

    def _event(self, key, action, actor, rule, evidence):
        if not evidence.strip() or not rule or not actor:
            raise ValueError("判断者、現行規則と根拠が必要です。")
        self.db.execute(
            "INSERT INTO change_events(change_id,action,actor,rule,evidence,at) VALUES (?,?,?,?,?,?)",
            (key, action, actor, rule, evidence, now()),
        )

    def submit(self, hypothesis, candidate, actor, owner, metric, formula, baseline, due):
        finding = self._finding(hypothesis)
        base = measurement(*baseline)
        if (
            finding["kind"] != "hypothesis"
            or not all((actor, owner, metric, formula))
            or base["end"] > now()
            or _time(due) <= now()
        ):
            raise ValueError("改善仮説、担当者、確認指標、式と確認時期が必要です。")
        self.evidence(finding["schedule"], actor)
        c = self._candidate(candidate)
        rule = self.current_rule()
        if not rule:
            raise OnHold("現行規則が不明です。")
        require(self.check, actor, "submit", (rule, c["name"], c["revision"], hypothesis))
        return self.db.execute(
            """INSERT INTO improvements(hypothesis,candidate,previous,proposer,owner,rule,metric,baseline,due,state,created)
            VALUES (?,?,?,?,?,?,?,?,?,'proposed',?)""",
            (
                hypothesis,
                candidate,
                self._active(c["name"]),
                actor,
                owner,
                rule,
                canonical([metric, formula]),
                canonical(base),
                _time(due),
                now(),
            ),
        ).lastrowid

    def _get(self, key):
        row = self.db.execute("SELECT * FROM improvements WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("変更提案がありません。")
        return row

    def decide(self, key, actor, action, evidence):
        change = self._get(key)
        permitted = {"proposed": {"approve", "reject"}, "approved": {"withdraw", "apply"}}
        if action not in permitted.get(change["state"], set()) or not evidence.strip():
            raise ValueError("変更状態または判断根拠が不正です。")
        rule = self.current_rule()
        if not rule:
            raise OnHold("現行規則が不明です。")
        require(self.check, actor, action, (rule, key, change["candidate"]))
        if action in ("approve", "apply"):
            candidate = self._candidate(change["candidate"])
            self.evidence(self._finding(change["hypothesis"])["schedule"], actor)
            if change["rule"] != rule or self._active(candidate["name"]) != change["previous"]:
                raise OnHold("現行規則または適用対象が変わりました。再提案してください。")
            if action == "apply":
                from .organization import Organization
                from .quality import impact, suite

                org = Organization.load(self.ledger.org.root)
                name = candidate["name"]
                tested = json.loads(candidate["content"])
                actual = {team: suite(org, team)[3] for team in impact(org, name)["teams"]}
                if (
                    actual != tested["teams"]
                    or (org.root / "skills" / name / "SKILL.md").read_text(encoding="utf-8-sig")
                    != tested["text"]
                ):
                    raise OnHold("反映対象と試験済み構成が異なります。")
                reviewer = self.db.execute(
                    "SELECT actor FROM change_events WHERE change_id=? AND action='approve'", (key,)
                ).fetchone()[0]
                require(self.check, reviewer, "approve", (rule, key, change["candidate"]))
                self.db.execute(
                    """INSERT INTO skill_releases VALUES (?,?) ON CONFLICT(name)
                    DO UPDATE SET change_id=excluded.change_id""",
                    (candidate["name"], key),
                )
        self._event(key, action, actor, rule, evidence)
        state = {
            "approve": "approved",
            "reject": "rejected",
            "withdraw": "withdrawn",
            "apply": "applied",
        }[action]
        self.db.execute("UPDATE improvements SET state=? WHERE id=?", (state, key))

    def production(self, name, actor):
        key = self._active(name)
        if not key:
            raise OnHold("未反映のスキルです。")
        change = self._get(key)
        candidate = self._candidate(change["candidate"])
        require(self.check, actor, "read_skill", (name, candidate["revision"]))
        return {
            "change": key,
            "revision": candidate["revision"],
            "text": json.loads(candidate["content"])["text"],
        }

    def evaluate_effect(self, key, actor, after, factors):
        change = self._get(key)
        if (
            change["state"] != "applied"
            or change["owner"] != actor
            or change["rule"] != self.current_rule()
        ):
            raise OnHold("反映済みの変更、評価担当と規則版を確認してください。")
        applied = self.db.execute(
            "SELECT at FROM change_events WHERE action='apply' AND change_id=?", (key,)
        ).fetchone()[0]
        end = measurement(*after)
        before = json.loads(change["baseline"])
        factors = set(factors)
        if (
            end["start"] < applied
            or end["end"] > now()
            or end["data"] == before["data"]
            or not factors
            or not factors
            <= {"none", "workload", "difficulty", "model", "team", "environment", "other"}
            or ("none" in factors and len(factors) > 1)
        ):
            raise ValueError("適用後の集計期間、別データ版と交絡要因を確認してください。")
        candidate = self._candidate(change["candidate"])
        if self._active(candidate["name"]) != key:
            raise OnHold("対象版が変更されています。")
        require(self.check, actor, "evaluate_effect", (key, change["metric"]))
        self.db.execute(
            "INSERT INTO effects VALUES (?,?,?,?,?)",
            (key, actor, canonical(end), canonical(sorted(factors)), now()),
        )
        return {
            "change": key,
            "metric": json.loads(change["metric"]),
            "revision": candidate["revision"],
            "delta": end["value"] - before["value"],
            "factors": sorted(factors),
        }
