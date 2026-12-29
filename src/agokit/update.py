"""Apply one explicit update of an existing organization, preserving its intake state."""

from . import delivery
from .execution import OnHold
from .intake import claim_file
from .ledger import read_only
from .operations import OperationService, check_construction, check_idle_work, control
from .organization import Organization
from .service_worker import idle
from .setup import SetupService, _check_idle, _evidence, _plan, needs_stop


def update(org):
    if not org.home:
        raise OnHold("初回構築は agokit setup を使用してください。")
    with claim_file(org, "organization-update"):
        service = SetupService(org)
        plan = service.plan()
        key = plan["candidate"]
        result = {
            "candidate": key,
            "changes": plan["changes"],
            "distributed": [],
            "tested": [],
            "restarted": False,
        }
        if not plan["changes"] and plan["config"] == org.root.name:
            return {**result, "state": "unchanged"}
        if plan["held"]:
            raise OnHold("保留中の構成があります。agokit --json setup で held を確認してください。")
        with read_only(org) as ledger:
            row = OperationService(ledger).row()
            pause = needs_stop(row, _plan(ledger, key), ledger)
        if not pause:
            return _apply(org, service, plan, result)

        def before_stop(ledger):
            current = OperationService(ledger).row()
            if (
                current["state"] != "open"
                or current["revision"] != _plan(ledger, key)["base_revision"]
                or current["config"] != org.root.name
            ):
                raise OnHold("受付状態が変わりました。status を確認してください。")
            check_construction(ledger)
            check_idle_work(ledger)
            if not idle(ledger.db):
                raise OnHold(
                    "受付済み・実行中・時間待ちの依頼または有効な定期実行があります。受付を維持します。"
                )

        generation = row["generation"]
        stopped = control(org, "stop", None, generation=generation, wait=10, guard=before_stop)
        if stopped["state"] != "closed":
            raise OnHold("受付の終了待ちです。更新は未適用です。status を確認してください。")
        expected = org.root.name

        def before_start(ledger):
            current = OperationService(ledger).row()
            if current["state"] != "closed" or current["config"] != expected:
                raise OnHold("別の操作で受付または構成が変わりました。status を確認してください。")

        try:
            # Stopping advances the intake revision and invalidates the old candidate.
            fresh = service.plan()
            if (
                fresh["config"] != plan["config"]
                or fresh["held"]
                or fresh["changes"] != plan["changes"]
            ):
                raise OnHold("受付停止中に構成が変わりました。更新を中止しました。")
            result["candidate"] = fresh["candidate"]
            result = _apply(org, service, fresh, result)
            expected = result["config"]
        finally:
            active = Organization.load(org.base)
            started = control(active, "start", None, generation=generation, guard=before_start)
        return {**result, "generation": started["generation"], "restarted": True}


def _apply(org, service, plan, result):
    key = plan["candidate"]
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
            name: _evidence(ledger, key, name, info) for name, info in plan["deployments"].items()
        }
    for name, test in tests.items():
        if test and test["state"] == "passed":
            continue
        report = service.test(key, name, "connect", None)
        if not report["ok"]:
            raise OnHold(f"{name} の接続確認失敗。旧構成を維持します。試験ID {report['test_id']}")
        result["tested"].append(name)
    if service.plan()["candidate"] != key:
        raise OnHold("更新中に候補が変わりました。agokit --json setup で差分を確認してください。")
    applied = service.apply(key)
    return {
        **result,
        "state": "updated",
        "config": applied["config"],
        "generation": applied["generation"],
    }
