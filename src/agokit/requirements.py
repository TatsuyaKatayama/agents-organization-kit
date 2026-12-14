"""Versioned, layered boolean constraints for a task. Changes never rewrite prior evidence."""

import json
from dataclasses import astuple
from datetime import UTC, datetime

from .designs import text
from .execution import OnHold, VersionRef
from .history import VersionManager
from .mediation import require
from .planning import _time, canonical

SCOPES = ("organization", "analysis", "task", "project")


class RequirementManager:
    def __init__(self, ledger, check):
        self.ledger = ledger
        self.db = ledger.db
        self.check = check

    def publish(
        self,
        scope,
        subject,
        revision,
        rules,
        actor,
        reason,
        *,
        previous=None,
        exceptions=None,
        effective=None,
        action="new",
        affected=None,
    ):
        if scope not in SCOPES or action not in ("new", "rerun", "reevaluate", "invalidate"):
            raise ValueError("要求の適用範囲・変更種別を確認してください。")
        key = (scope, text(subject), text(revision))
        require(self.check, actor, "publish", (*key, action))
        when = _time(effective or datetime.now(UTC))
        latest = self.db.execute(
            "SELECT revision,effective FROM requirement_changes WHERE scope=? AND subject=? ORDER BY effective DESC,id DESC LIMIT 1",
            key[:2],
        ).fetchone()
        if (latest[0] if latest else None) != previous or (latest and latest[1] > when):
            raise OnHold("変更元か適用順序が一致しません。")
        exceptions = exceptions or {}
        if (
            not rules
            or any(not text(k) or type(v) is not bool for k, v in rules.items())
            or not exceptions.keys() <= rules.keys()
        ):
            raise ValueError("要求条件と例外範囲が不正です。")
        for approver in exceptions.values():
            text(approver)
        if action != "new" and (not previous or not affected):
            raise ValueError("変更元と影響先が必要です。")
        if action == "invalidate" and when > _time(datetime.now(UTC)):
            raise ValueError("失効は即時のみ指定できます。")
        text(reason)
        self.db.execute(
            "INSERT INTO requirements VALUES(?,?,?,?,?)",
            (*key, canonical(rules), canonical(exceptions)),
        )
        change = self.db.execute(
            """INSERT INTO requirement_changes(scope,subject,previous,revision,action,affected,effective,actor,reason)
          VALUES(?,?,?,?,?,?,?,?,?)""",
            (scope, subject, previous, revision, action, canonical(affected), when, actor, reason),
        ).lastrowid
        if action == "invalidate":
            VersionManager(self.ledger).invalidate(
                VersionRef(scope, subject, previous), reason, actor
            )
        return change

    def grant_exception(self, ref, rule, project, task, purpose, actor, reason, expires):
        key = astuple(ref)
        row = self.db.execute(
            "SELECT exceptions FROM requirements WHERE scope=? AND subject=? AND revision=?", key
        ).fetchone()
        if not row or json.loads(row[0]).get(rule) != text(actor) or expires <= datetime.now(UTC):
            raise ValueError("この例外を認めることはできません。")
        require(self.check, actor, "exception", (*key, rule, project, task, purpose))
        self.db.execute(
            "INSERT INTO exceptions VALUES(NULL,?,?,?,?,?,?,?,?,?,?)",
            (
                *key,
                rule,
                text(project),
                canonical(astuple(task)),
                text(purpose),
                actor,
                text(reason),
                _time(expires),
            ),
        )

    def resolve(self, project, task, purpose, *, pinned=None):
        at = _time(datetime.now(UTC))
        subjects = (self.ledger.org.name, task.analysis_id, canonical(astuple(task)), project)
        result = {}
        refs = []
        for scope, subject in zip(SCOPES, subjects, strict=True):
            if pinned is None:
                row = self.db.execute(
                    """SELECT r.* FROM requirements r JOIN requirement_changes c USING(scope,subject,revision)
                   WHERE scope=? AND subject=? AND effective<=? ORDER BY effective DESC,id DESC LIMIT 1""",
                    (scope, subject, at),
                ).fetchone()
            else:
                revision = next(
                    (v.version for v in pinned if (v.kind, v.object_id) == (scope, subject)), None
                )
                if revision is None:
                    continue
                row = self.db.execute(
                    "SELECT * FROM requirements WHERE scope=? AND subject=? AND revision=?",
                    (scope, subject, revision),
                ).fetchone()
                if not row:
                    raise OnHold("固定した要求が不明です。")
            if not row:
                continue
            ref = VersionRef(scope, subject, row["revision"])
            refs.append(ref)
            if self.db.execute(
                "SELECT 1 FROM invalid_versions WHERE kind=? AND object_id=? AND version=?",
                astuple(ref),
            ).fetchone():
                raise OnHold("要求版が失効しています。")
            for key, value in json.loads(row["body"]).items():
                override = self.db.execute(
                    """SELECT actor FROM exceptions WHERE scope=? AND subject=? AND revision=? AND rule=? AND project=? AND task=? AND purpose=? AND expires>? ORDER BY id DESC LIMIT 1""",
                    (*astuple(ref), key, project, canonical(astuple(task)), purpose, at),
                ).fetchone()
                if override:
                    require(
                        self.check,
                        override[0],
                        "exception",
                        (*astuple(ref), key, project, task, purpose),
                    )
                    continue
                if result.setdefault(key, value) != value:
                    raise OnHold(f"上位要求と矛盾する条件です: {key}")
        return result, tuple(refs)

    def history(self, scope, subject):
        rows = self.ledger.rows(
            "SELECT * FROM requirement_changes WHERE scope=? AND subject=? ORDER BY effective,id",
            scope,
            subject,
        )
        for row in rows:
            row["affected"] = json.loads(row["affected"])
        return rows
