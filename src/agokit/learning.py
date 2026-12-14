"""Scheduled reviews and knowledge derived from traceable evidence."""

import json

from .execution import OnHold
from .ledger import now
from .mediation import require
from .planning import _time, canonical


class RetrospectiveManager:
    def __init__(self, ledger, check):
        self.ledger = ledger
        self.db = ledger.db
        self.check = check

    def schedule(self, project, scope, subjects, trigger, start, end, due, *, owner=None):
        org = self.ledger.org
        subjects = sorted(set(subjects))
        start, end, due = map(_time, (start, end, due))
        if (
            not subjects
            or not set(subjects) <= org.agents.keys()
            or not start < end <= due
            or trigger not in ("manual", "periodic", "close")
            or scope not in ("personal", "team", "project", "organization")
        ):
            raise ValueError("対象、期間、期日と契機を確認してください。")
        if scope == "personal":
            if len(subjects) != 1:
                raise ValueError("個人の対象者は一名です。")
            owner = subjects[0]
        elif scope == "organization":
            owner = org.secretary
        elif scope == "team" and not owner:
            parents = [
                {
                    r[0]
                    for r in self.db.execute(
                        "SELECT supervisor FROM reporting WHERE agent=?", (agent,)
                    )
                }
                for agent in subjects
            ]
            if len(parents[0]) == 1 and all(p == parents[0] for p in parents):
                owner = next(iter(parents[0]))
        if owner not in org.agents:
            raise ValueError("振り返りの責任者を明示してください。")
        return self.db.execute(
            """INSERT INTO review_schedule(project,scope,subjects,owner,trigger,start,end,due)
          VALUES (?,?,?,?,?,?,?,?)""",
            (project, scope, canonical(subjects), owner, trigger, start, end, due),
        ).lastrowid

    def overdue(self, actor, at):
        require(self.check, actor, "review_schedule", actor)
        return self.ledger.rows(
            """SELECT * FROM review_schedule s WHERE owner=? AND due<=?
            AND NOT EXISTS(SELECT 1 FROM findings f WHERE f.schedule=s.id AND f.kind='conclusion') ORDER BY due""",
            actor,
            _time(at),
        )

    def _schedule(self, key, actor):
        row = self.db.execute("SELECT * FROM review_schedule WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("未登録の振り返りです。")
        require(self.check, actor, "review", (row["project"], key))
        return row

    def _route(self, schedule, actor, request):
        message = self.db.execute(
            """SELECT m.* FROM messages m JOIN jobs j ON j.id=m.job
            WHERE m.id=? AND j.project=? AND m.sent>=? AND m.sent<?""",
            (request, schedule["project"], schedule["start"], schedule["end"]),
        ).fetchone()
        if not message or not set(json.loads(schedule["subjects"])).intersection(
            (message["sender"], message["recipient"])
        ):
            raise ValueError("対象期間・案件・対象者に一致する通信がありません。")
        require(self.check, actor, "inspect_message", (schedule["project"], request))
        for ref in json.loads(message["refs"]):
            require(self.check, actor, "read", (schedule["project"], ref))
        return message

    def record(self, key, actor, kind, content, evidence, *, request=None, refs=()):
        s = self._schedule(key, actor)
        if (
            kind not in ("observation", "hypothesis", "conclusion")
            or not content.strip()
            or not evidence.strip()
        ):
            raise ValueError("観測、仮説、結論と根拠を確認してください。")
        if kind == "conclusion":
            secretary_review = s["scope"] == "personal" and s["owner"] == self.ledger.org.secretary
            if actor != ("user" if secretary_review else s["owner"]):
                raise OnHold("振り返りの最終判断者が異なります。")
            self.evidence(key, actor)
        elif actor != s["owner"]:
            raise OnHold("担当する振り返りではありません。")
        if kind == "hypothesis":
            self.evidence(key, actor, allow_pending=True)
        sources = set(refs)
        if request:
            sources.update(json.loads(self._route(s, actor, request)["refs"]))
        if kind == "observation" and not sources:
            raise ValueError("観測には情報源が必要です。")
        for ref in sources:
            require(self.check, actor, "read", (s["project"], ref))
        return self.db.execute(
            "INSERT INTO findings(schedule,kind,actor,content,request,refs,evidence,at) VALUES (?,?,?,?,?,?,?,?)",
            (key, kind, actor, content, request, canonical(sorted(sources)), evidence, now()),
        ).lastrowid

    def evidence(self, key, actor, *, allow_pending=False):
        s = self._schedule(key, actor)
        sources = set()
        routes = []
        pending = False
        observations = 0
        for f in self.db.execute("SELECT * FROM findings WHERE schedule=?", (key,)):
            observations += f["kind"] == "observation"
            sources.update(json.loads(f["refs"]))
            if f["request"]:
                m = self._route(s, actor, f["request"])
                routes.append(
                    {
                        k: m[k]
                        for k in ("sender", "recipient", "sent", "received", "opened", "answered")
                    }
                )
                pending |= not (m["received"] and m["opened"])
        for ref in sources:
            require(self.check, actor, "read", (s["project"], ref))
        if not observations or (pending and not allow_pending):
            raise OnHold("振り返りの証跡は要調査です。")
        return {
            "project": s["project"],
            "refs": sorted(sources),
            "routes": routes,
            "pending": pending,
        }

    def _finding(self, key):
        row = self.db.execute("SELECT * FROM findings WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("振り返り記録が存在しません。")
        return row


class KnowledgeManager(RetrospectiveManager):
    def record_knowledge(self, finding, actor, content, conditions):
        source = self._finding(finding)
        self.evidence(source["schedule"], actor)
        require(self.check, actor, "knowledge", finding)
        if not content.strip() or not conditions.strip():
            raise ValueError("知識と成立条件が必要です。")
        return self.db.execute(
            "INSERT INTO knowledge(finding,author,content,conditions,at) VALUES (?,?,?,?,?)",
            (finding, actor, content, conditions, now()),
        ).lastrowid

    def share(self, key, actor, recipient, purpose):
        row = self.db.execute("SELECT * FROM knowledge WHERE id=?", (key,)).fetchone()
        if not row or not recipient or not purpose:
            raise ValueError("知識、共有先、利用目的を指定してください。")
        finding = self._finding(row["finding"])
        info = self.evidence(finding["schedule"], actor)
        project = info["project"]
        for ref in [*info["refs"], f"knowledge:{key}"]:
            require(self.check, actor, "read", (project, ref))
            require(self.check, actor, "share", (project, ref, recipient, purpose))
            require(self.check, recipient, "read", (project, ref))
        return {"content": row["content"], "conditions": row["conditions"], "kind": finding["kind"]}
