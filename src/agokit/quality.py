"""Run reproducible workflow evaluations and compare matching inputs."""

import hashlib
import json
import time
import uuid

from .deployment import Deployment, definition, skill_texts
from .ledger import connect, now
from .organization import validate_id
from .packages import assets, manifest
from .usage import summarize
from .workflows import Team, decide, run_workflow, workflow_path


def impact(org, skill):
    if not (org.root / "skills" / validate_id(skill) / "SKILL.md").is_file():
        raise ValueError(f"未登録のスキルです: {skill}")
    agents = [agent for agent in org.agents if skill in skill_texts(org, agent)]
    targets = [
        p.stem
        for p in sorted((org.root / "deployments").glob("*.yaml"))
        if Deployment.load(org, p.stem, resolve=False).agent in agents
    ]
    affected = {}
    for path in sorted((org.root / "teams").glob("*.yaml")):
        team = Team.load(org, path.stem)
        if set(targets).intersection(team.members.values()) or org.secretary in agents:
            files = assets(org, team.name)
            affected[team.name] = {
                "workflows": [p for p in files if p.startswith("workflows/")],
                "suite": f"tests/{team.name}.yaml" in files,
            }
    return {"skill": skill, "agents": agents, "deployments": targets, "teams": affected}


async def check_skill(org, skill, repeat=1):
    teams = impact(org, skill)["teams"]
    missing = [name for name, details in teams.items() if not details["suite"]]
    runs = {}
    for name in teams:
        if name not in missing:
            result = await evaluate(org, name, repeat)
            runs[name] = {"id": result["id"], "ok": result["ok"], "summary": result["summary"]}
    return {
        "ok": bool(runs) and not missing and all(r["ok"] for r in runs.values()),
        "runs": runs,
        "missing": missing,
    }


def suite(org, team, *, include_proposer=False):
    files = assets(org, team)
    spec = definition(org, "tests", team, {"variants", "cases"}, {"proposer"})
    variants, cases = spec["variants"], spec["cases"]
    if not isinstance(variants, dict) or not variants or not isinstance(cases, dict) or not cases:
        raise ValueError("variants と cases に項目を登録してください。")
    if f"tests/{team}.yaml" not in files:
        raise ValueError(f"packages/{team}.yaml の include にテスト定義を指定してください。")
    for label, workflow in variants.items():
        validate_id(label)
        path = workflow_path(org, workflow)
        if path.relative_to(org.root).as_posix() not in files:
            raise ValueError(f"配布対象外のワークフローです: {workflow}")
    for name, case in cases.items():
        validate_id(name)
        if (
            not isinstance(case, dict)
            or set(case) != {"input", "expected"}
            or not all(isinstance(v, str) and v.strip() for v in case.values())
        ):
            raise ValueError(f"{name}: input と expected を文字列で指定してください。")
    proposer = spec.get("proposer", "secretary")
    if proposer not in Team.load(org, team).proposers:
        raise ValueError("指定したテスト担当に起案権がありません。")
    digest = hashlib.sha256(json.dumps(cases, sort_keys=True).encode()).hexdigest()
    result = (variants, cases, digest, manifest(team, files)["revision"])
    return (*result, proposer) if include_proposer else result


def report(org, run):
    with connect(org) as ledger:
        row = ledger.db.execute("SELECT * FROM quality_runs WHERE id=?", (run,)).fetchone()
        if not row:
            raise ValueError(f"試験記録がありません: {run}")
        rows = ledger.rows(
            """SELECT t.variant,t.scenario,t.attempt,t.passed,t.seconds,t.error,t.project,
                      min(j.id) AS job,count(j.id) AS jobs,
                      (SELECT count(*) FROM acp_runs a JOIN sessions s ON a.session=s.id
                       WHERE s.project=t.project) AS consultations,
                      (SELECT count(*) FROM events e JOIN jobs x ON x.id=e.job
                       WHERE x.project=t.project AND e.kind='decision' AND e.state='failed') AS rejections
               FROM trials t LEFT JOIN jobs j ON j.project=t.project WHERE t.run=?
               GROUP BY t.project ORDER BY t.variant,t.scenario,t.attempt""",
            run,
        )
        turns = ledger.rows(
            """SELECT t.root,t.usage,r.variant FROM acp_turns t
               JOIN sessions s ON s.id=t.session JOIN trials r ON s.project=r.project
               WHERE r.run=? ORDER BY t.session""",
            run,
        )
    summary = {}
    for trial in rows:
        stats = summary.setdefault(
            trial["variant"],
            {
                "trials": 0,
                "passed": 0,
                "seconds": 0,
                "jobs": 0,
                "consultations": 0,
                "rejections": 0,
            },
        )
        stats["trials"] += 1
        for key in ("passed", "seconds", "jobs", "consultations", "rejections"):
            stats[key] += trial[key]
    for variant, stats in summary.items():
        stats["seconds"] = round(stats["seconds"], 6)
        usage = summarize([t for t in turns if t["variant"] == variant])
        usage.pop("turns")
        stats["usage"] = usage
    return {
        **dict(row),
        "ok": len(rows) == row["planned"] and all(t["passed"] for t in rows),
        "summary": summary,
        "trials": rows,
    }


async def evaluate(org, team, repeat=1):
    from .intake import activity

    with activity(org, "quality", [team, repeat]):
        return await _evaluate(org, team, repeat)


async def _evaluate(org, team, repeat):
    if repeat < 1:
        raise ValueError("繰り返し回数は1以上です。")
    variants, cases, digest, revision, proposer = suite(org, team, include_proposer=True)
    group = Team.load(org, team)
    with connect(org) as db:
        run = db.db.execute(
            "INSERT INTO quality_runs(team,revision,inputs,started_at,planned) VALUES (?,?,?,?,?)",
            (team, revision, digest, now(), repeat * len(variants) * len(cases)),
        ).lastrowid
    for label, workflow in variants.items():
        for name, case in cases.items():
            for attempt in range(1, repeat + 1):
                project = f"qa-{run}-{uuid.uuid4().hex[:12]}"
                with connect(org) as db:
                    db.create_project(project)
                start = time.perf_counter()
                error = None
                try:
                    result = await run_workflow(
                        org, workflow, project, team, case["input"], role=proposer
                    )
                    passed = result["response"] == case["expected"]
                    decision = decide(
                        org,
                        result["job"],
                        group.approver,
                        passed,
                        f"試験 {name}: 期待値と{'一致' if passed else '不一致'}",
                    )
                    if decision["state"] not in ("completed", "failed"):
                        error = "合議未完了"
                    elif not passed:
                        error = "出力不一致"
                except (ValueError, OSError) as exc:
                    error = str(exc)
                with connect(org) as db:
                    db.db.execute(
                        "INSERT INTO trials VALUES (?,?,?,?,?,?,?,?)",
                        (
                            run,
                            project,
                            label,
                            name,
                            attempt,
                            int(error is None),
                            round(time.perf_counter() - start, 6),
                            error,
                        ),
                    )
    return report(org, run)


def compare(org, before, after):
    old, new = report(org, before), report(org, after)
    if old["inputs"] != new["inputs"]:
        raise ValueError("入力または期待値が異なるため比較できません。")
    if any(len(r["trials"]) != r["planned"] for r in (old, new)):
        raise ValueError("未完了の試験です。")

    def outcomes(result):
        return {(t["variant"], t["scenario"], t["attempt"]): t["passed"] for t in result["trials"]}

    baseline, candidate = outcomes(old), outcomes(new)
    common = sorted(baseline.keys() & candidate.keys())
    return {
        "before": old["summary"],
        "after": new["summary"],
        "revisions": [old["revision"], new["revision"]],
        "regressions": [list(k) for k in common if baseline[k] > candidate[k]],
        "improvements": [list(k) for k in common if baseline[k] < candidate[k]],
        "unmatched": [list(k) for k in sorted(baseline.keys() ^ candidate.keys())],
    }
