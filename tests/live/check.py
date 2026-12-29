"""Manual acceptance tests. ACP calls require explicit --live opt-in."""

import argparse
import asyncio
import json
import os
from pathlib import Path

from agokit.deployment import Deployment, command
from agokit.ledger import connect
from agokit.organization import Organization, validate_id
from agokit.usage import report
from agokit.workflows import Team, run_workflow

HERE = Path(__file__).resolve().parent
PROJECT = "cards"
PLAYERS = "ABC"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def check_setup(root, expected, proposer="secretary"):
    org = Organization.load(root)
    require(org.root == root and org.secretary == "secretary", "組織または秘書が異なります")
    team = Team.load(org, PROJECT)
    require(team.members == {p: p for p in PLAYERS}, "チーム構成が異なります")
    require(team.proposers == [proposer] and team.approver == "secretary", "起案・決裁権")
    if proposer == "A":
        require(
            team.coordination.get("consult") == {"A": list(PLAYERS)}
            and team.coordination.get("delegate") == {},
            "相談・委任経路が異なります",
        )
    for p in PLAYERS:
        dep = Deployment.load(org, p)
        require(dep.agent == p and dep.runtime == "local", f"{p}: 配置が異なります")
        require(set(dep.skills) == {"card-report"} and not dep.environment, f"{p}: スキル・環境")
        require(dep.command == command(expected), f"{p}: 指定した起動コマンドと異なります")
    with connect(org) as db:
        require(any(x["id"] == PROJECT for x in db.projects()), "案件がありません")
    require(org.workspace(PROJECT).is_dir(), "ワークスペースがありません")
    print(
        f"PASS setup  proposer={proposer}  approver=secretary / cards / A, B, C / card-report",
        flush=True,
    )
    return org


def collect(org, proposer="secretary"):
    require(not os.environ.get("GITHUB_ACTIONS"), "GitHub Actions では実行できません")
    with connect(org) as db:
        require(
            all(
                r["state"] == "completed" and not db.workflow_owner(r["id"])
                for r in db.jobs(PROJECT)
            )
            and all(s["closed_at"] and not s["deployment"] for s in db.sessions(PROJECT)),
            "未完了の作業、既存のワークフローまたは ACP 依頼があります",
        )
    for name in ("reports.json", "selection.json"):
        require(not (org.workspace(PROJECT) / name).exists(), f"既存の {name} があります")
    # Install only this checked-in workflow. Exclusive creation also prevents accidental reruns.
    with (org.root / "workflows/collect.py").open("xb") as out:
        out.write((HERE / "collect.py").read_bytes())
    (org.workspace(PROJECT) / ".collect-once").touch(exist_ok=False)
    result = asyncio.run(
        run_workflow(
            org, "collect", PROJECT, PROJECT, "上位2名を選抜するための個別報告", role=proposer
        )
    )
    print(f"PASS reports  parent={result['job']}  awaiting secretary review")
    print(result["response"])


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def successful_reads(calls):
    return bool(calls) and all(
        item["kind"] == "read"
        and item["completed"] > 0
        and not any(item[key] for key in ("failed", "unknown", "cancelled"))
        for item in calls
    )


def check_call(org, db, call, player):
    job = db.show_job(call["job"])
    require(
        call["revision"] == Deployment.load(org, player).summary()["revision"],
        f"{player}: 実行時の配置・指示・共有スキルと異なります",
    )
    require(
        call["agent"] == call["deployment"] == player
        and call["stop_reason"] == "end_turn"
        and call["external_id"],
        f"{player}: 担当者または終了理由の不一致",
    )
    kinds = {e["note"] for e in job["events"] if e["kind"] == "acp"}
    require("agent_message_chunk" in kinds, f"{player}: 応答通知なし")
    require("permission_cancelled" not in kinds, f"{player}: 権限要求の取消あり")
    if kinds.intersection({"tool_call", "tool_call_update"}):
        row = db.db.execute("SELECT usage FROM acp_turns WHERE session=?", (call["id"],)).fetchone()
        dep = Deployment.load(org, player)
        require(
            row is not None
            and dep.delivery
            and set(dep.skills) == {"card-report"}
            and successful_reads(json.loads(row[0] or "{}").get("observed_tools")),
            f"{player}: 配布スキル参照用の読取以外、または未確認の操作あり",
        )
    return job


def check_parent(db, row, name, proposer, calls):
    parent = db.show_job(row["id"])
    workflow = parent.get("workflow", {})
    require(
        parent["parent"] is None
        and workflow.get("workflow") == name
        and workflow.get("team") == PROJECT
        and workflow.get("proposer") == proposer,
        f"{name}: 起案の不一致",
    )
    require([c["job"] for c in calls] == parent["children"], "親子関係の不一致")


def check_ranking(work, name, hands):
    expected = sorted(hands, key=hands.get, reverse=True)[:2]
    require(read_json(work / name) == {"selected": expected}, f"{name}: 選抜結果が配札と異なります")
    return expected


def check_resume(org, db, work, hands, initial, call):
    player = min(hands, key=hands.get)
    prior = next(s for s in initial if s["agent"] == player)
    job = check_call(org, db, call, player)
    require(
        call["mode"] in ("load", "resume")
        and call["source"] == prior["id"]
        and call["root"] == prior["id"]
        and call["external_id"] == prior["external_id"],
        "元のセッションを復元していません",
    )
    require(
        job["title"]
        == "あなたの直前のカードを50増やします。変更前と変更後を共有スキルに従って報告してください。",
        "増分以外の情報が渡されています",
    )
    update = read_json(work / "change.json")
    old = hands[player]
    require(
        update == {"player": player, "previous": old, "value": old + 50, "job": call["job"]}
        and type(update["previous"]) is int
        and type(update["value"]) is int,
        "変更報告の旧値または新値が異なります",
    )
    selected = check_ranking(work, "reselection.json", {**hands, player: old + 50})
    require(player == selected[0], "再選抜に変化なし")
    print(f"PASS 5  {player}: {old} -> {old + 50}  mode={call['mode']}  selected={selected}")


def verify(org, proposer="secretary", changed=False):
    work = org.workspace(PROJECT)
    reports = read_json(work / "reports.json")
    order = list(PLAYERS)
    if proposer == "A":
        plan = reports[0].get("consult")
        require(plan in (["B", "C"], ["C", "B"]), "相談順が不正です")
        order = ["A", *plan]
    with connect(org) as db:
        rows = [r for r in db.jobs(PROJECT) if db.workflow_owner(r["id"])]
        sessions = db.sessions(PROJECT)
        require(
            len(rows) == (6 if changed else 4) and all(r["state"] == "completed" for r in rows),
            "親子ジョブの件数と完了を確認してください",
        )
        require(all(s["closed_at"] for s in sessions), "未終了セッション")
        calls = [s for s in sessions if s["deployment"]]
        initial = calls[:3]
        require(
            len(calls) == (4 if changed else 3)
            and len({c["external_id"] for c in initial}) == 3
            and all(c["mode"] == "new" for c in initial),
            "ACP初回セッションの不一致",
        )
        check_parent(db, rows[0], "collect", proposer, initial)
        hands = {}
        for p, call, response in zip(order, initial, reports, strict=True):
            job = check_call(org, db, call, p)
            task = json.loads(job["title"])
            card = task["あなたのカード"]
            expected = {"player": p, "value": card, "job": job["id"]}
            if proposer == p:
                expected["consult"] = order[1:]
            require(
                task["宛先"] == p
                and type(card) is int
                and type(response["value"]) is int
                and response == expected,
                f"{p}: 配札と報告が異なります",
            )
            hands[p] = card
        for row in rows:
            votes = db.show_job(row["id"])["votes"]
            require(
                len(votes) == 1 and votes[0]["role"] == "secretary" and votes[0]["accepted"] == 1,
                f"job {row['id']}: 秘書の採用記録なし",
            )
        selected = check_ranking(work, "selection.json", hands)
        print(f"PASS initial  proposer={proposer}  order={order}  selected={selected}")
        if changed:
            check_parent(db, rows[4], "reconsider", "A", calls[3:])
            check_resume(org, db, work, hands, initial, calls[3])
    stats = report(org, project=PROJECT)
    print(
        json.dumps(
            {
                key: stats[key]
                for key in (
                    "turn_count",
                    "session_count",
                    "tokens",
                    "turns_with_tokens",
                    "session_costs",
                )
            }
        )
    )
    player = min(hands, key=hands.get)
    return {"player": player, "source": next(s["id"] for s in initial if s["agent"] == player)}


def change(org):
    require(not os.environ.get("GITHUB_ACTIONS"), "GitHub Actions では実行できません")
    request = verify(org, "A")
    work = org.workspace(PROJECT)
    for name in ("change.json", "reselection.json", ".change-started", ".change-once"):
        require(not (work / name).exists(), f"既存の {name} があります")
    with (org.root / "workflows/reconsider.py").open("xb") as out:
        out.write((HERE / "reconsider.py").read_bytes())
    with (work / ".change-once").open("x", encoding="utf-8") as out:
        json.dump(request, out)
    result = asyncio.run(
        run_workflow(org, "reconsider", PROJECT, PROJECT, "カード変更後の再選抜", role="A")
    )
    print(f"parent={result['job']}  awaiting secretary review")
    print(result["response"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "stage",
        choices=[
            "setup",
            "collect",
            "verify",
            "bottomup",
            "propose",
            "review",
            "change",
            "verify-change",
        ],
    )
    parser.add_argument("name", help="directory name under tests/live/runs")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--command", nargs=argparse.REMAINDER, required=True)
    args = parser.parse_args()
    if not args.command or (args.stage in ("collect", "propose", "change")) != args.live:
        parser.error(
            "--command で起動コマンドを指定し、collect・propose・change のときだけ --live を付けてください"
        )
    root = HERE / "runs" / validate_id(args.name)
    try:
        proposer = "secretary" if args.stage in ("setup", "collect", "verify") else "A"
        org = check_setup(root, args.command, proposer)
        if args.stage in ("collect", "propose"):
            collect(org, proposer)
        elif args.stage == "change":
            change(org)
        elif args.stage in ("verify", "review", "verify-change"):
            verify(org, proposer, changed=args.stage == "verify-change")
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        parser.exit(1, f"FAIL {args.stage}: {exc}\n")


if __name__ == "__main__":
    main()
