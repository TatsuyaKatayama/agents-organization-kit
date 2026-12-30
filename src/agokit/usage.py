"""Track ACP continuations and distinguish per-turn usage from cumulative snapshots."""

import hashlib
import json
from decimal import Decimal

from .continuity import ContinuationError
from .ledger import connect
from .mediation import SessionManager, require
from .runtime import DeploymentManager


def source_info(db, source):
    row = db.db.execute(
        """SELECT s.*,a.deployment,a.revision,a.generation,t.workspace,t.root FROM sessions s
           JOIN acp_runs a ON a.session=s.id LEFT JOIN acp_turns t ON t.session=s.id
           WHERE s.id=?""",
        (source,),
    ).fetchone()
    if not row or not row["closed_at"]:
        raise ContinuationError("invalid_source", "終了した ACP セッションの内部 ID が必要です。")
    return row


def begin(
    db, deployment, project, task, parent, source, handoff, *, check=None, refs=(), route=None
):
    generation = DeploymentManager(db).current(deployment)
    manager = SessionManager(db, check)
    refs = tuple(refs)
    manager.verify(project, deployment.agent, refs)
    root = None
    external = None
    workspace = str(db.org.workspace(project))
    if source is not None:
        old = source_info(db, source)
        if (
            old["agent"] != deployment.agent
            or old["deployment"] != deployment.name
            or old["project"] != project
        ):
            raise ContinuationError("scope_mismatch", "元の案件または担当者と一致しません。")
        protected = manager.sources(old["root"])
        if handoff is None:
            if (
                db.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scoped_sessions'"
                ).fetchone()
                and db.db.execute(
                    "SELECT 1 FROM scoped_sessions WHERE session=?", (source,)
                ).fetchone()
            ):
                raise ContinuationError(
                    "role_restricted",
                    "役割別の案内を含むため、確認済みの要約で引き継いでください。",
                )
            if db.db.execute(
                "SELECT 1 FROM acp_runs WHERE session=? AND stop_reason IN ('character_limit','model_changed')",
                (source,),
            ).fetchone():
                raise ContinuationError(
                    "interrupted",
                    "受信超過またはモデル変更のセッションは再開できません。確認済みの要約で引き継いでください。",
                )
            manager.verify(project, deployment.agent, protected)
            external = old["external_id"]
            root = old["root"]
            if (
                not external
                or not root
                or generation != old["generation"]
                or workspace != old["workspace"]
                or deployment.summary()["revision"] != old["revision"]
            ):
                raise ContinuationError(
                    "incompatible_session",
                    "外部ID・作業場所・構成の版を確認できません。要約による引き継ぎには --handoff を使います。",
                )
            newer = db.db.execute(
                """SELECT s.id FROM acp_turns t JOIN sessions s ON t.session=s.id
                   WHERE t.root=? AND s.id>? AND (s.external_id IS NOT NULL OR s.closed_at IS NULL)
                   ORDER BY s.id DESC LIMIT 1""",
                (root, source),
            ).fetchone()
            if newer:
                raise ContinuationError(
                    "stale_source", f"継続先のセッション {newer[0]} を確認してください。"
                )
        elif not handoff.strip():
            raise ValueError("引き継ぎ要約を指定してください。")
        elif protected:
            if not refs:
                raise ValueError("引継ぎ要約の情報源が必要です。")
            require(
                check,
                deployment.agent,
                "handoff",
                (project, source, hashlib.sha256(handoff.encode()).hexdigest(), refs),
            )
    session, job = db.begin_acp(
        project,
        deployment,
        "ACP" if refs or (source is not None and protected) else task,
        parent,
        route=route,
    )
    db.db.execute("UPDATE acp_runs SET generation=? WHERE session=?", (generation, session))
    mode = "restore" if external else "handoff" if handoff else "new"
    db.db.execute(
        "INSERT INTO acp_turns(session,job,source,root,workspace,mode) VALUES (?,?,?,?,?,?)",
        (session, job, source, root or session, workspace, mode),
    )
    if refs:
        manager.protect(session, refs)
    return session, job, external, mode


def verify_turn(db, session, deployment, check):
    from .intake import gate

    gate(db)
    row = db.db.execute(
        """SELECT t.root,s.project,a.generation FROM acp_turns t
        JOIN sessions s ON s.id=t.session JOIN acp_runs a ON a.session=s.id
        WHERE t.session=? AND s.closed_at IS NULL""",
        (session,),
    ).fetchone()
    if not row or DeploymentManager(db).current(deployment) != row["generation"]:
        raise ValueError("送信前に配置が変更されました。")
    manager = SessionManager(db, check)
    manager.verify(row["project"], deployment.agent, manager.sources(row["root"]))


def save(db, session, mode, usage):
    db.db.execute(
        "UPDATE acp_turns SET mode=?,usage=? WHERE session=?", (mode, json.dumps(usage), session)
    )


def report(org, project=None, agent=None, session=None, *, tools=False, days=None):
    if days is not None and not tools:
        raise ValueError("期間指定には --tools が必要です。")
    with connect(org) as db:
        root = None
        if session is not None:
            found = db.db.execute(
                "SELECT root FROM acp_turns WHERE session=?", (session,)
            ).fetchone()
            if not found:
                raise ValueError("対象の ACP 利用記録がありません。")
            root = found[0]
        if tools:
            from .tool_usage import report as tool_report

            rows = db.rows(
                """SELECT s.agent,s.opened_at,r.deployment,t.usage
                FROM acp_turns t JOIN sessions s ON s.id=t.session JOIN acp_runs r ON r.session=t.session
                WHERE (? IS NULL OR s.project=?) AND (? IS NULL OR s.agent=?)
                AND (? IS NULL OR t.root=?) ORDER BY t.session""",
                project,
                project,
                agent,
                agent,
                root,
                root,
            )
            for row in rows:
                data = json.loads(row.pop("usage") or "{}")
                row.update(calls=data.get("observed_tools"), role=data.get("tool_role"))
            return tool_report(rows, days)
        turns = db.rows(
            """SELECT t.session,t.root,t.job,t.mode,t.usage,s.agent,s.project
               FROM acp_turns t JOIN sessions s ON s.id=t.session
               WHERE (? IS NULL OR project=?) AND (? IS NULL OR agent=?)
               AND (? IS NULL OR root=?) ORDER BY t.session""",
            project,
            project,
            agent,
            agent,
            root,
            root,
        )
    return summarize(turns)


def summarize(turns):
    totals = {}
    credits = []
    characters = []
    snapshots = {}
    reported = 0
    for turn in turns:
        info = json.loads(turn.pop("usage") or "{}")
        info.pop("observed_tools", None)
        info.pop("tool_role", None)
        turn.update(info)
        if "credits" in info:
            credits.append(Decimal(info["credits"]))
        if "characters" in info:
            characters.append(info["characters"])
        if info.get("tokens") is not None:
            reported += 1
            for key, value in info["tokens"].items():
                if value is not None:
                    totals[key] = totals.get(key, 0) + value
        cost = info.get("cost")
        if cost:
            snapshots[turn["root"], cost["currency"]] = Decimal(str(cost["amount"]))
    costs = {}
    for (_, currency), amount in snapshots.items():
        costs[currency] = costs.get(currency, Decimal(0)) + amount
    return {
        "turn_count": len(turns),
        "turns_with_tokens": reported,
        "sessions_with_cost": len({root for root, currency in snapshots}),
        "session_count": len({t["root"] for t in turns}),
        "tokens": totals or None,
        "credits": str(sum(credits)) if credits else None,
        "turns_with_credits": len(credits),
        "characters": {
            key: sum(item.get(key, 0) for item in characters) for key in ("sent", "received")
        }
        if characters
        else None,
        "session_costs": {key: str(value) for key, value in costs.items()} or None,
        "turns": turns,
    }
