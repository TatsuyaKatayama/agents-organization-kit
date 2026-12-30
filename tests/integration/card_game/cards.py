"""Run the offline exercise and verify the resulting agokit ledger."""

import argparse
import asyncio
import json
from pathlib import Path
from uuid import uuid4

from agokit.coordination import delegate, vote
from agokit.dispatch import ask
from agokit.ledger import connect
from agokit.workflows import run_workflow

from .organization import HERE, PLAYERS, POLICIES, deal, setup


def trace(org, project):
    with connect(org) as db:
        rows = db.rows(
            """
            SELECT j.id,j.parent,j.title,j.state,s.agent,s.external_id,t.session,t.source,t.root,
                   parent.proposer AS caller,flow.workflow,flow.proposer,
                   (SELECT count(*) FROM events a WHERE a.job=j.id AND a.kind='acp'
                      AND a.note='agent_message_chunk') AS messages
            FROM jobs j
            JOIN events e ON e.job=j.id AND e.kind='created'
            JOIN sessions s ON s.id=e.session
            LEFT JOIN workflow_runs flow ON flow.job=j.id
            LEFT JOIN workflow_runs parent ON parent.job=j.parent
            LEFT JOIN acp_turns t ON t.job=j.id
            WHERE j.project=? ORDER BY j.id""",
            project,
        )
        sessions = db.sessions(project)
        for row in rows:
            if row["session"]:
                row["operation"] = json.loads(row["title"])["op"]
            else:
                row["operation"] = row["workflow"] or "tool"
            del row["title"]
        return rows, sessions


def confirm_children(org, job):
    with connect(org) as db:
        children = db.show_job(job)["children"]
    for child in children:
        confirm_children(org, child)
        with connect(org) as db:
            state = db.show_job(child)["state"]
        if state == "approval":
            vote(org, child, "secretary", True, "応答を受領し手順が正常終了")
        elif state != "completed":
            raise ValueError(f"子ジョブ {child} は {state}")


async def execute(org, project, mode):
    # This function never receives the deal or the expected result.
    role = "secretary"
    if mode == "bottomup":
        proposal = await ask(org, "A", project, json.dumps({"op": "propose"}), timeout=10)
        if proposal["state"] != "approval":
            raise ValueError("起案なし")
        offer = json.loads(proposal["response"])
        role = offer["proposer"]
        if role != "A" or offer["proposal"] != "select-two":
            raise ValueError("起案者が一致しません。")
        with connect(org) as db:
            sid = db.open_session(project)["id"]
            db.attach(proposal["job"], sid)
            db.update_job(proposal["job"], sid, "completed", note="選抜案を受領")
            db.close_session(sid)
    root = await run_workflow(org, "select", project, mode, json.dumps({"players": PLAYERS}), role)
    job = root["job"]
    decision = json.loads(root["response"])
    confirm_children(org, job)
    if mode == "delegated":
        delegate(org, job, "secretary", "clerk", "選抜の最終判定を委譲")
    if decision["ballots"]:
        for ballot in decision["ballots"]:
            vote(
                org,
                job,
                ballot["voter"],
                ballot["accept"],
                "ACP推薦: " + ",".join(ballot["recommend"]),
            )
    else:
        vote(org, job, "secretary", True, "選抜結果の提出を確認")
    return job, decision["selected"]


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def audit(org, project, mode, job, selected, cards):
    # Independent test oracle: remove one maximum at a time, breaking ties in ID order.
    pool = dict(zip(PLAYERS, cards, strict=True))
    expected = []
    for _ in range(2):
        best = max(pool, key=pool.get)
        expected.append(best)
        del pool[best]
    require(selected == expected, f"選抜結果 {selected} / 期待値 {expected}")
    rows, sessions = trace(org, project)
    with connect(org) as db:
        root = db.show_job(job)
    require(all(r["state"] == "completed" for r in rows), "未完了ジョブ")
    require(all(s["closed_at"] for s in sessions), "開いたセッションが残っています。")
    require(
        root["workflow"]["proposer"] == ("A" if mode == "bottomup" else "secretary"),
        "起案者の不一致",
    )
    calls = [r for r in rows if r["session"]]
    require(all(r["external_id"] and r["messages"] for r in calls), "ACPの応答記録なし")
    require(len({r["session"] for r in calls}) == len(calls), "内部セッション重複")
    latest = {}
    external_ids = set()
    for turn in calls:
        # The standalone proposal precedes the workflow and has its own conversation.
        key = (turn["parent"] is not None, turn["agent"])
        previous = latest.get(key)
        if previous is None:
            require(
                turn["source"] is None and turn["root"] == turn["session"], "初回の継続元が不正"
            )
            require(turn["external_id"] not in external_ids, "別の会話と外部セッションが重複")
            external_ids.add(turn["external_id"])
        else:
            require(turn["source"] == previous["session"], "直前の担当セッションから未継続")
            require(
                turn["root"] == previous["root"] and turn["external_id"] == previous["external_id"],
                "継続中に会話が切り替わりました",
            )
        latest[key] = turn
    actual = [(r["caller"], r["agent"], r["operation"]) for r in calls]
    route = [("secretary", p, "read") for p in PLAYERS]
    voters = ["secretary"]
    if mode == "bottomup":
        route = [(None, "A", "propose"), *((p, p, "offer") for p in PLAYERS)]
    elif mode == "peer":
        route = [("A", "B", "relay"), ("B", "C", "relay"), ("C", "D", "relay"), ("D", "A", "relay")]
    elif mode == "hierarchy":
        route = [("A", "A", "read"), ("A", "B", "read"), ("C", "C", "read"), ("C", "D", "read")]
    elif mode == "council":
        route.extend(("secretary", p, "ballot") for p in PLAYERS)
        voters = PLAYERS
    elif mode == "procedure":
        require(
            any(r["operation"] == "tool" and r["agent"] == "clerk" for r in rows), "ツール未実行"
        )
    elif mode in ("output", "qualified", "delegated"):
        route.append(("secretary", "clerk", "rank"))
        if mode == "delegated":
            voters = ["clerk"]
            route.append(("secretary", "clerk", "review"))
            require(any(e["kind"] == "delegation" for e in root["events"]), "委譲記録なし")
    require(actual == route, f"経路不一致: {actual}")
    recorded = [v["role"] for v in root["votes"]]
    require(recorded == voters, "決裁者の不一致")
    records = {r["id"]: r for r in rows}
    for r in rows:
        if r["operation"] == "propose":
            continue
        parent = r
        while parent["parent"] is not None:
            parent = records[parent["parent"]]
        require(parent["id"] == job, "親子関係の不一致")
    artifact = json.loads((org.workspace(project) / "selection.json").read_text(encoding="utf-8"))
    require(artifact["selected"] == selected, "成果物の不一致")
    return {
        "team": mode,
        "selected": selected,
        "job": job,
        "jobs": len(rows),
        "acp": len(calls),
        "voters": recorded,
        "proposer": root["workflow"]["proposer"],
        "trace": rows,
    }


def write_report(root, cards, results):
    (root / "report.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    hands = "、".join(f"{p}={n}" for p, n in zip(PLAYERS, cards, strict=True))
    lines = [
        "# カード選抜の検証結果",
        "",
        f"配札は {hands}。同点ならIDの昇順で選抜。",
        "",
        (
            f"{len(results)} 構成で検証に合格。全 {sum(r['jobs'] for r in results)} ジョブ完了、"
            f"ローカルモックへの ACP 依頼は計 {sum(r['acp'] for r in results)} 件。"
        ),
        "",
        "| チーム | 選抜順 | 起案 | 決裁 | 親ジョブ | ジョブ数 | ACP依頼数 |",
        "|---|---|---|---|---:|---:|---:|",
    ]
    for r in results:
        lines.append(
            f"| [{r['team']}](workspaces/{r['team']}/selection.json) "
            f"| {', '.join(r['selected'])} | {r['proposer']} | {', '.join(r['voters'])} "
            f"| {r['job']} | {r['jobs']} | {r['acp']} |"
        )
    lines += ["", "## 台帳に記録された依頼順", "", "各行は依頼元 → 担当者（操作）の順。", ""]
    for r in results:
        calls = [
            f"{t['caller'] or '起案依頼'} → {t['agent']}（{t['operation']}）"
            for t in r["trace"]
            if t["session"] or t["operation"] == "tool"
        ]
        lines.append(f"- **{r['team']}**　" + "、".join(calls))
    lines += ["", "[ジョブとセッションの詳細](report.json)"]
    (root / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


async def exercise(root, cards, modes):
    org = setup(root)
    results = []
    for mode in modes:
        deal(org, mode, cards)
        job, selected = await execute(org, mode, mode)
        result = audit(org, mode, mode, job, selected, cards)
        results.append(result)
        print(
            f"PASS {mode:12} {','.join(selected)}  job={job}  ACP={result['acp']}  "
            f"voters={','.join(result['voters'])}",
            flush=True,
        )
    write_report(root, cards, results)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cards", type=int, nargs=4, default=[4, 9, 2, 7], metavar=("A", "B", "C", "D")
    )
    parser.add_argument("--team", choices=list(POLICIES))
    parser.add_argument("--out", type=Path, default=HERE / "runs" / uuid4().hex[:12])
    options = parser.parse_args()
    print(f"organization: {options.out.resolve()}", flush=True)
    asyncio.run(
        exercise(options.out, options.cards, [options.team] if options.team else list(POLICIES))
    )
