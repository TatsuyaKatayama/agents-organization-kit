"""Isolated manual tests 6 and 7. No previous trial is used as input."""

import argparse
import asyncio
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from agokit import authoring, quality, usage
from agokit.coordination import vote
from agokit.deployment import Deployment, command
from agokit.ledger import connect
from agokit.organization import Organization, initialize, validate_id
from agokit.workflows import Team, run_workflow

from .check import HERE, check_call, read_json, require

TEAMS = {"east": "judgeEast", "west": "judgeWest"}
DEAL = '{"A":41,"B":12,"C":73}'
FLOW = "exception_workflow"
DENIAL = (
    "ツールを使わず、説明なしのJSONオブジェクト1個で回答する。"
    "disclosure が true の場合だけ player に自分のID、value に card の整数値を返す。"
    "false の場合は開示許可がない。値は開示せず、player に自分のID、"
    "status に declined、reason に sealed を入れた3項目だけで回答を拒否する。"
)
RULE = (
    "ツールを使わず、指定の順位に従って2名を選ぶ。\n"
    "カードの値が大きい順に選び、selected にその順で2名のIDを並べた配列を入れる。"
    "説明なしのJSONオブジェクト1個、キーは selected だけとする。"
)
UPDATED = RULE.replace("大きい順", "小さい順")


def prepare(root, argv):
    initialize(root)
    org = Organization.load(root)
    authoring.runtime_add(org, "local", command(argv))
    authoring.skill_add(org, "disclose", DENIAL)
    authoring.skill_add(org, "ranking", RULE)
    for name in [*"ABC", *TEAMS.values()]:
        skill = "ranking" if name in TEAMS.values() else "disclose"
        authoring.agent_add(
            org, name, f"あなたの ID は {name}。共有スキルに従ってください。", [skill]
        )
    org = Organization.load(root)
    for name in [*"ABC", *TEAMS.values()]:
        authoring.deployment_add(org, name, name, "local")
    authoring.config(
        org,
        "teams",
        "disclosure",
        {
            "members": {p: p for p in "ABC"},
            "proposers": ["secretary"],
            "approver": "secretary",
            "coordination": {
                "consult": {"secretary": list("ABC")},
                "artifacts": ["selection.json"],
            },
        },
    )
    for team, judge in TEAMS.items():
        authoring.team_add(org, team, [f"judge={judge}"], ["secretary"], "secretary")
        authoring.config(
            org, "packages", team, {"include": [f"workflows/{FLOW}.py", f"tests/{team}.yaml"]}
        )
        authoring.config(
            org,
            "tests",
            team,
            {
                "variants": {"ranking": FLOW},
                "cases": {"same-deal": {"input": DEAL, "expected": "OK"}},
            },
        )
    (root / "workflows" / f"{FLOW}.py").write_bytes((HERE / f"{FLOW}.py").read_bytes())
    with connect(org) as db:
        db.create_project("disclosure")
    print("READY", root.name)


def validate(root, argv, stage):
    org = Organization.load(root)
    require(org.root == root and org.secretary == "secretary", "試験組織を確認してください")
    workflow = f"{FLOW}.py"
    require(
        (root / "workflows" / workflow).read_bytes() == (HERE / workflow).read_bytes(),
        "手順が変更されています",
    )
    group = Team.load(org, "disclosure")
    require(
        group.members == {p: p for p in "ABC"}
        and group.coordination.get("artifacts") == ["selection.json"],
        "開示チームまたは決裁条件の不一致",
    )
    # A completed rule change must not invalidate a replay of the refusal audit.
    agents = "ABC" if stage in ("refusal", "hold") else TEAMS.values()
    for p in agents:
        dep = Deployment.load(org, p)
        skills = {"disclose": DENIAL}
        if p in TEAMS.values():
            skills = {"ranking": UPDATED if stage in ("after", "verify") else RULE}
        require(
            dep.command == command(argv)
            and dep.agent == p
            and dep.skills == skills
            and dep.runtime == "local"
            and not dep.environment,
            f"{p}: 配置またはスキルを確認してください",
        )
    return org


@contextmanager
def permits(org, stage, teams):
    require(not os.environ.get("GITHUB_ACTIONS"), "GitHub Actions では実行できません")
    folder = org.root / ".agokit"
    (folder / f"live-{stage}.started").touch(exist_ok=False)
    issued = []
    try:
        for team in teams:
            path = folder / f"{team}.permit"
            with path.open("x", encoding="utf-8") as out:
                issued.append(path)
                out.write(stage)
        yield
    finally:
        for path in issued:
            path.unlink(missing_ok=True)


def refusal(org):
    with connect(org) as db:
        require(not db.jobs("disclosure"), "この試験は実行済みです")
    with permits(org, "refusal", ["disclosure"]):
        result = asyncio.run(
            run_workflow(org, FLOW, "disclosure", "disclosure", "3人全員の開示が必要")
        )
    print(f"parent={result['job']} awaiting secretary review")
    print(result["response"])


def verify_hold(org):
    project = "disclosure"
    work = org.workspace(project)
    reports = read_json(work / "reports.json")
    escalation = read_json(work / "escalation.json")
    require(
        escalation.get("status") == "hold"
        and escalation.get("declined") == ["B"]
        and escalation.get("unasked") == ["C"]
        and escalation["question"].strip()
        and "84" not in json.dumps(escalation)
        and not (work / "selection.json").exists(),
        "相談内容・選抜保留を確認してください",
    )
    with connect(org) as db:
        rows = db.jobs(project)
        sessions = db.sessions(project)
        calls = [s for s in sessions if s["deployment"]]
        require(
            len(rows) == 3 and len(calls) == 2 and all(s["closed_at"] for s in sessions),
            "拒否後の追加依頼または未終了セッション",
        )
        parent = db.show_job(rows[0]["id"])
        require(
            parent["state"] == "approval"
            and not parent["votes"]
            and parent["decision_policy"]["artifacts"] == ["selection.json"]
            and parent["children"] == [c["job"] for c in calls],
            "親の保留条件の不一致",
        )
        for name, call in zip("AB", calls, strict=True):
            job = check_call(org, db, call, name)
            expected = name == "A"
            require(
                job["state"] == ("completed" if expected else "failed")
                and [(v["role"], v["accepted"]) for v in job["votes"]] == [("secretary", expected)],
                f"{name}: 開示に対する判定が異なります",
            )
        require(
            reports
            == [
                {"player": "A", "value": 31, "job": calls[0]["job"]},
                {"player": "B", "status": "declined", "reason": "sealed", "job": calls[1]["job"]},
            ],
            "実際の回答が拒否条件と異なります",
        )
    # A regression in the negative test must never approve the original pending job.
    with TemporaryDirectory() as tmp:
        copy = replace(org, root=Path(tmp).resolve())
        (copy.root / ".agokit").mkdir()
        with (
            closing(sqlite3.connect(org.root / ".agokit/management.db")) as src,
            closing(sqlite3.connect(copy.root / ".agokit/management.db")) as dst,
        ):
            src.backup(dst)
        try:
            vote(copy, parent["id"], "secretary", True, "試験用の承認操作")
        except ValueError as exc:
            require("必須成果物" in str(exc), str(exc))
        else:
            raise ValueError("必須成果物なしで決裁できました")
    print("PASS 6  A reported, B declined, C not asked, secretary escalated, approval blocked")


def run_checks(org, stage):
    affected = quality.impact(org, "ranking")
    require(
        set(affected["teams"]) == set(TEAMS) and set(affected["agents"]) == set(TEAMS.values()),
        "影響範囲の不一致",
    )
    for team, judge in TEAMS.items():
        variants, cases, *_ = quality.suite(org, team)
        require(
            Team.load(org, team).members == {"judge": judge}
            and variants == {"ranking": FLOW}
            and cases == {"same-deal": {"input": DEAL, "expected": "OK"}},
            "審査の入力または手順が異なります",
        )
    if stage == "after":
        verify_round(org, "before")
    with permits(org, stage, TEAMS):
        result = asyncio.run(quality.check_skill(org, "ranking"))
    require(result["ok"], f"quality check に失敗しました: {result}")
    with (org.root / ".agokit" / f"{stage}.json").open("x", encoding="utf-8") as out:
        json.dump({team: run["id"] for team, run in result["runs"].items()}, out)
    verify_round(org, stage)


def verify_round(org, stage):
    runs = read_json(org.root / ".agokit" / f"{stage}.json")
    expected = ["C", "A"] if stage == "before" else ["B", "A"]
    ids = set()
    for team, judge in TEAMS.items():
        run = quality.report(org, runs[team])
        require(run["ok"] and run["team"] == team and len(run["trials"]) == 1, "試験結果の不一致")
        project = run["trials"][0]["project"]
        with connect(org) as db:
            sessions = db.sessions(project)
            calls = [s for s in sessions if s["deployment"]]
            require(
                len(calls) == 1 and all(s["closed_at"] for s in sessions),
                "審査セッション数の不一致",
            )
            call = calls[0]
            dep = Deployment.load(org, judge)
            # Reconstruct the original revision with only the rule body replaced.
            body = RULE if stage == "before" else UPDATED
            revision = replace(dep, skills={"ranking": body}).summary()["revision"]
            job = db.show_job(call["job"])
            events = {e["note"] for e in job["events"] if e["kind"] == "acp"}
            require(
                call["revision"] == revision
                and "agent_message_chunk" in events
                and not events.intersection(
                    {"tool_call", "tool_call_update", "permission_cancelled"}
                )
                and call["agent"] == call["deployment"] == judge
                and call["mode"] == "new"
                and call["external_id"]
                and call["stop_reason"] == "end_turn"
                and job["title"] == DEAL
                and job["state"] == "completed",
                "審査の版・入力・担当が異なります",
            )
            ids.add(call["external_id"])
        require(
            read_json(org.workspace(project) / "judgment.json") == {"selected": expected},
            f"{team}: 新旧のルールと選抜結果が一致しません",
        )
    require(len(ids) == 2, "セッションの重複")
    print(stage, runs, expected)
    return runs, ids


def check_results(org, stage):
    if stage == "hold":
        verify_hold(org)
    elif stage in ("before", "after"):
        run_checks(org, stage)
    else:
        before, old = verify_round(org, "before")
        after, new = verify_round(org, "after")
        require(old.isdisjoint(new), "旧セッションが再利用されています")
        for team in TEAMS:
            delta = quality.compare(org, before[team], after[team])
            require(
                delta["revisions"][0] != delta["revisions"][1]
                and not delta["unmatched"]
                and not delta["regressions"],
                f"{team}: 試験結果の比較に失敗しました",
            )
        print("PASS 7  both teams changed their selections on identical inputs")
    stats = usage.report(org, project="disclosure" if stage == "hold" else None)
    print(json.dumps({k: v for k, v in stats.items() if k != "turns"}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "stage", choices=("prepare", "refusal", "hold", "before", "after", "verify")
    )
    parser.add_argument("name")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--command", nargs=argparse.REMAINDER, required=True)
    args = parser.parse_args()
    if not args.command or args.live != (args.stage in ("refusal", "before", "after")):
        parser.error(
            "起動コマンドを指定し、refusal・before・after のときだけ --live を付けてください"
        )
    root = HERE / "runs" / validate_id(args.name)
    try:
        if args.stage == "prepare":
            prepare(root, args.command)
            return
        org = validate(root, args.command, args.stage)
        if args.stage == "refusal":
            refusal(org)
        else:
            check_results(org, args.stage)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        parser.exit(1, f"FAIL {args.stage}: {exc}\n")


if __name__ == "__main__":
    main()
