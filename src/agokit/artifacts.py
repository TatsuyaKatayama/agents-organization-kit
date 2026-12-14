"""Attempt-local outputs and versioned acceptance by destination and purpose."""

import hashlib
import json
from pathlib import PurePosixPath

from .execution import Access, OnHold
from .jobs import JobManager
from .ledger import now
from .organization import validate_id


class WorkspaceManager:
    def __init__(self, ledger):
        self.ledger = ledger

    def resolve_workspace(self, job, attempt, *, create=False):
        row = self.ledger._job(job)
        owner = JobManager(self.ledger).attempt(job, attempt)["agent"]
        if create and row["current_attempt"] != attempt:
            raise ValueError("旧試行には書き込めません。")
        root = self.ledger.org.workspace(row["project"])
        path = root
        for part in (".outputs", str(job), str(attempt), validate_id(owner)):
            path = path / part
            if path.is_symlink() or path.resolve() != path:
                raise ValueError("作業領域のリンクは使用できません。")
            if create:
                path.mkdir(exist_ok=True)
        return path

    def manifest(self, job, attempt, files):
        root = self.resolve_workspace(job, attempt)
        result = {}
        for name in files:
            path = PurePosixPath(name)
            if (
                not path.parts
                or path.is_absolute()
                or ".." in path.parts
                or ":" in name
                or "\\" in name
                or str(path) != name
            ):
                raise ValueError("成果物には正規の相対パスが必要です。")
            source = root / name
            if source.resolve() != source or not source.is_file() or source.stat().st_nlink != 1:
                raise ValueError("成果物がないかリンクされています。")
            with source.open("rb") as stream:
                result[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        if not result:
            raise ValueError("空の成果物です。")
        return json.dumps(result, sort_keys=True)


class ArtifactManager:
    """The core supplies a live access check for actor, operation and exact scope."""

    def __init__(self, ledger, check):
        self.ledger = ledger
        self.db = ledger.db
        self.jobs = JobManager(ledger)
        self.workspace = WorkspaceManager(ledger)
        self.check = check

    def _require(self, actor, operation, scope):
        verdict = self.check(actor, operation, scope)
        if verdict is Access.HOLD:
            raise OnHold("利用条件が未確認です。")
        if verdict is not Access.ALLOW:
            raise ValueError("この成果物操作は許可されていません。")

    def register_artifact(self, job, attempt, actor, name, version, files):
        row = self.ledger._job(job)
        trial = self.jobs.attempt(job, attempt)
        if (
            row["current_attempt"] != attempt
            or trial["agent"] != actor
            or trial["state"] not in ("running", "waiting", "completed")
            or trial["stop_requested"]
        ):
            raise ValueError("生成試行・担当者・状態が一致しません。")
        validate_id(name)
        validate_id(version)
        self._require(actor, "register", (row["project"], job, attempt, name, version))
        self.jobs.versions.check(job, attempt)
        manifest = self.workspace.manifest(job, attempt, files)
        key = self.db.execute(
            """INSERT INTO artifacts(name,version,project,job,attempt,author,manifest,created_at)
            VALUES (?,?,?,?,?,?,?,?)""",
            (name, version, row["project"], job, attempt, actor, manifest, now()),
        ).lastrowid
        self.ledger._record(job, None, "artifact_registered", row["state"], actor=actor)
        return key

    def _candidate(self, key, actor, project, purpose, criteria, operation):
        self._require(actor, operation, (key, project, purpose, criteria))
        item = self.db.execute("SELECT * FROM artifacts WHERE id=?", (key,)).fetchone()
        if not item or not project or not purpose or not criteria:
            raise ValueError("成果物・利用先・用途・基準版が必要です。")
        job, attempt = item["job"], item["attempt"]
        self.jobs.versions.check(job, attempt)
        if self.db.execute(
            """SELECT 1 FROM invalid_versions WHERE
            kind='artifact' AND object_id=? AND version=?""",
            (item["project"] + "/" + item["name"], item["version"]),
        ).fetchone():
            raise ValueError("成果物版が失効しています。")
        if item["manifest"] != self.workspace.manifest(job, attempt, json.loads(item["manifest"])):
            raise ValueError("登録後に成果物が変更されました。")
        return dict(item)

    def record_evaluation(
        self, key, reviewer, project, purpose, criteria, verdict, evidence, conditions=()
    ):
        item = self._candidate(key, reviewer, project, purpose, criteria, "verify")
        if (
            item["author"] == reviewer
            or verdict not in ("pass", "fail", "conditional")
            or not evidence.strip()
        ):
            raise ValueError("独立した検証者と判定根拠が必要です。")
        if (verdict == "conditional") != bool(conditions):
            raise ValueError("条件付き判定の適用条件を確認してください。")
        return self.db.execute(
            """INSERT INTO evaluations(artifact,project,purpose,criteria,reviewer,
            verdict,conditions,evidence,at) VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                key,
                project,
                purpose,
                criteria,
                reviewer,
                verdict,
                json.dumps(conditions),
                evidence,
                now(),
            ),
        ).lastrowid

    def get_artifact(self, key, actor, project, purpose, criteria, *, verify=False):
        item = self._candidate(
            key, actor, project, purpose, criteria, "verify" if verify else "read"
        )
        if not verify:
            result = self.db.execute(
                """SELECT * FROM evaluations WHERE artifact=? AND project=?
                AND purpose=? AND criteria=? ORDER BY id DESC LIMIT 1""",
                (key, project, purpose, criteria),
            ).fetchone()
            if not result:
                raise OnHold("用途別評価が必要です。")
            if result["verdict"] == "fail":
                raise ValueError("用途別評価が不合格です。")
            for condition in json.loads(result["conditions"]):
                self._require(actor, "condition", (key, project, purpose, criteria, condition))
            item["evaluation"] = result["id"]
        item["manifest"] = json.loads(item["manifest"])
        return item

    def accept(self, key, actor, project, purpose, criteria, *, expected):
        item = self.get_artifact(key, actor, project, purpose, criteria)
        job = self.ledger._job(item["job"])
        if job["current_attempt"] != item["attempt"] or job["state"] != "completed":
            raise ValueError("現行の生成試行が完了していません。")
        self._require(actor, "accept", (key, project, purpose, criteria, item["evaluation"]))
        previous = self.db.execute(
            """SELECT max(id) FROM acceptances WHERE project=? AND purpose=?
            AND name=?""",
            (project, purpose, item["name"]),
        ).fetchone()[0]
        if expected != previous:
            raise ValueError("正式参照が更新されています。")
        result = self.db.execute(
            """INSERT INTO acceptances(artifact,evaluation,project,purpose,name,
            actor,previous,at) VALUES (?,?,?,?,?,?,?,?)""",
            (key, item["evaluation"], project, purpose, item["name"], actor, expected, now()),
        ).lastrowid
        self.ledger._record(job["id"], None, "artifact_accepted", "completed", actor=actor)
        return result
