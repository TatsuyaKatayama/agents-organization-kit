"""Apply one explicit update of an existing organization, without controlling its service."""

from . import delivery
from .execution import OnHold
from .intake import claim_file
from .ledger import read_only
from .operations import check_construction
from .setup import SetupService, _check_idle, _evidence, _plan


def update(org):
    if not org.home:
        raise OnHold("初回構築は agokit setup を使用してください。")
    with claim_file(org, "organization-update"):
        service = SetupService(org)
        plan = service.plan()
        key = plan["candidate"]
        result = {"candidate": key, "changes": plan["changes"], "distributed": [], "tested": []}
        if not plan["changes"] and plan["config"] == org.root.name:
            return {**result, "state": "unchanged"}
        if plan["held"]:
            raise OnHold("保留中の構成があります。agokit --json setup で held を確認してください。")
        with read_only(org) as ledger:
            _check_idle(ledger, _plan(ledger, key))
            check_construction(ledger)
            pending = [
                name
                for name, info in plan["deployments"].items()
                if info["delivery"]
                and not info.get("reuse_delivery")
                and not delivery.delivered(ledger, key, name)
            ]
        for name in pending:
            delivery.distribute(org, name, key, apply=True)
            result["distributed"].append(name)
        with read_only(org) as ledger:
            tests = {
                name: _evidence(ledger, key, name, info)
                for name, info in plan["deployments"].items()
            }
        for name, test in tests.items():
            if test and test["state"] == "passed":
                continue
            report = service.test(key, name, "connect", None)
            if not report["ok"]:
                raise OnHold(
                    f"{name} の接続確認失敗。旧構成を維持します。試験ID {report['test_id']}"
                )
            result["tested"].append(name)
        if service.plan()["candidate"] != key:
            raise OnHold(
                "更新中に候補が変わりました。agokit --json setup で差分を確認してください。"
            )
        applied = service.apply(key)
        return {
            **result,
            "state": "updated",
            "config": applied["config"],
            "generation": applied["generation"],
        }
