"""Record forecasts separately from actual results and compare admissible options."""

import json
import math

from .ledger import now
from .mediation import require
from .planning import canonical


def _number(n):
    return type(n) in (int, float) and math.isfinite(n)


def compare(criteria, options):
    scores = {}
    for name, values in options.items():
        if not all(_number(values.get(k)) for k in criteria["required"]):
            return {"state": "incomplete"}
        if any(
            (values[k] < limit if direction == "min" else values[k] > limit)
            for k, (direction, limit) in criteria["required"].items()
        ):
            continue
        if not all(_number(values.get(k)) for k, _ in criteria["priorities"]):
            return {"state": "incomplete"}
        scores[name] = tuple(
            values[k] if direction == "min" else -values[k]
            for k, direction in criteria["priorities"]
        )
    if not scores:
        return {"state": "infeasible"}
    if not criteria["priorities"]:
        return {"state": "feasible", "eligible": sorted(scores), "winner": None}
    ordered = sorted(scores, key=scores.get)
    tied = len(ordered) > 1 and scores[ordered[0]] == scores[ordered[1]]
    return {
        "state": "tie" if tied else "ranked",
        "order": ordered,
        "winner": None if tied else ordered[0],
    }


class GoalManager:
    def __init__(self, ledger, check):
        self.db = ledger.db
        self.check = check

    def plan(self, project, owner, evaluator, period, required, priorities, *, parent=None):
        if (
            not all((period, owner, evaluator))
            or not (required or priorities)
            or any(d not in ("min", "max") or not _number(n) for d, n in required.values())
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
        criteria = canonical({"required": required, "priorities": priorities})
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
