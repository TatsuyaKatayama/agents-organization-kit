"""Pinned version references and access-scoped, read-only job history."""

import hashlib
import json
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from .execution import VersionRef
from .ledger import now


def _versions(refs):
    result = {}
    for ref in refs:
        if not isinstance(ref, VersionRef):
            raise TypeError("版付きの参照が必要です。")
        key = (ref.kind, ref.object_id)
        if result.setdefault(key, ref.version) != ref.version:
            raise ValueError("同じ対象に異なる版が指定されています。")
    return result


class VersionManager:
    def __init__(self, ledger):
        self.ledger = ledger
        self.db = ledger.db

    def capture_snapshot(self, job, attempt, refs):
        versions = _versions(refs)
        items = [asdict(VersionRef(*key, version)) for key, version in sorted(versions.items())]
        self.db.execute(
            "INSERT INTO snapshots VALUES (?,?,?,?)", (job, attempt, json.dumps(items), now())
        )

    def get_snapshot(self, job, attempt, current=None):
        row = self.db.execute(
            "SELECT * FROM snapshots WHERE job=? AND attempt=?", (job, attempt)
        ).fetchone()
        if not row:
            raise ValueError("試行の版記録がありません。")
        refs = json.loads(row["refs"])
        pinned = _versions(VersionRef(**ref) for ref in refs)
        unavailable = []
        if current is None:
            latest = {}
            for key in pinned:
                try:
                    latest[key] = self._resolve(job, *key)
                except (OSError, ValueError, KeyError):
                    latest[key] = pinned[key]
                    unavailable.append({"kind": key[0], "object_id": key[1]})
        else:
            latest = _versions(current)
        diff = [
            {
                "kind": key[0],
                "object_id": key[1],
                "fixed": pinned.get(key),
                "current": latest.get(key),
            }
            for key in sorted(pinned.keys() | latest.keys())
            if pinned.get(key) != latest.get(key)
        ]
        expired = [
            ref
            for ref in refs
            if self.db.execute(
                """SELECT 1 FROM invalid_versions
                   WHERE kind=:kind AND object_id=:object_id AND version=:version""",
                ref,
            ).fetchone()
        ]
        return {
            **row,
            "refs": refs,
            "diff": diff,
            "expired": expired,
            "verified": bool(refs),
            "unavailable": unavailable,
        }

    def _resolve(self, job, kind, name):
        from .deployment import Deployment
        from .workflows import Team, config_version, workflow_path

        org = self.ledger.org
        if kind == "workflow":
            return hashlib.sha256(workflow_path(org, name).read_bytes()).hexdigest()
        if kind == "config":
            return config_version(org, Team.load(org, name))
        if kind == "deployment":
            acp = self.db.execute("SELECT 1 FROM acp_turns WHERE job=?", (job,)).fetchone()
            return Deployment.load(org, name, resolve=bool(acp)).summary()["revision"]
        raise ValueError("現行版の指定が必要です。")

    def check(self, job, attempt):
        if self.db.execute(
            """SELECT 1 FROM snapshots s,json_each(s.refs) r JOIN invalid_versions i
               ON json_extract(r.value,'$.kind')=i.kind
               AND json_extract(r.value,'$.object_id')=i.object_id
               AND json_extract(r.value,'$.version')=i.version WHERE s.job=? AND s.attempt=?""",
            (job, attempt),
        ).fetchone():
            raise ValueError("失効した版は開始・再開・正式受入できません。")

    def invalidate(self, ref: VersionRef, reason: str, actor: str):
        if not reason.strip() or not actor.strip():
            raise ValueError("失効の理由と判断者が必要です。")
        result = self.db.execute(
            "INSERT OR IGNORE INTO invalid_versions VALUES (?,?,?,?,?)",
            (ref.kind, ref.object_id, ref.version, reason, now()),
        )
        if not result.rowcount:
            return []
        affected = self.db.execute(
            """SELECT s.job,s.attempt FROM snapshots s WHERE EXISTS (
               SELECT 1 FROM json_each(s.refs) r WHERE json_extract(r.value,'$.kind')=:kind
               AND json_extract(r.value,'$.object_id')=:object_id
               AND json_extract(r.value,'$.version')=:version)""",
            asdict(ref),
        ).fetchall()
        for job, attempt in affected:
            row = self.ledger._job(job)
            if row["current_attempt"] == attempt:
                self.db.execute(
                    """UPDATE attempts SET stop_requested=1
                       WHERE job=? AND attempt=? AND state='running'""",
                    (job, attempt),
                )
                self.ledger._record(job, None, "version_invalidated", row["state"], actor=actor)
        return [(r["job"], r["attempt"]) for r in affected]


class EventStore:
    def __init__(self, ledger):
        self.db = ledger.db

    def append_event(
        self,
        row,
        session,
        actor,
        kind,
        previous,
        state,
        at,
        *,
        note=None,
        artifact=None,
        cause=None,
        reasons=(),
        stop_requested=0,
    ):
        return self.db.execute(
            """INSERT INTO events(job,attempt,session,actor,kind,previous_state,state,at,
               note,artifact,cause,revision,reasons,stop_requested) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                row["id"],
                row["current_attempt"],
                session,
                actor,
                kind,
                previous,
                state,
                at,
                note,
                artifact,
                cause,
                row["revision"] + 1,
                json.dumps(reasons),
                stop_requested,
            ),
        ).lastrowid


class StatusManager:
    """Scope comes from the trusted caller. None means the local organization owner."""

    def __init__(self, ledger, *, viewer, permission_version, projects=None, job_ids=None):
        self.ledger = ledger
        self.db = ledger.db
        self.projects = None if projects is None else sorted(set(projects))
        self.job_ids = None if job_ids is None else sorted(set(job_ids))
        scope = [str(ledger.org.root), viewer, permission_version, self.projects, self.job_ids]
        self.scope = hashlib.sha256(json.dumps(scope).encode()).hexdigest()

    def _visible(self, row):
        return (self.projects is None or row["project"] in self.projects) and (
            self.job_ids is None or row["id"] in self.job_ids
        )

    def _cursor(self, position):
        return f"{position}.{self.scope}"

    def get_status(self):
        position = self.db.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]
        rows = self.ledger.rows(
            """SELECT j.id,j.project,j.parent,j.parent_attempt,j.current_attempt,j.revision,
               a.state,a.stop_requested,a.agent FROM jobs j JOIN attempts a
               ON a.job=j.id AND a.attempt=j.current_attempt ORDER BY j.id"""
        )
        visible = {r["id"]: r for r in rows if self._visible(r)}
        for row in visible.values():
            row["children"] = Counter()
            row["reasons"] = []
        for row in visible.values():
            parent = visible.get(row["parent"])
            if not parent:
                row["parent"] = row["parent_attempt"] = None
            elif row["parent_attempt"] == parent["current_attempt"]:
                parent["children"][row["state"]] += 1
        for job, reason in self.db.execute(
            """SELECT DISTINCT w.job,w.reason FROM waits w JOIN jobs j ON j.id=w.job
               AND j.current_attempt=w.attempt WHERE w.resolved_at IS NULL AND w.required
               ORDER BY w.job,w.reason"""
        ):
            if job in visible:
                visible[job]["reasons"].append(reason)
        if self.ledger.version >= 12:
            for (
                item
            ) in self.ledger.rows("""SELECT w.job,w.reason,w.target,o.resolver,o.owner FROM waits w
                JOIN wait_owners o ON o.wait_id=w.id JOIN jobs j ON j.id=w.job AND w.attempt=j.current_attempt
                WHERE w.resolved_at IS NULL"""):
                if item["job"] in visible and item["resolver"] in visible:
                    visible[item["job"]].setdefault("resolvers", []).append(item)
        return {"jobs": list(visible.values()), "cursor": self._cursor(position)}

    def get_events_since(self, cursor, *, limit=200):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("差分の取得件数は1〜1000です。")
        position, _, scope = cursor.partition(".")
        reset = {"resync_required": True}
        if (
            scope != self.scope
            or not position.isascii()
            or not position.isdigit()
            or len(position) > 19
        ):
            return reset
        position = int(position)
        cutoff = (datetime.now(UTC) - timedelta(days=90)).isoformat(timespec="microseconds")
        first, last = self.db.execute(
            "SELECT coalesce(max(CASE WHEN at<? THEN id END),0),coalesce(max(id),0) FROM events",
            (cutoff,),
        ).fetchone()
        if not first <= position <= last:
            return reset
        events = []
        for row in self.ledger.rows(
            """SELECT e.job AS id,j.project,e.id AS event_id,e.at,e.kind,e.previous_state,
               e.state,e.actor,e.attempt,e.revision,e.reasons,e.stop_requested,
               j.parent,j.parent_attempt,a.agent FROM events e JOIN jobs j ON j.id=e.job
               JOIN attempts a ON a.job=e.job AND a.attempt=e.attempt
               WHERE e.id>? ORDER BY e.id LIMIT ?""",
            position,
            limit,
        ):
            position = row["event_id"]
            if self._visible(row):
                row["reasons"] = json.loads(row["reasons"])
                if self.job_ids is not None and row["parent"] not in self.job_ids:
                    row["parent"] = row["parent_attempt"] = None
                events.append(row)
        return {
            "events": events,
            "cursor": self._cursor(position),
            "has_more": position < last,
            "resync_required": False,
        }
