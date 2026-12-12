"""Trusted Python workflows with team-scoped requests, reviews and child jobs."""

import runpy
from dataclasses import dataclass, replace
from pathlib import Path

from .deployment import Deployment, definition
from .dispatch import ask
from .ledger import connect
from .organization import Organization, validate_id


@dataclass(frozen=True)
class Team:
    name: str
    members: dict[str, str]
    proposers: list[str]
    approver: str

    @classmethod
    def load(cls, org, name):
        data = definition(org, "teams", name, {"members", "proposers", "approver"})
        members = data["members"]
        if not isinstance(members, dict) or not members or "secretary" in members:
            raise ValueError("members に役割と配置を指定してください。secretary は予約済みです。")
        for role, target in members.items():
            validate_id(role)
            Deployment.load(org, target, resolve=False)
        roles = {*members, "secretary"}
        proposers = data["proposers"]
        if (
            not isinstance(proposers, list)
            or not proposers
            or any(validate_id(role) not in roles for role in proposers)
        ):
            raise ValueError("起案できる役割を proposers に指定してください。")
        if validate_id(data["approver"]) not in roles:
            raise ValueError("決裁者がチームに存在しません。")
        return cls(name, **data)

    def agent(self, org, role):
        if role == "secretary":
            return org.secretary
        if role not in self.members:
            raise ValueError(f"チームに含まれない役割です: {role}")
        return Deployment.load(org, self.members[role], resolve=False).agent


def workflow_path(org: Organization, name: str) -> Path:
    path = org.root / "workflows" / f"{validate_id(name)}.py"
    if not path.is_file() or not path.resolve().is_relative_to(org.root / "workflows"):
        raise ValueError(f"ワークフローがありません: {name}")
    return path


@dataclass(frozen=True)
class Context:
    org: Organization
    team: Team
    project: str
    role: str
    session: int
    job: int | None
    stack: tuple[str, ...]

    @property
    def workspace(self):
        return self.org.workspace(self.project)

    async def consult(self, role, question, timeout=120):
        if role not in self.team.members:
            raise ValueError(f"依頼先がチームにありません: {role}")
        return await ask(
            self.org,
            self.team.members[role],
            self.project,
            question,
            parent=self.job,
            timeout=timeout,
        )

    async def run(self, name, task, *, role=None):
        if role is None or role == self.role:
            return await _execute(self, name, task)
        agent = self.team.agent(self.org, role)
        with connect(self.org) as db:
            sid = db.open_session(self.project, agent)["id"]
        try:
            return await _execute(replace(self, role=role, session=sid), name, task)
        finally:
            with connect(self.org) as db:
                db.close_session(sid)

    def note(self, text, artifact=None):
        with connect(self.org) as db:
            db.update_job(self.job, self.session, "running", note=text, artifact=artifact)

    def tool(self, name, timeout=120):
        from .environments import run_tool

        if self.role not in self.team.members:
            raise ValueError("業務ツールには配置済みの担当者が必要です。")
        return run_tool(
            self.org, self.team.members[self.role], name, self.project, timeout, self.job
        )

    def review(self, child, accepted, reason):
        """Record a decision by the current role, never by the requested worker."""
        return decide(self.org, child, self.role, accepted, reason, parent=self.job)


def decide(org, job, role, accepted, reason, parent=None):
    if not reason.strip() or not isinstance(accepted, bool):
        raise ValueError("採否と理由が必要です。")
    with connect(org) as db:
        row = db.show_job(job)
        owner = db.workflow_owner(job)
        if owner is None or (parent is not None and row["parent"] != parent):
            raise ValueError("対象ワークフローのジョブではありません。")
        if row["state"] not in ("approval", "unknown") or role != owner["approver"]:
            raise ValueError("承認待ちのジョブと決裁権のある役割を指定してください。")
        sid = db.open_session(row["project"], owner["approver_agent"])["id"]
        db.attach(job, sid)
        result = db.update_job(
            job, sid, "completed" if accepted else "failed", note=reason, decision=True
        )
        db.close_session(sid)
        return result


async def _execute(ctx, name, task):
    if name in ctx.stack or len(ctx.stack) >= 12:
        raise ValueError(f"ワークフローの循環または階層上限: {name}")
    path = workflow_path(ctx.org, name)
    with connect(ctx.org) as db:
        job = db.create_job(f"{name}: {task}", ctx.session, ctx.job)["id"]
        db.db.execute(
            "INSERT INTO workflow_runs VALUES (?,?,?,?,?,?)",
            (
                job,
                name,
                ctx.team.name,
                ctx.role,
                ctx.team.approver,
                ctx.team.agent(ctx.org, ctx.team.approver),
            ),
        )
        db.update_job(job, ctx.session, "running")
    inner = replace(ctx, job=job, stack=(*ctx.stack, name))
    try:
        entry = runpy.run_path(str(path)).get("run")
        if not callable(entry):
            raise TypeError("async def run(ctx, task) を定義してください。")
        result = await entry(inner, task)
        if not isinstance(result, str):
            raise TypeError("ワークフローの戻り値は文字列にしてください。")
    except BaseException as exc:
        with connect(ctx.org) as db:
            state = "unknown" if db.has_open_children(job) else "failed"
            db.update_job(job, ctx.session, state, note=type(exc).__name__)
        if not isinstance(exc, Exception):
            raise
        raise ValueError(f"ジョブ {job} ({name}) の実行エラー: {exc}") from exc
    with connect(ctx.org) as db:
        db.update_job(job, ctx.session, "approval")
    return {"job": job, "state": "approval", "response": result}


async def run_workflow(org, name, project, team, task, role="secretary"):
    group = Team.load(org, team)
    if role not in group.proposers:
        raise ValueError(f"{role} に起案権がありません。")
    with connect(org) as db:
        sid = db.open_session(project, group.agent(org, role))["id"]
    try:
        return await _execute(Context(org, group, project, role, sid, None, ()), name, task)
    finally:
        with connect(org) as db:
            db.close_session(sid)
