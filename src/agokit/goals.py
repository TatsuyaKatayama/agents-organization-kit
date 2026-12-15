"""Record forecasts separately from actual results and compare admissible options."""

import json
import math

from .ledger import now
from .mediation import require
from .planning import canonical


def _number(n):
    return type(n) in (int, float) and math.isfinite(n)


def compare(criteria, options):
    weighted = criteria.get("weighted", {})
    penalties = criteria.get("penalties", {})
    soft = criteria.get("soft", {})
    scores, gaps, points = {}, {}, {}
    missing = False
    for name, values in options.items():
        gaps[name] = {}
        for k, (direction, target) in soft.items():
            x = values.get(k)
            gaps[name][k] = (
                max(0, target - x if direction == "min" else x - target) if _number(x) else None
            )
        if not all(_number(values.get(k)) for k in criteria["required"]):
            missing = True
            continue
        if any(
            (values[k] < limit if direction == "min" else values[k] > limit)
            for k, (direction, limit) in criteria["required"].items()
        ):
            continue
        keys = {*weighted, *penalties, *(k for k, _ in criteria["priorities"])}
        if any(not _number(values.get(k)) for k in keys):
            missing = True
            continue
        if weighted:
            parts = {
                k: max(0, min(1, (values[k] - worst) / (best - worst))) * weight
                for k, (worst, best, weight) in weighted.items()
            }
            loss = sum(rate * gaps[name][k] for k, rate in penalties.items())
            score = round(sum(parts.values()) / sum(v[2] for v in weighted.values()) - loss, 12)
            points[name] = {"contributions": parts, "penalty": loss, "score": score}
            scores[name] = (-score,)
        else:
            scores[name] = tuple(
                values[k] if direction == "min" else -values[k]
                for k, direction in criteria["priorities"]
            )
    detail = {"deviations": gaps, "points": points} if soft or weighted else {}
    if missing:
        return {"state": "incomplete", **detail}
    if not scores:
        return {"state": "infeasible", **detail}
    if not weighted and not criteria["priorities"]:
        return {"state": "feasible", "eligible": sorted(scores), "winner": None, **detail}
    ordered = sorted(scores, key=scores.get)
    tied = len(ordered) > 1 and scores[ordered[0]] == scores[ordered[1]]
    return {
        "state": "tie" if tied else "ranked",
        "order": ordered,
        "winner": None if tied else ordered[0],
        **detail,
    }


class GoalManager:
    def __init__(self, ledger, check):
        self.ledger = ledger
        self.db = ledger.db
        self.check = check

    def plan(
        self,
        project,
        owner,
        evaluator,
        period,
        required,
        priorities,
        *,
        parent=None,
        soft=None,
        weighted=None,
        penalties=None,
    ):
        soft, weighted, penalties = soft or {}, weighted or {}, penalties or {}
        if (
            (priorities and weighted)
            or (penalties and not weighted)
            or not penalties.keys() <= soft.keys()
            or penalties.keys() & weighted.keys()
            or any(not _number(v) or v <= 0 for v in penalties.values())
            or any(
                not all(_number(x) for x in (lo, hi, w)) or lo == hi or w <= 0
                for lo, hi, w in weighted.values()
            )
        ):
            raise ValueError("評価方式、重み、正規化範囲、減点が不正です。")
        if (
            not all((period, owner, evaluator))
            or not (required or priorities or soft or weighted)
            or any(
                d not in ("min", "max") or not _number(n)
                for d, n in (*required.values(), *soft.values())
            )
            or any(d not in ("min", "max") for _, d in priorities)
            or len({k for k, _ in priorities}) != len(priorities)
        ):
            raise ValueError("評価期間、担当、必須の下限・上限と指標の優先順を指定してください。")
        if (
            parent
            and not self.db.execute(
                "SELECT 1 FROM goals WHERE project=? AND id=?", (project, parent)
            ).fetchone()
        ):
            raise ValueError("親目標が案件にありません。")
        criteria = canonical(
            {
                "required": required,
                "priorities": priorities,
                "weighted": weighted,
                "soft": soft,
                "penalties": penalties,
            }
        )
        return self.db.execute(
            "INSERT INTO goals(project,parent,owner,evaluator,period,criteria) VALUES (?,?,?,?,?,?)",
            (project, parent, owner, evaluator, period, criteria),
        ).lastrowid

    def evaluate(self, goal, actor, stage, options, evidence):
        row = self.db.execute("SELECT * FROM goals WHERE id=?", (goal,)).fetchone()
        if (
            not row
            or stage not in ("forecast", "actual")
            or not options
            or not evidence.strip()
            or actor != row["owner" if stage == "forecast" else "evaluator"]
        ):
            raise ValueError("目標、評価者と評価根拠を確認してください。")
        require(self.check, actor, stage, (row["project"], goal))
        ranking = compare(json.loads(row["criteria"]), options)
        key = self.db.execute(
            "INSERT INTO goal_results(goal,stage,actor,options,evidence,ranking,at) VALUES (?,?,?,?,?,?,?)",
            (goal, stage, actor, canonical(options), evidence, canonical(ranking), now()),
        ).lastrowid
        return {"id": key, **ranking}

    def record_result(self, goal, actor, options, conditions, output, *, consumption=None):
        from dataclasses import astuple

        from .execution import VersionRef

        row = self.db.execute("SELECT project,owner FROM goals WHERE id=?", (goal,)).fetchone()
        if (
            not row
            or actor != row[1]
            or not options
            or not conditions
            or not isinstance(output, VersionRef)
        ):
            raise ValueError("担当者・実績値・観測条件・出力版を確認してください。")
        require(self.check, actor, "record_result", (row[0], goal, output))
        if consumption:
            from .budgets import BudgetManager

            options = {k: dict(v) for k, v in options.items()}
            for name, events in consumption.items():
                if name not in options:
                    raise ValueError("対象案がありません。")
                totals = BudgetManager(self.ledger).totals(row[0], events)
                if totals.keys() & options[name].keys():
                    raise ValueError("台帳の実績との二重指定です。")
                options[name].update(totals)
            conditions = {"observed": conditions, "consumption": consumption}
        return self.db.execute(
            "INSERT INTO observations VALUES(NULL,?,?,?,?,?,?)",
            (
                goal,
                actor,
                canonical(options),
                canonical(conditions),
                canonical(astuple(output)),
                now(),
            ),
        ).lastrowid

    def record_evaluation(self, observation, actor, evidence):
        row = self.db.execute("SELECT * FROM observations WHERE id=?", (observation,)).fetchone()
        if not row:
            raise ValueError("未登録の実績です。")
        if self.db.execute(
            "SELECT 1 FROM invalid_versions WHERE kind=? AND object_id=? AND version=?",
            json.loads(row["output"]),
        ).fetchone():
            raise ValueError("出力版が失効しました。")
        evaluation = self.evaluate(
            row["goal"], actor, "actual", json.loads(row["options"]), evidence
        )
        self.db.execute(
            "UPDATE goal_results SET observation=? WHERE id=?", (observation, evaluation["id"])
        )
        return {**evaluation, "observation": observation}
