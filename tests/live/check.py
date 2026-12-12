"""Manual acceptance test. Only 'collect --live' can start ACP clients."""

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


def check_setup(root, expected):
    org = Organization.load(root)
    require(org.root == root and org.secretary == "secretary", "組織または秘書が異なります")
    team = Team.load(org, PROJECT)
    require(team.members == {p: p for p in PLAYERS}, "チーム構成が異なります")
    require(team.proposers == ["secretary"] and team.approver == "secretary", "起案・決裁権")
    for p in PLAYERS:
        dep = Deployment.load(org, p)
        require(dep.agent == p and dep.runtime == "local", f"{p}: 配置が異なります")
        require(set(dep.skills) == {"card-report"} and not dep.environment, f"{p}: スキル・環境")
        require(dep.command == command(expected), f"{p}: 指定した起動コマンドと異なります")
    with connect(org) as db:
        require(any(x["id"] == PROJECT for x in db.projects()), "案件がありません")
    require(org.workspace(PROJECT).is_dir(), "ワークスペースがありません")
    print("PASS 1  secretary / cards / A, B, C / card-report", flush=True)
    return org


def collect(org):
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
        run_workflow(org, "collect", PROJECT, PROJECT, "自分のカードを報告してください")
    )
    print(f"PASS 2  parent={result['job']}  awaiting secretary review")
    print(result["response"])


def verify(org):
    work = org.workspace(PROJECT)
    reports = json.loads((work / "reports.json").read_text(encoding="utf-8-sig"))
    with connect(org) as db:
        rows = [r for r in db.jobs(PROJECT) if db.workflow_owner(r["id"])]
        sessions = db.sessions(PROJECT)
        require(
            len(rows) == 4 and all(r["state"] == "completed" for r in rows),
            "親子4件の完了を確認してください",
        )
        require(all(s["closed_at"] for s in sessions), "未終了セッション")
        parent = db.show_job(rows[0]["id"])
        workflow = parent.get("workflow", {})
        require(
            parent["parent"] is None
            and workflow.get("workflow") == "collect"
            and workflow.get("team") == PROJECT
            and workflow.get("proposer") == "secretary",
            "起案の不一致",
        )
        calls = [s for s in sessions if s["deployment"]]
        require(
            len(calls) == 3 and len({c["external_id"] for c in calls}) == 3,
            "ACPセッション数の不一致",
        )
        require([c["job"] for c in calls] == parent["children"], "親子関係の不一致")
        hands = {}
        for p, call, response in zip(PLAYERS, calls, reports, strict=True):
            job = db.show_job(call["job"])
            require(
                call["revision"] == Deployment.load(org, p).summary()["revision"],
                f"{p}: 実行時の配置・指示・共有スキルと異なります",
            )
            require(
                call["agent"] == call["deployment"] == p
                and call["stop_reason"] == "end_turn"
                and call["external_id"],
                f"{p}: 担当者または終了理由の不一致",
            )
            require(
                any(
                    e["kind"] == "acp" and e["note"] == "agent_message_chunk" for e in job["events"]
                ),
                f"{p}: 応答通知なし",
            )
            require(
                not any(
                    e["kind"] == "acp"
                    and e["note"] in ("tool_call", "tool_call_update", "permission_cancelled")
                    for e in job["events"]
                ),
                f"{p}: ツール使用の通知あり",
            )
            task = json.loads(job["title"])
            card = task["あなたのカード"]
            require(
                task["宛先"] == p
                and type(card) is int
                and type(response["value"]) is int
                and response == {"player": p, "value": card, "job": job["id"]},
                f"{p}: 配札と報告が異なります",
            )
            hands[p] = card
        for row in rows:
            votes = db.show_job(row["id"])["votes"]
            require(
                len(votes) == 1 and votes[0]["role"] == "secretary" and votes[0]["accepted"] == 1,
                f"job {row['id']}: 秘書の採用記録なし",
            )
    print("PASS 2  three separate ACP reports")
    selection = json.loads((work / "selection.json").read_text(encoding="utf-8-sig"))
    expected = sorted(hands, key=hands.get, reverse=True)[:2]
    require(selection == {"selected": expected}, "選抜結果が配札と異なります")
    stats = report(org, project=PROJECT)
    require(stats["turn_count"] == 3, "依頼数超過")
    print(f"PASS 3  selected={expected}  jobs=4  ACP=3")
    print(json.dumps({key: stats[key] for key in ("tokens", "turns_with_tokens", "session_costs")}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["setup", "collect", "verify"])
    parser.add_argument("name", help="directory name under tests/live/runs")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--command", nargs=argparse.REMAINDER, required=True)
    args = parser.parse_args()
    if not args.command or (args.stage == "collect") != args.live:
        parser.error(
            "--command で確認済みの起動コマンドを指定し、collect のときだけ --live を付けてください"
        )
    root = HERE / "runs" / validate_id(args.name)
    try:
        org = check_setup(root, args.command)
        if args.stage == "collect":
            collect(org)
        elif args.stage == "verify":
            verify(org)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"FAIL {args.stage}: {exc}\n")


if __name__ == "__main__":
    main()
