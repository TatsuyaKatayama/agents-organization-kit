"""Freeze tested skill content from a candidate organization, separate from production."""

import json

from .execution import OnHold
from .ledger import now
from .mediation import require
from .organization import Organization
from .planning import canonical, fingerprint
from .quality import impact, suite


class SkillManager:
    def __init__(self, ledger, check):
        self.ledger = ledger
        self.db = ledger.db
        self.check = check

    def _inspect(self, skill, runs):
        org = Organization.load(self.ledger.org.root)
        teams = impact(org, skill)["teams"]
        if not teams or teams.keys() != runs.keys():
            raise OnHold("影響を受ける全チームの試験が必要です。")
        revisions = {}
        for team, run in runs.items():
            _, _, inputs, revision = suite(org, team)
            result = self.db.execute(
                """SELECT 1 FROM quality_runs q WHERE id=? AND team=? AND revision=? AND inputs=?
                AND planned>0 AND planned=(SELECT count(*) FROM trials WHERE run=q.id AND passed=1)""",
                (run, team, revision, inputs),
            ).fetchone()
            if not result:
                raise OnHold("現在の構成で必須試験に合格していません。")
            revisions[team] = revision
        text = (org.root / "skills" / skill / "SKILL.md").read_text(encoding="utf-8-sig")
        return {"text": text, "teams": revisions}

    def stage(self, skill, runs):
        content = self._inspect(skill, runs)
        revision = fingerprint([content, runs])
        self.db.execute(
            "INSERT OR IGNORE INTO candidates(kind,name,revision,content,tests) VALUES ('skill',?,?,?,?)",
            (skill, revision, canonical(content), canonical(runs)),
        )
        return self.db.execute(
            "SELECT id FROM candidates WHERE kind='skill' AND name=? AND revision=?",
            (skill, revision),
        ).fetchone()[0]

    def review(self, candidate, actor, evidence):
        row = self.db.execute(
            "SELECT * FROM candidates WHERE id=? AND kind='skill'", (candidate,)
        ).fetchone()
        if (
            not row
            or actor != Organization.load(self.ledger.org.root).secretary
            or not evidence.strip()
        ):
            raise ValueError("秘書の確認と根拠が必要です。")
        require(self.check, actor, "review_candidate", (candidate, row["revision"]))
        runs = json.loads(row["tests"])
        if fingerprint([self._inspect(row["name"], runs), runs]) != row["revision"]:
            raise OnHold("候補が変更されました。")
        self.db.execute(
            "INSERT INTO candidate_reviews VALUES (?,?,?,?)", (candidate, actor, evidence, now())
        )
        return row["revision"]
