"""Versioned activation and durable coordination of external work."""

import json

from . import hosts
from .deployment import Deployment
from .execution import OnHold
from .ledger import now
from .mediation import require
from .resources import ResourceManager


class DeploymentManager:
    def __init__(self, ledger, check=None):
        self.ledger = ledger
        self.db = ledger.db
        self.check = check

    def latest(self, name):
        return self.db.execute(
            "SELECT * FROM deployment_history WHERE name=? ORDER BY generation DESC LIMIT 1",
            (name,),
        ).fetchone()

    def current(self, target):
        from .changes import verify_releases

        verify_releases(self.ledger, target)
        last = self.latest(target.name)
        if self.ledger.org.home:
            selected = self.db.execute(
                "SELECT * FROM managed_targets WHERE name=?", (target.name,)
            ).fetchone()
            if (
                not selected
                or selected["config"] != self.ledger.org.root.name
                or selected["revision"] != target.summary()["revision"]
            ):
                raise OnHold("この構成の配置試験と適用が必要です。")
        if not last and not target.remote:
            return 0
        revision = target.summary()["revision"]
        if (
            not last
            or revision != last["revision"]
            or self.db.execute(
                "SELECT 1 FROM invalid_versions WHERE kind='deployment' AND object_id=? AND version=?",
                (target.name, revision),
            ).fetchone()
        ):
            raise OnHold("配置を再検査し、有効化してください。")
        return last["generation"]

    def activate(self, name, revision, expected, actor, evidence, *, restore=None):
        target = Deployment.load(self.ledger.org, name)
        if target.remote:
            hosts.inspect(target.remote)
        return self._activate_checked(target, revision, expected, actor, evidence, restore=restore)

    def _activate_checked(
        self, target, revision, expected, actor, evidence, *, restore=None, retain=False
    ):
        name = target.name
        last = self.latest(name)
        if (
            not evidence.strip()
            or not actor
            or (last["generation"] if last else 0) != expected
            or revision != target.summary()["revision"]
            or self.db.execute(
                "SELECT 1 FROM invalid_versions WHERE kind='deployment' AND object_id=? AND version=?",
                (name, revision),
            ).fetchone()
        ):
            raise OnHold("配置の世代・構成版または検査根拠が一致しません。")
        if (
            restore is not None
            and not self.db.execute(
                "SELECT 1 FROM deployment_history WHERE name=? AND generation=? AND revision=?",
                (name, restore, revision),
            ).fetchone()
        ):
            raise OnHold("復元対象を確認できません。")
        require(
            self.check,
            actor,
            "restore" if restore is not None else "activate",
            (name, expected, revision),
        )
        if retain and last and last["revision"] == revision:
            return expected
        self.db.execute(
            "INSERT INTO deployment_history VALUES (?,?,?,?,?,?)",
            (name, expected + 1, revision, actor, evidence, now()),
        )
        return expected + 1

    def attest(self, name, generation, feature, model, series, passed, evidence):
        if (
            not feature
            or type(passed) is not bool
            or not evidence.strip()
            or (not model and not series)
            or model == "auto"
        ):
            raise ValueError("実モデルまたは確認した系列、試験結果と根拠が必要です。")
        target = Deployment.load(self.ledger.org, name)
        if target.model not in (None, "auto", model):
            raise OnHold("指定モデルと試験対象が一致しません。")
        if self.current(target) != generation or not generation:
            raise OnHold("試験対象の配置世代が異なります。")
        self.db.execute(
            "INSERT INTO capability_tests(name,generation,feature,model,series,passed,evidence,at) VALUES (?,?,?,?,?,?,?,?)",
            (name, generation, feature, model, series, passed, evidence, now()),
        )

    def select(self, agent, name, features, *, model=None, series=None):
        target = Deployment.load(self.ledger.org, name)
        generation = self.current(target)
        if agent != target.agent:
            raise OnHold("担当者と配置が一致しません。")
        if features and target.model not in (None, "auto", model):
            raise OnHold("指定モデルと能力確認の対象が一致しません。")
        for feature in features:
            row = self.db.execute(
                """SELECT passed FROM capability_tests WHERE name=? AND generation=? AND feature=?
                AND model IS ? AND (model IS NOT NULL OR series=?) ORDER BY id DESC LIMIT 1""",
                (name, generation, feature, model, series),
            ).fetchone()
            if not row or not row[0]:
                raise OnHold("必要な能力をこの構成で確認できません。")
        return target


class RuntimeManager(DeploymentManager):
    def reserve(self, request, job, attempt, name, generation, reservation, features, recovery):
        """Commit before any send. An interrupted send must be reconciled, never replayed."""
        from .intake import gate

        gate(self.ledger)
        resources = ResourceManager(self.ledger)
        slot = resources._get(reservation)
        row = self.ledger._job(job)
        current = resources.jobs.attempt(job, attempt)
        target = Deployment.load(self.ledger.org, name)
        if (
            not request
            or not recovery.strip()
            or not set(features) <= {"observe", "stop", "reconcile"}
            or not generation
            or (slot["job"], slot["attempt"], slot["state"]) != (job, attempt, "held")
            or row["current_attempt"] != attempt
            or row["state"] not in ("pending", "running")
            or self.current(target) != generation
            or target.agent != current["agent"]
            or self.db.execute(
                "SELECT 1 FROM external_work WHERE request=? OR reservation=?",
                (request, reservation),
            ).fetchone()
        ):
            raise OnHold("同じ処理を再送できないか、配置・資源・試行が一致しません。")
        resources.jobs.versions.check(job, attempt)
        require(self.check, current["agent"], "send", (job, attempt, name, generation, request))
        self.db.execute(
            "INSERT INTO external_work VALUES (?,?,?,?,?,?,?,?,'reserved',NULL,NULL)",
            (
                request,
                job,
                attempt,
                name,
                generation,
                reservation,
                json.dumps(sorted(features)),
                recovery,
            ),
        )

    def handoff(self, request, owner, actor, evidence):
        row = self.db.execute("SELECT * FROM external_work WHERE request=?", (request,)).fetchone()
        if (
            not row
            or row["state"] in ("finished", "stopped")
            or not evidence.strip()
            or owner not in self.ledger.org.agents
        ):
            raise ValueError("外部処理・引継ぎ責任者・根拠を確認してください。")
        require(self.check, actor, "handoff_external", (request, row["job"], row["attempt"], owner))
        self.db.execute(
            "INSERT INTO handoffs VALUES(NULL,?,?,?,?,?)", (request, owner, actor, evidence, now())
        )

    def observe(self, request, actor, state, evidence, *, manual=False, manifest=None):
        row = self.db.execute("SELECT * FROM external_work WHERE request=?", (request,)).fetchone()
        if not row or not actor or not evidence.strip():
            raise ValueError("依頼、操作者と根拠が必要です。")
        before = row["state"]
        allowed = {
            "reserved": {"running", "unknown", "finished", "stopped"},
            "running": {"unknown", "stopping", "finished", "stopped"},
            "stopping": {"unknown", "finished", "stopped"},
            "unknown": {"running", "stopped", "finished"},
        }
        if state == "finished" and not manifest:
            raise ValueError("計算終了時に転送対象の版を固定してください。")
        if state not in allowed.get(before, set()):
            raise ValueError("処理状態が一致しません。")
        operation = (
            "stop" if state == "stopping" else "reconcile" if before == "unknown" else "observe"
        )
        if not manual and state != "unknown" and operation not in json.loads(row["features"]):
            raise OnHold("記録された手動復旧手段を確認してください。")
        require(self.check, actor, "manual" if manual else operation, (request, before, state))
        self.db.execute(
            "UPDATE external_work SET state=?,transfer=?,manifest=? WHERE request=?",
            (state, "waiting" if state == "finished" else None, manifest, request),
        )
        self.db.execute(
            "INSERT INTO external_observations(request,actor,state,evidence,at) VALUES (?,?,?,?,?)",
            (request, actor, state, evidence, now()),
        )
        job, attempt = row["job"], row["attempt"]
        if state == "finished":
            self.db.execute(
                """INSERT INTO waits(job,attempt,reason,target,required,started_at)
                VALUES (?,?,'dependency',?,1,?)""",
                (job, attempt, "transfer:" + request, now()),
            )
        status = {"unknown": "unknown", "finished": "waiting", "stopped": "cancelled"}.get(
            state, "running"
        )
        self.ledger._record(job, None, "external_" + state, status, actor=actor)
        if state in ("finished", "stopped"):
            ResourceManager(self.ledger).release_resources(
                row["reservation"],
                job=row["job"],
                attempt=row["attempt"],
                stopped=True,
                evidence=evidence,
            )

    def transfer(self, request, actor, expected, received):
        row = self.db.execute("SELECT * FROM external_work WHERE request=?", (request,)).fetchone()
        if (
            not row
            or row["state"] != "finished"
            or row["transfer"] != "waiting"
            or not expected
            or row["manifest"] != expected
        ):
            raise ValueError("転送待ちの成果物ではありません。")
        require(self.check, actor, "transfer", (request, expected))
        job, attempt = row["job"], row["attempt"]
        current = self.ledger._job(job)
        if (
            current["current_attempt"] != attempt
            or current["state"] not in ("waiting", "suspended")
            or not self.db.execute(
                """SELECT 1 FROM waits WHERE job=? AND attempt=? AND reason='dependency'
                    AND target=? AND resolved_at IS NULL""",
                (job, attempt, "transfer:" + request),
            ).fetchone()
        ):
            self.db.execute(
                "INSERT INTO external_observations(request,actor,state,evidence,at) VALUES (?,?,?,?,?)",
                (request, actor, "late_transfer", json.dumps([expected, received]), now()),
            )
            self.db.execute(
                "UPDATE external_work SET transfer='quarantined' WHERE request=?", (request,)
            )
            return False
        if received == expected:
            self.db.execute(
                """UPDATE waits SET resolved_at=?,outcome='met' WHERE job=? AND attempt=? AND reason='dependency' AND target=? AND resolved_at IS NULL""",
                (now(), row["job"], row["attempt"], "transfer:" + request),
            )
            status = "waiting" if self.ledger.reasons(row["job"], row["attempt"]) else "pending"
            if current["state"] == "suspended":
                status = "suspended"
            self.ledger._record(job, None, "transferred", status, actor=actor)
            self.db.execute(
                "UPDATE external_work SET transfer='received' WHERE request=?", (request,)
            )
        self.db.execute(
            "INSERT INTO external_observations(request,actor,state,evidence,at) VALUES (?,?,?,?,?)",
            (
                request,
                actor,
                "received" if received == expected else "mismatch",
                json.dumps([expected, received]),
                now(),
            ),
        )
        return received == expected
