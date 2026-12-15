"""Allocate all requested capacities in the caller's SQLite write transaction."""

import json
from collections import Counter
from datetime import UTC, datetime, timedelta

from .execution import OnHold
from .jobs import JobManager
from .ledger import now


class ResourceManager:
    def __init__(self, ledger):
        self.ledger = ledger
        self.db = ledger.db
        self.jobs = JobManager(ledger)

    def budgets(self, check=None):
        from .budgets import BudgetManager

        return BudgetManager(self.ledger, check)

    def set_resource_policy(self, name, capacity):
        if not name or type(capacity) is not int or capacity < 1:
            raise ValueError("資源名と正の容量が必要です。")
        reserved = self.get_resources()["held"].get(name, 0)
        if capacity < reserved:
            raise ValueError("確保済み数量を下回ります。")
        self.db.execute(
            "INSERT INTO capacities VALUES (?,?) ON CONFLICT(name) DO UPDATE SET capacity=excluded.capacity",
            (name, capacity),
        )
        self.allocate()

    def get_resources(self):
        held = Counter()
        overdue = []
        for row in self.db.execute("SELECT * FROM reservations WHERE state='held'"):
            held.update(json.loads(row["needs"]))
            if row["review_at"] <= now():
                overdue.append(row["id"])
        return {
            "limits": dict(self.db.execute("SELECT * FROM capacities")),
            "held": held,
            "overdue": overdue,
        }

    def _get(self, key):
        row = self.db.execute("SELECT * FROM reservations WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("資源要求がありません。")
        return dict(row)

    def reserve_resources(self, job, attempt, token, needs, *, priority=0):
        if not token or not needs or type(priority) is not int or not 0 <= priority <= 100:
            raise ValueError("要求 ID、必要量、優先度を確認してください。")
        from .intake import gate

        gate(self.ledger)
        limits = self.get_resources()["limits"]
        if any(k not in limits or type(v) is not int or v < 1 for k, v in needs.items()):
            raise ValueError("未登録の資源または不正な数量です。")
        data = json.dumps(needs, sort_keys=True)
        prior = self.db.execute(
            "SELECT * FROM reservations WHERE job=? AND attempt=? AND token=?",
            (job, attempt, token),
        ).fetchone()
        if prior:
            if (prior["needs"], prior["priority"]) != (data, priority):
                raise ValueError("要求内容が異なります。")
            return dict(prior)
        row = self.ledger._job(job)
        if row["current_attempt"] != attempt or row["state"] != "pending":
            raise ValueError("未開始の現試行を指定してください。")
        self.jobs.versions.check(job, attempt)
        blocked, remaining = self.jobs.blocked_by(job)
        for name, count in needs.items():
            if remaining[name] < count <= limits[name]:
                holders = [
                    owner
                    for owner, data in self.db.execute(
                        "SELECT job,needs FROM reservations WHERE state='held'"
                    )
                    if owner in blocked and name in json.loads(data)
                ]
                raise OnHold(
                    f"資源待機が循環します。対象 {name}、保持ジョブ {holders}、要求ジョブ {job}。停止確認後に解放してください。"
                )
        key = self.db.execute(
            """INSERT INTO reservations(job,attempt,token,needs,priority,requested_at,state)
            VALUES (?,?,?,?,?,?,'waiting')""",
            (job, attempt, token, data, priority, now()),
        ).lastrowid
        self.jobs.transition(
            job,
            attempt=attempt,
            revision=row["revision"],
            command_id=f"reserve-{key}",
            action="wait",
            actor="core",
            reason="resource",
            target=str(key),
        )
        self.allocate()
        return self._get(key)

    def allocate(self):
        stats = self.get_resources()
        free = Counter(stats["limits"])
        free.subtract(stats["held"])
        blocked = set()
        clock = datetime.now(UTC)
        queue = self.ledger.rows("SELECT * FROM reservations WHERE state='waiting'")

        def rank(row):
            age = (clock - datetime.fromisoformat(row["requested_at"])).total_seconds() // 60
            return (-min(100, row["priority"] + max(0, age)), row["id"])

        for req in sorted(queue, key=rank):
            job, n, key = req["job"], req["attempt"], req["id"]
            row = self.ledger._job(job)
            needs = json.loads(req["needs"])
            if row["current_attempt"] != n or row["state"] in ("failed", "cancelled", "completed"):
                self.db.execute("UPDATE reservations SET state='cancelled' WHERE id=?", (key,))
                continue
            if row["state"] != "waiting" or self.ledger.reasons(job, n) != ["resource"]:
                continue
            impossible = any(v > stats["limits"][k] for k, v in needs.items())
            if not impossible and (
                blocked.intersection(needs) or any(v > free[k] for k, v in needs.items())
            ):
                blocked.update(needs)
                continue
            if self.jobs.versions.get_snapshot(job, n)["expired"]:
                impossible = True
            state = "impossible" if impossible else "held"
            self.db.execute(
                "UPDATE reservations SET state=?,review_at=? WHERE id=?",
                (state, (clock + timedelta(hours=1)).isoformat(), key),
            )
            self.jobs.transition(
                job,
                attempt=n,
                revision=row["revision"],
                command_id=f"allocate-{key}",
                action="resolve",
                actor="core",
                reason="resource",
                target=str(key),
                request_id=self.jobs.attempt(job, n)["request_id"],
                outcome="impossible" if impossible else "met",
            )
            if not impossible:
                free.subtract(needs)

    def release_resources(self, key, *, job, attempt, stopped, evidence):
        row = self._get(key)
        if (job, attempt) != (row["job"], row["attempt"]):
            raise ValueError("確保した試行と一致しません。")
        if self.db.execute(
            "SELECT 1 FROM external_work WHERE reservation=? AND state NOT IN ('finished','stopped')",
            (key,),
        ).fetchone():
            raise ValueError("外部処理の終了を確認してください。")
        if row["state"] == "released":
            return
        if row["state"] != "held" or stopped is not True or not evidence.strip():
            raise ValueError("停止確認と根拠が必要です。")
        self.db.execute(
            "UPDATE reservations SET state='released',evidence=? WHERE id=?", (evidence, key)
        )
        self.allocate()
