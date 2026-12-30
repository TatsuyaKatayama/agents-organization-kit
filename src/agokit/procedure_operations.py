"""Built-in operations for authorized service requests."""

import json

from . import directory, dispatch, workflow_gate
from .designs import ProjectRoute
from .execution import OnHold
from .ledger import connect, read_only
from .library import field, require
from .library_adapters import budget_operations, collect_turn, evidence, submission_hint
from .procedures import CUSTOM
from .run_store import digest, encode
from .workflows import run_workflow


def build(org, project, team, subject, name, data, options, authorize, workflow, workflow_status):
    actor, role = subject["actor"], subject["role"]
    rule = team.requests[name]

    def route_args(who):
        task = rule.get("tasks", {}).get(who)
        return {"task_id": task, "check": options.get("check")} if task else {}

    def check(op, params):
        require(authorize(actor, op, params), "revoked")

    with read_only(org) as db:
        for who in subject["targets"]:
            task = route_args(who).get("task_id")
            selected = ProjectRoute.current(db, project, task, options.get("check"))
            if selected:
                selected.resolve(db, who, team.members[who])

    async def request(
        who, operation, params, key, format_hint="回答本文のみ", *, prompt_data=None, files=None
    ):
        require(
            who in subject["targets"] and who in subject["routes"].get(operation, ()), "revoked"
        )
        check(operation, {"recipient": who, "params": params})
        with read_only(org) as db:
            args = route_args(who)
            route = ProjectRoute.current(db, project, args.get("task_id"), options.get("check"))
        if operation in ("issue", "consult", "review"):
            format_hint += submission_hint(operation, params)
            if "inputs" in params or "outputs" in params:
                prompt_data = {
                    k: v for k, v in params.items() if k not in ("inputs", "outputs", "resubmit")
                }
        prompt = encode(
            {
                "operation": operation,
                "data": params if prompt_data is None else prompt_data,
                "response": format_hint,
            }
        )

        async def send(text, source=None):
            check(operation, {"recipient": who, "params": params})
            reply = await dispatch.ask(
                org,
                team.members[who],
                project,
                text,
                **({"source": source} if source is not None else {}),
                command_id=key if source is None else digest([key, "submit"]),
                contacts=directory.participants(
                    org, team, role, who, "meeting" if name == "meeting" else operation, data
                ),
                route=route,
                route_role=who,
                check=options.get("check"),
            )
            if reply["state"] not in ("approval", "completed") or not reply["response"].strip():
                raise RuntimeError("回答の受領を確認してください")
            if reply["state"] == "approval":
                with connect(org) as db:
                    # Only receive the answer to our own ACP turn. This cannot consume a gate.
                    receipt = db.db.execute(
                        """SELECT 1 FROM acp_turns t JOIN sessions s ON s.id=t.session
                        JOIN acp_runs a ON a.session=s.id WHERE t.job=? AND t.session=? AND s.agent=?
                        AND s.project=? AND a.stop_reason='end_turn' AND s.closed_at IS NOT NULL""",
                        (reply["job"], reply["session"], team.agent(org, who), project),
                    ).fetchone()
                    if (
                        not receipt
                        or db.db.execute(
                            "SELECT 1 FROM approvals WHERE job=? AND state IN ('pending','approved')",
                            (reply["job"],),
                        ).fetchone()
                        or db.workflow_owner(reply["job"])
                        or db._job(reply["job"])["state"] != "approval"
                    ):
                        raise RuntimeError("担当の回答を照合してください")
                    sid = db.open_session(project, actor)["id"]
                    db.attach(reply["job"], sid)
                    db.update_job(reply["job"], sid, "completed", note="回答受領。正式決裁は別工程")
                    db.close_session(sid)
            check(operation, {"recipient": who, "params": params})
            return reply

        try:
            targets = (
                files
                if files is not None
                else params
                if operation in ("issue", "consult", "review")
                else {}
            )
            reply = await collect_turn(org, team.members[who], project, targets, prompt, send)
        except OnHold:
            raise
        except Exception as exc:
            raise RuntimeError("担当への送信結果を照合してください") from exc
        return {
            "job": reply["job"],
            "response": reply["response"].strip(),
            "state": "completed",
            **evidence(reply),
        }

    async def gate_run(contract, text, resume=None):
        check(contract["kind"], contract)
        result = await run_workflow(
            org,
            contract["kind"],
            project,
            team.name,
            encode({"contract": contract, "text": text}),
            role=role,
            resume=resume,
            _builtin=True,
            **route_args(role),
        )
        if resume is not None:
            if result["state"] != "completed":
                raise RuntimeError("ゲート未完了")
            return json.loads(result["response"])
        return {"job": result["job"], "event": result["event"], "contract": contract, "text": text}

    def interact(g, who, action="actions", body="", choice=""):
        return workflow_gate.interact(
            org,
            g["job"],
            who,
            action,
            g["event"],
            body,
            choice,
            agent=team.agent(org, who),
            project=project,
        )

    async def meeting_gate(params, key):
        d = params["data"]
        choices = ["report", "revise", "escalate"]
        policy = {
            "seconds": team.requests["meeting"].get("seconds", 86400),
            "initiator": role,
            "chair": d["chair"],
            "recorder": d["recorder"],
            "members": d["members"],
            "decision_maker": d.get("decision_maker"),
            "topic": d["topic"],
            "materials": d.get("materials", []) + ([d["actuals"]] if d.get("actuals") else []),
            "quorum": len(d["members"]),
            "mode": "chair",
            "routes": {"concluded": choices, "failed": ["escalate"], "expired": ["escalate"]},
            "approval_required": "decision_maker" in d,
            "allow_combined": d["combined"],
        }
        contract = {
            "gate_version": 2,
            "role": d["organizer"],
            "kind": "meeting",
            "policy": policy,
            "options": choices,
        }
        g = await gate_run(contract, d["topic"])
        interact(g, d["organizer"], "open", d["topic"])
        return g

    async def meeting_turn(p, key):
        g, who, stage = p["gate"], p["role"], p["stage"]
        view = interact(g, who)
        require(stage in view["actions"], "attendance_pending")
        hint = {
            "chair_decision": 'JSON {"conclusion":"結論","reason":"理由"}',
            "select": "report, revise, escalate の1語",
            "proposals": "全意見を踏まえ、統合案と根拠を簡潔に。意見の再掲・賛否だけは不可",
            "minutes": "議事録本文",
        }.get(stage, "独立した意見と根拠を簡潔に")
        # The gate retains event IDs, available actions and expiry for validation.
        fields = (
            "topic",
            "materials",
            "required",
            "handoff",
            "opinions",
            "proposals",
            "judgment",
            "minutes",
        )
        data = {k: view[k] for k in fields if view.get(k)}
        if stage == "select":
            data["options"] = view["options"]
        hint += submission_hint(stage, p)
        reply = await request(who, stage, view, key, hint, prompt_data=data, files=p)
        body = reply["response"]
        choice = body if stage == "select" else ""
        try:
            interact(g, who, stage, body, choice)
        except ValueError as exc:
            raise RuntimeError("送信済み回答を照合してください") from exc
        return reply

    async def meeting_finish(p, key):
        g = p["gate"]
        return await gate_run(g["contract"], g["text"], g["job"])

    async def formal_decision(p, key):
        who = p["approver"]
        require(who == team.approver and team.agent(org, who) != actor, "unauthorized")
        contract = {
            "gate_version": 2,
            "kind": "approval",
            "role": who,
            "options": ["approved", "rejected", "returned", "expired"],
            "policy": {"seconds": rule.get("seconds", 86400), "owner_reserved": True},
        }
        g = await gate_run(contract, encode(p))
        interact(g, role, "request", "正式判断依頼")
        reply = await request(
            who,
            "decision",
            p,
            key,
            'JSON {"choice":"approve/revise/reject のいずれか","reason":"理由"}',
        )
        try:
            answer = json.loads(reply["response"])
            choice = {"approve": "approved", "reject": "rejected", "revise": "returned"}[
                answer["choice"]
            ]
            reason = field(answer, "reason")
            interact(g, who, choice, reason)
            record = await gate_run(contract, g["text"], g["job"])
            if record["choice"] != choice:
                raise RuntimeError("決裁不一致")
        except Exception as exc:
            raise RuntimeError("決裁記録を照合してください") from exc
        return {
            **p,
            "actor": who,
            "choice": answer["choice"],
            "reason": reason,
            "evidence": record["id"],
            "job": g["job"],
        }

    async def consult(p, key):
        return await request(p["role"], "consult", p, key)

    async def issue(p, key):
        reply = await request(p["recipient"], "issue", p, key, "指示の履行結果と未実施事項を報告")
        return {
            "ref": key,
            "report": {
                **reply,
                "actor": p["recipient"],
                "instruction": key,
                "ref": str(reply["job"]),
            },
        }

    async def report(p, key):
        return await request(p["recipient"], "report", p, key)

    async def review(p, key):
        reply = await request(
            p["role"],
            "review",
            p,
            key,
            '初回は全指摘を提示。再監査は前回指摘の解消と差分・影響だけを確認し、新たな問題は差し戻す。JSON {"checks":{"各条件":"pass/fail/unknown"},"disposition":{"前回指摘":"処置"}}',
        )
        parsed = json.loads(reply["response"])
        for reserved in ("collection", "session", "initial_session"):
            parsed.pop(reserved, None)
        return {**parsed, **evidence(reply)}

    required = set(CUSTOM.get(name, ()))
    if name == "funded":
        required.update(CUSTOM.get(data["work"]["name"], ()))
    ops = {k: v for k, v in options.get("operations", {}).items() if k in required}
    if options.get("budget"):
        ops.update(budget_operations(org, options["check"], project=project, **options["budget"]))
    require(not (required - ops.keys()), "unconnected: " + ",".join(sorted(required - ops.keys())))
    return {
        **ops,
        "consult": consult,
        "workflow": workflow,
        "workflow_status": workflow_status,
        "issue": issue,
        "report": report,
        "review": review,
        "formal_decision": formal_decision,
        "meeting_gate": meeting_gate,
        "meeting_turn": meeting_turn,
        "meeting_finish": meeting_finish,
    }, route_args
