"""Local owner interface for budget policy and reconciliation."""

import json
from datetime import datetime

from .budgets import BudgetManager
from .execution import Access
from .ledger import connect
from .metering import configure, profile


def register(commands):
    sub = commands.add_parser("budget", help="消費予算・実績・照合").add_subparsers(
        dest="operation", required=True
    )

    def command(name):
        p = sub.add_parser(name)
        p.set_defaults(action="budget")
        if name != "show":
            p.add_argument("--reason", required=True)
        return p

    show = command("show")
    show.add_argument("--deployment", default="*")
    cfg = command("configure")
    cfg.add_argument("deployment")
    cfg.add_argument("--contract", required=True)
    for name in ("send", "receive"):
        cfg.add_argument("--" + name, required=True, type=int)
    cfg.add_argument("--credits", default="0")
    cfg.add_argument("--tokens", default="0")
    policy = command("limit")
    policy.add_argument("contract")
    policy.add_argument("unit")
    policy.add_argument(
        "--scope", choices=("organization", "team", "project"), default="organization"
    )
    policy.add_argument("--subject", default="*")
    for name in ("start", "end"):
        policy.add_argument("--" + name, type=datetime.fromisoformat, required=True)
    for name in ("soft", "normal", "hard"):
        policy.add_argument("--" + name)
    team = command("assign")
    team.add_argument("project")
    team.add_argument("team")
    grant = command("approve")
    grant.add_argument("key", type=int)
    grant.add_argument("total")
    grant.add_argument("--expires", type=datetime.fromisoformat, required=True)
    command("revoke").add_argument("grant", type=int)
    windows = command("windows")
    windows.add_argument("contract")
    windows.add_argument("--observed", type=datetime.fromisoformat, required=True)
    windows.add_argument("--expires", type=datetime.fromisoformat, required=True)
    windows.add_argument(
        "--window",
        nargs=3,
        action="append",
        required=True,
        metavar=("NAME", "USED_PERCENT", "RESET"),
    )
    settle = command("reconcile")
    settle.add_argument("event")
    settle.add_argument("actual", type=json.loads, help="単位ごとの実績JSON")


def run(org, operation, **args):
    # This CLI operates under the same trusted local-owner boundary as setup.
    def check(actor, op, subject):
        return Access.ALLOW if actor == "local-owner" else Access.DENY

    with connect(org) as ledger:
        manager = BudgetManager(ledger, check)
        if operation == "show":
            cfg = profile(ledger, args["deployment"])
            return {
                "profile": cfg,
                "windows": manager.last_report(cfg["contract"]),
                "limits": [
                    manager.balance(r[0])
                    for r in ledger.db.execute("SELECT id FROM budget_limits ORDER BY id")
                ],
                "pending": ledger.rows(
                    "SELECT id,project,contract,state,at,details FROM spending WHERE state!='closed'"
                ),
                "grants": ledger.rows("SELECT * FROM budget_grants ORDER BY id"),
            }
        args["actor"] = "local-owner"
        if operation == "windows":
            data = {
                label: (used, datetime.fromisoformat(reset))
                for label, used, reset in args["window"]
            }
            if len(data) != len(args["window"]):
                raise ValueError("制限窓が重複しています。")
            return {
                "id": manager.report_windows(
                    args["contract"],
                    args["observed"],
                    args["expires"],
                    data,
                    args["actor"],
                    args["reason"],
                )
            }
        if operation == "configure":
            return configure(ledger, check, **args)
        if operation == "reconcile":
            if not isinstance(args["actual"], dict):
                raise ValueError("実績には単位と数量が必要です。")
            return manager.reconcile(args["event"], args["actual"], args["actor"], args["reason"])
        methods = {
            "limit": manager.define,
            "approve": manager.approve,
            "assign": manager.assign_team,
            "revoke": manager.revoke,
        }
        return {"operation": operation, "id": methods[operation](**args)}
