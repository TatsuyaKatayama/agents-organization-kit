"""Keep work resumable across attempts, waits and handoffs.

JobManager decides the next state. The ledger persists it, EventStore records
the change and reconciliation checks outstanding effects in the same transaction.
"""

import hashlib
import json
from dataclasses import asdict

from .execution import OnHold, TaskRef, VersionRef
from .history import EventStore, VersionManager
from .ledger import FINAL, now
from .reconciliation import has_unresolved_effects, reconcile_job_call

REASONS = ("resource", "dependency", "child", "response", "approval", "user_input", "conflict")


class JobManager:
    def __init__(self, ledger):
        self.ledger = ledger
        self.db = ledger.db
        self.versions = VersionManager(ledger)

    def attempt(self, job, attempt):
        row = self.db.execute(
            "SELECT * FROM attempts WHERE job=? AND attempt=?", (job, attempt)
        ).fetchone()
        if not row:
            raise ValueError("試行が存在しません。")
        return dict(row)

    def _live(self, row):
        if row["parent"] is not None:
            parent = self.ledger._job(row["parent"])
            if parent["current_attempt"] != row["parent_attempt"] or parent["state"] in FINAL:
                raise ValueError("親の現試行と一致しません。")

    def blocked_by(self, job):
        """Find jobs that cannot finish while job stays blocked. Include only mandatory edges."""
        edges = list(
            self.db.execute("""SELECT parent,id FROM jobs WHERE parent IS NOT NULL
            AND state NOT IN ('completed','failed','cancelled')
            UNION SELECT w.job,CAST(substr(w.target,5) AS INTEGER) FROM waits w
            JOIN jobs j ON j.id=w.job AND j.current_attempt=w.attempt
            WHERE w.required AND w.resolved_at IS NULL AND w.target LIKE 'job:%'""")
        )
        alternatives = {}
        for row in self.db.execute("""SELECT w.job,w.id,o.resolver FROM waits w
               JOIN jobs j ON w.job=j.id AND j.current_attempt=w.attempt
               JOIN wait_owners o ON o.wait_id=w.id
               JOIN jobs r ON r.id=o.resolver AND r.current_attempt=o.attempt
               WHERE w.required AND w.resolved_at IS NULL"""):
            alternatives.setdefault((row[0], row[1]), set()).add(row[2])
        limits = dict(self.db.execute("SELECT name,capacity FROM capacities"))
        held = []
        waiting = []
        for owner, needs, state in self.db.execute(
            "SELECT job,needs,state FROM reservations WHERE state IN ('waiting','held')"
        ):
            (held if state == "held" else waiting).append((owner, json.loads(needs)))
        # Start with every possible waiter. Eliminate jobs with a path to completion,
        # releasing only their capacity in this simulation.
        blocked = {job} | {a for a, _ in edges} | {owner for owner, _ in waiting}
        blocked.update(owner for owner, _ in alternatives)
        while True:
            dependent = {job} | {a for a, b in edges if b in blocked}
            dependent.update(
                owner for (owner, _), options in alternatives.items() if options <= blocked
            )
            remaining = limits.copy()
            for owner, needs in held:
                if owner in blocked:
                    for name, count in needs.items():
                        remaining[name] -= count
            for owner, needs in waiting:
                if any(remaining[k] < count <= limits[k] for k, count in needs.items()):
                    dependent.add(owner)
            if blocked == dependent:
                return blocked, remaining
            blocked = dependent

    def _owners(self, job, number, reason, target, resolvers):
        if (
            reason not in ("approval", "response", "conflict")
            or not resolvers
            or target.startswith("job:")
        ):
            raise ValueError("承認・応答・裁定の識別子と解消担当ジョブを指定してください。")
        wait = self.db.execute(
            """SELECT id FROM waits WHERE job=? AND attempt=? AND reason=? AND target=?
            AND resolved_at IS NULL""",
            (job, number, reason, target),
        ).fetchone()
        if not wait:
            raise ValueError("待機条件がありません。")
        self.db.execute("DELETE FROM wait_owners WHERE wait_id=?", (wait[0],))
        for other in set(resolvers):
            row = self.ledger._job(other)
            if row["state"] in FINAL or row["project"] != self.ledger._job(job)["project"]:
                raise ValueError("同じ案件の未完了ジョブが必要です。")
            n = row["current_attempt"]
            self.db.execute(
                "INSERT INTO wait_owners VALUES(?,?,?,?)",
                (wait[0], other, n, self.attempt(other, n)["agent"]),
            )
        self._check_owners(job, number)

    def _check_owners(self, job, number):
        groups = {}
        for w in self.ledger.rows(
            """SELECT w.id,w.reason,w.target,o.resolver,o.owner,o.attempt,
             j.current_attempt,j.state FROM waits w JOIN wait_owners o ON w.id=o.wait_id
             JOIN jobs j ON j.id=o.resolver
             WHERE w.job=? AND w.attempt=? AND w.required AND w.resolved_at IS NULL""",
            job,
            number,
        ):
            groups.setdefault((w["reason"], w["target"]), []).append(w)
        if not groups:
            return
        blocked, _ = self.blocked_by(job)
        for key, entries in groups.items():
            if not any(
                e["resolver"] not in blocked
                and e["attempt"] == e["current_attempt"]
                and e["state"] not in ("failed", "cancelled")
                for e in entries
            ):
                owners = [(e["resolver"], e["owner"]) for e in entries]
                raise OnHold(f"必須待機の循環または解消担当の変更です。{job} {key} {owners}")

    def record(
        self, job, session, kind, state, note=None, artifact=None, *, actor=None, cause=None
    ):
        """Shared state/event write for the original adapters and managed transitions."""
        row = self.ledger._job(job)
        number = row["current_attempt"]
        attempt = self.attempt(job, number)
        previous = None if kind in ("created", "retry") else attempt["state"]
        at = now()
        if session is not None:
            attached = self.db.execute(
                """SELECT s.agent FROM job_sessions j JOIN sessions s ON s.id=j.session
                   WHERE j.job=? AND j.session=? AND j.attempt=?""",
                (job, session, number),
            ).fetchone()
            if not attached:
                raise ValueError("現試行のセッションではありません。")
            actor = attached[0]
        if not actor:
            raise ValueError("更新主体を指定してください。")
        if kind not in ("version_invalidated", "child_failed", "attached", "acp"):
            self._live(row)
            if state in ("running", "completed", "approval") and kind != "use_confirmed":
                self.versions.check(job, number)
                if attempt["stop_requested"] and kind != "reconciliation":
                    raise OnHold("停止確認が必要です。")
                if state == "running" and attempt["remaining_ms"] == 0:
                    raise OnHold("実行予算を使い切っています。")
        if state in FINAL:
            if self.ledger.has_open_children(job) or has_unresolved_effects(self.ledger, job):
                raise OnHold("未終了の子または結果不明の行使があります。")
            self.db.execute(
                """UPDATE waits SET resolved_at=?,outcome=? WHERE job=? AND attempt=?
                   AND resolved_at IS NULL""",
                (at, state, job, number),
            )
        if kind == "workflow_error" and state == "waiting":
            self.db.execute(
                """INSERT INTO waits(job,attempt,reason,target,required,started_at)
                VALUES (?,?,'child','workflow:children',1,?)""",
                (job, number, at),
            )
        if state == "approval" and previous == "waiting":
            state = "waiting"
        if state == "approval":
            self.db.execute(
                """INSERT OR IGNORE INTO waits(job,attempt,reason,target,required,started_at)
                   VALUES (?,?,'approval','workflow',1,?)""",
                (job, number, at),
            )
            state = "waiting"
        reasons = self.ledger.reasons(job, number)
        self.ledger.save_job_state(row, state, reasons, at)
        event_id = EventStore(self.ledger).append_event(
            row,
            session,
            actor,
            kind,
            previous,
            state,
            at,
            note=note,
            artifact=artifact,
            cause=cause,
            reasons=reasons,
            stop_requested=attempt["stop_requested"],
        )
        if (
            row["parent"] is None
            and (row["state"] == "approval" or kind == "children_closed")
            and state in (*FINAL, "unknown")
        ):
            from .service_queue import Queue, installed

            if installed(self.db):
                run = self.db.execute(
                    "SELECT * FROM service_runs WHERE state=? AND resume=? AND project=? AND (state='approval' OR (due IS NULL AND json_extract(result,'$.reason')='child'))",
                    (row["state"], job, row["project"]),
                ).fetchone()
                if run:
                    Queue(self.ledger).workflow_result(run, json.loads(run["result"]))
        if state in FINAL and row["parent"] and previous not in FINAL:
            parent = self.ledger._job(row["parent"])
            if self.ledger.awaiting_children(parent):
                if parent["current_attempt"] == row[
                    "parent_attempt"
                ] and not self.ledger.has_open_children(parent["id"]):
                    outcome = (
                        "unknown" if has_unresolved_effects(self.ledger, parent["id"]) else "failed"
                    )
                    self.record(
                        parent["id"], None, "children_closed", outcome, actor="core", cause=event_id
                    )
            elif state == "failed":
                self.record(
                    parent["id"], None, "child_failed", parent["state"], actor=actor, cause=event_id
                )
        if self.ledger.org.home and state != "running":
            from .operations import OperationService

            OperationService(self.ledger).finish_stop()
        return self.ledger._job(job)

    def transition(self, job, *, attempt, revision, command_id, action, actor, **options):
        """Retrying the same command is safe even after a new attempt has started."""
        if not command_id or not actor:
            raise ValueError("操作 ID と主体が必要です。")
        data = json.dumps([action, actor, options], default=asdict, sort_keys=True, allow_nan=False)
        digest = hashlib.sha256(data.encode()).hexdigest()
        key = (job, attempt, command_id)
        prior = self.db.execute(
            "SELECT digest,result FROM job_commands WHERE job=? AND attempt=? AND command_id=?", key
        ).fetchone()
        if prior:
            if prior[0] != digest:
                raise ValueError("同じ操作 ID に異なる入力は指定できません。")
            return json.loads(prior[1])
        row = self.ledger._job(job)
        if (attempt, revision) != (row["current_attempt"], row["revision"]):
            raise ValueError("試行または更新番号が古いため、状態を再取得してください。")
        self._live(row)
        if self.ledger.awaiting_children(row) or options.get("target") == "workflow:children":
            raise OnHold("失敗したWFの未終了の子ジョブを先に確認してください。")
        old = self.attempt(job, attempt)
        if has_unresolved_effects(self.ledger, job) or (
            row["state"] == "unknown" and action != "reconcile"
        ):
            raise OnHold("処理結果の照合が必要です。")
        self.db.execute("SAVEPOINT transition_job")
        try:
            state = self._apply(row, old, action, actor=actor, **options)
            result = self.record(
                job,
                None,
                action,
                state,
                actor=actor,
                note=options.get("evidence") if action == "reconcile" else None,
            )
            if action == "reconcile":
                reconcile_job_call(
                    self.ledger, job, attempt, actor, options["outcome"], options["evidence"]
                )
            self.db.execute(
                "INSERT INTO job_commands VALUES (?,?,?,?,?)", (*key, digest, json.dumps(result))
            )
        except BaseException:
            self.db.execute("ROLLBACK TO transition_job")
            raise
        finally:
            self.db.execute("RELEASE transition_job")
        return result

    def _apply(
        self,
        row,
        old,
        action,
        *,
        actor,
        resolvers=None,
        reason=None,
        target=None,
        required=True,
        outcome=None,
        request_id=None,
        checkpoint=None,
        remaining_ms=None,
        counters=None,
        refs=None,
        agent=None,
        stopped=False,
        evidence=None,
        workflow_retry=False,
    ):
        job, number, state = row["id"], old["attempt"], old["state"]
        if action in ("retry", "resume"):
            from .intake import gate

            gate(self.ledger)
        if action == "retry":
            if (
                not workflow_retry
                and self.db.execute("SELECT 1 FROM workflow_runs WHERE job=?", (job,)).fetchone()
            ):
                raise OnHold("親Python WFは workflow run --retry で条件を照合してください")
            return self._retry(row, old, refs, agent)
        if state in FINAL:
            raise ValueError("終了済みの試行です。")
        if action == "reconcile":
            if (
                state != "unknown"
                or not evidence
                or not evidence.strip()
                or outcome not in ("failed", "cancelled", "succeeded")
                or self.ledger.workflow_owner(job)
                or self.ledger.has_open_children(job)
            ):
                raise ValueError("結果不明の手動ジョブ、確認結果、根拠を指定してください。")
            self.db.execute(
                "UPDATE attempts SET stop_requested=0 WHERE job=? AND attempt=?", (job, number)
            )
            return "approval" if outcome == "succeeded" else outcome
        if action == "cancel":
            return self._cancel_tree(job, stopped, actor)
        if action == "suspend":
            if state == "suspended" or (state == "running" and not stopped):
                raise ValueError("安全に停止した工程の境界で一時停止してください。")
            self._checkpoint(old, checkpoint, remaining_ms, counters)
            return "suspended"
        if action == "reassign_wait":
            self._owners(job, number, reason, target, resolvers)
            return state
        if action == "resume":
            self._check_owners(job, number)
            if state != "suspended":
                raise ValueError("明示停止中の試行を指定してください。")
            self.versions.check(job, number)
            return "waiting" if self.ledger.reasons(job, number) else "pending"
        if action == "wait":
            if (
                state == "suspended"
                or reason not in REASONS
                or not target
                or type(required) is not bool
            ):
                raise ValueError("待機理由と相手を確認してください。")
            if required and isinstance(target, str) and target.startswith("job:"):
                dependency = int(target[4:])
                other = self.ledger._job(dependency)
                if (
                    target != f"job:{dependency}"
                    or other["project"] != row["project"]
                    or (reason == "child" and other["parent"] != job)
                ):
                    raise ValueError("待機先を確認してください。")
                if dependency in self.blocked_by(job)[0]:
                    raise OnHold("必須待機が循環します。")
            if reason == "approval" and target == "workflow":
                raise ValueError("成果決裁待ちは実行コアが設定します。")
            self._checkpoint(old, checkpoint, remaining_ms, counters)
            self.db.execute(
                """INSERT INTO waits(job,attempt,reason,target,required,started_at)
                   VALUES (?,?,?,?,?,?)""",
                (job, number, reason, target, required, now()),
            )
            if resolvers is not None:
                self._owners(job, number, reason, target, resolvers)
            return "waiting" if required else state
        if action == "resolve":
            if (
                reason == "dependency"
                and str(target).startswith("transfer:")
                and self.db.execute(
                    "SELECT 1 FROM external_work WHERE request=? AND transfer='waiting'",
                    (target[9:],),
                ).fetchone()
            ):
                raise OnHold("転送結果を照合してください。")
            if (
                reason == "resource"
                and self.db.execute(
                    "SELECT 1 FROM reservations WHERE job=? AND attempt=? AND id=? AND state='waiting'",
                    (job, number, target),
                ).fetchone()
            ):
                raise OnHold("未確保の資源があります。")
            if request_id != old["request_id"] or outcome not in ("met", "impossible"):
                raise ValueError("依頼 ID または解消結果を確認してください。")
            if reason == "approval" and target == "workflow":
                raise ValueError("ワークフローの採否は workflow decide を使ってください。")
            wait = self.db.execute(
                """UPDATE waits SET resolved_at=?,outcome=? WHERE job=? AND attempt=? AND reason=?
                   AND target=? AND resolved_at IS NULL RETURNING required""",
                (now(), outcome, job, number, reason, target),
            ).fetchone()
            if not wait:
                raise ValueError("未解決の待機条件がありません。")
            if wait[0] and outcome == "impossible":
                return "failed"
            if state == "waiting" and not self.ledger.reasons(job, number):
                return "pending"
            return state
        raise ValueError("不明なジョブ操作です。")

    def _cancel_tree(self, root, stopped, actor):
        # A confirmation about the parent never covers its children.
        tree = self.ledger.rows(
            """WITH RECURSIVE tree(id,n,depth) AS (
          SELECT id,current_attempt,0 FROM jobs WHERE id=?
          UNION ALL SELECT j.id,j.current_attempt,t.depth+1 FROM jobs j JOIN tree t
          ON j.parent=t.id AND j.parent_attempt=t.n
          WHERE j.state NOT IN ('completed','failed','cancelled'))
          SELECT * FROM tree ORDER BY depth DESC""",
            root,
        )
        for item in tree:
            job, n = item["id"], item["n"]
            if self.ledger.awaiting_children(self.ledger._job(job)):
                raise OnHold("失敗したWFの子ジョブを先に確認してください。")
            prior = self.attempt(job, n)["state"]
            if (
                self.ledger.has_open_children(job)
                or has_unresolved_effects(self.ledger, job)
                or prior == "unknown"
                or (prior == "running" and not (job == root and stopped))
            ):
                self.db.execute(
                    "UPDATE attempts SET stop_requested=1 WHERE job=? AND attempt=?", (job, n)
                )
                state = "unknown"
            else:
                self.db.execute(
                    "UPDATE reservations SET state='cancelled' WHERE job=? AND attempt=? AND state='waiting'",
                    (job, n),
                )
                state = "cancelled"
            if job == root:
                return state
            self.record(job, None, "cancel", state, actor=actor)

    def _checkpoint(self, old, position, remaining, counters):
        if remaining is not None and (
            type(remaining) is not int
            or remaining < 0
            or (old["remaining_ms"] is not None and remaining > old["remaining_ms"])
        ):
            raise ValueError("残り時間を増やすことはできません。")
        used = json.loads(old["counters"])
        for key, value in (counters or {}).items():
            if type(value) is not int or value < used.get(key, 0):
                raise ValueError("消費回数を減らすことはできません。")
            used[key] = value
        self.db.execute(
            """UPDATE attempts SET checkpoint=coalesce(?,checkpoint),
               remaining_ms=coalesce(?,remaining_ms), counters=? WHERE job=? AND attempt=?""",
            (position, remaining, json.dumps(used), old["job"], old["attempt"]),
        )

    def _retry(self, row, old, refs, agent):
        job, number = row["id"], old["attempt"]
        if old["state"] not in (*FINAL, "suspended") or self.ledger.has_open_children(job):
            raise OnHold("前試行とその子の停止を確認してください。")
        if self.db.execute(
            "SELECT 1 FROM acp_runs a JOIN job_sessions s ON a.session=s.session "
            "WHERE s.job=? AND a.stop_reason IS NULL",
            (job,),
        ).fetchone():
            raise OnHold("外部処理の停止を確認してください。")
        if self.db.execute(
            "SELECT 1 FROM reservations WHERE job=? AND state='held'", (job,)
        ).fetchone():
            raise OnHold("前試行の資源返却が必要です。")
        self.db.execute(
            "UPDATE reservations SET state='cancelled' WHERE job=? AND state='waiting'", (job,)
        )
        agent = agent or old["agent"]
        if agent not in self.ledger.org.agents:
            raise ValueError("未登録の担当者です。")
        if refs is None:
            refs = [VersionRef(**r) for r in self.versions.get_snapshot(job, number)["refs"]]
        new = number + 1
        self.db.execute(
            """INSERT INTO attempts(job,attempt,request_id,agent,state,remaining_ms,
               call_path,counters,created_at) VALUES (?,?,?,?,'pending',?,?,?,?)""",
            (
                job,
                new,
                f"job-{job}-{new}",
                agent,
                old["remaining_ms"],
                old["call_path"],
                old["counters"],
                now(),
            ),
        )
        from .planning import OrganizationManager

        manager = OrganizationManager(self.ledger, None)
        for link in self.ledger.rows(
            """SELECT analysis,version,task FROM task_links
            WHERE relation='used' AND kind='job' AND object_id=? AND revision=?""",
            str(job),
            str(number),
        ):
            ref = TaskRef(link["analysis"], link["version"], link["task"])
            if not manager.confirmation(ref):
                raise OnHold("タスクの確認が取り消されています。")
            manager.link(ref, "used", VersionRef("job", str(job), str(new)))
        self.versions.capture_snapshot(job, new, refs)
        self.versions.check(job, new)
        if old["state"] == "suspended":
            self.record(job, None, "superseded", "cancelled", actor=old["agent"])
        policy = self.db.execute("SELECT policy FROM policies WHERE job=?", (job,)).fetchone()
        if policy:
            rule = json.loads(policy[0])
            owner = self.ledger.workflow_owner(job)
            if rule["rule"] == "single":
                rule.pop("grant", None)
                rule["voters"] = {owner["approver"]: owner["approver_agent"]}
                self.db.execute("UPDATE policies SET policy=? WHERE job=?", (json.dumps(rule), job))
        self.db.execute("UPDATE jobs SET current_attempt=? WHERE id=?", (new, job))
        self.db.execute(
            """UPDATE approvals SET state='superseded' WHERE job=? AND attempt=?
                           AND state IN ('pending','approved')""",
            (job, number),
        )
        return "pending"
