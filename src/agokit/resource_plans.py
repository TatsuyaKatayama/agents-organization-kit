"""Assess organization alternatives and reserve the selected project's share."""

import json
from decimal import Decimal

from .budgets import BudgetManager, amount, names, quantities
from .execution import OnHold
from .goals import compare
from .ledger import now
from .mediation import Denied
from .metering import profile
from .planning import canonical


def validate(plan, roles):
    if (
        not isinstance(plan, dict)
        or set(plan) - {"contracts", "metrics", "team", "goal", "reason"}
        or not plan.get("contracts")
    ):
        raise ValueError("資源計画に契約と根拠が必要です。")
    names(plan.get("reason"))
    if "team" in plan:
        names(plan["team"])
    if "goal" in plan and type(plan["goal"]) is not int:
        raise ValueError("案件の目標IDを指定してください。")
    canonical(plan)
    for contract, part in plan["contracts"].items():
        names(contract)
        if (
            set(part) != {"allocation", "requests"}
            or not part["allocation"]
            or not part["requests"]
        ):
            raise ValueError("上位配分と役割別の必要量を指定してください。")
        names(*part["allocation"])
        quantities(part["allocation"])
        for role, req in part["requests"].items():
            if role not in roles or not req or not req.keys() <= part["allocation"].keys():
                raise ValueError("役割または資源の配分先が不正です。")
            quantities(req)


def assess(ledger, project, design):
    plan = design.get("resources")
    if not plan:
        return {}
    manager = BudgetManager(ledger)
    if plan.get("team", "") != manager.team(project):
        raise OnHold("資源計画と実際の負担先が異なります。")
    for role, entry in design["roles"].items():
        if "deployment" in entry:
            config = profile(ledger, entry["deployment"])
            contract = config["contract"]
            if role not in plan["contracts"].get(contract, {}).get("requests", {}):
                raise OnHold(f"役割 {role} の配置と契約が一致しません。")
    metrics = dict(plan.get("metrics", {}))
    totals = {}
    shares = {}
    reports = {}
    warnings = []
    at = now()
    for contract, part in plan["contracts"].items():
        allocation = part["allocation"]
        requested = {
            unit: sum((amount(req.get(unit, 0)) for req in part["requests"].values()), Decimal(0))
            for unit in allocation
        }
        for unit, n in requested.items():
            totals[unit] = totals.get(unit, Decimal(0)) + n
        linked = [role for role in part["requests"] if "deployment" in design["roles"][role]]
        if linked:
            for policy in manager.applicable(
                contract, project, {"characters", "credit", "tokens"}, at
            ):
                if policy["unit"] not in allocation:
                    raise OnHold("ACP配置の対象資源に配分がありません。")
        checked = manager.forecast(
            contract, project, allocation, guaranteed={"characters"}, at=at, planning=True
        )
        measured = set()
        for key, info in checked["limits"].items():
            p = manager.policy(key)
            unit = p["unit"]
            measured.add(unit)
            if p["hard"] is not None:
                if requested[unit] > amount(allocation[unit]):
                    raise OnHold(f"{unit}の必要量が配分を超えます。")
                if amount(allocation[unit]) < Decimal(
                    manager.balance(key)["charged"].get(project, "0")
                ):
                    raise OnHold("既消費・予約額を下回る配分です。")
                shares[key] = info["reserved"]
        if set(allocation) - measured:
            raise OnHold("契約に未登録の資源または未設定の期間があります。")
        for unit, n in requested.items():
            if n > amount(allocation[unit]):
                warnings.append(
                    {
                        "contract": contract,
                        "unit": unit,
                        "excess": str(n - amount(allocation[unit])),
                    }
                )
        warnings.extend(checked["warnings"])
        reports[contract] = {"requested": quantities(requested), "limits": checked["limits"]}
    if metrics.keys() & totals.keys():
        raise ValueError("見込消費を手入力で上書きできません。")
    metrics.update({k: float(v) for k, v in totals.items()})
    goal = plan.get("goal")
    if goal is not None:
        criterion = criteria(ledger, goal, project)
        assessment = compare(criterion, {"plan": metrics})
        if assessment["state"] == "infeasible":
            raise Denied("目標の必須条件に違反します。")
        if assessment["state"] == "incomplete":
            raise OnHold("評価指標が不足しています。")
        for k, v in assessment.get("deviations", {}).get("plan", {}).items():
            if v is None or v > 0:
                warnings.append({"metric": k, "deviation": v})
    return {
        "state": "warning" if warnings else "ready",
        "warnings": warnings,
        "contracts": reports,
        "shares": shares,
        "metrics": metrics,
        "goal": goal,
    }


def criteria(ledger, goal, project):
    row = ledger.db.execute(
        "SELECT criteria FROM goals WHERE id=? AND project=?", (goal, project)
    ).fetchone()
    if not row:
        raise OnHold("案件の評価基準を確認できません。")
    return json.loads(row[0])


def alternatives(ledger, project, designs, checks):
    results = []
    for d, check in zip(designs, checks, strict=True):
        try:
            if not check["ready"]:
                raise OnHold("組織設計の不足・保留を解消してください。")
            results.append(assess(ledger, project, d) or {"state": "unplanned"})
        except Denied as exc:
            results.append({"state": "denied", "reason": str(exc)})
        except OnHold as exc:
            results.append({"state": "hold", "reason": str(exc)})
    goals = {r.get("goal") for r in results if "metrics" in r}
    result = {"plans": results}
    if len(goals) == 1 and None not in goals:
        options = {str(i): r["metrics"] for i, r in enumerate(results) if "metrics" in r}
        result["comparison"] = compare(criteria(ledger, goals.pop(), project), options)
    return result
