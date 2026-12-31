"""Command line interface used by people and by the secretary."""

import argparse
import asyncio
import json
import sqlite3
import sys
from importlib.metadata import version
from pathlib import Path

import yaml

from .deployment import Deployment, deployments
from .ledger import STATES, connect, read_only
from .organization import Organization, initialize
from .progress import DEFAULT_TIMEOUT


def parser():
    cli = argparse.ArgumentParser(prog="agokit", description="組織・案件・作業履歴の管理")
    cli.add_argument("--version", action="version", version=version("agents-organization-kit"))
    cli.add_argument("--json", action="store_true", help="JSON で出力")
    commands = cli.add_subparsers(required=True)
    from . import authoring, design_cli, environments, operations, publication, service_cli, setup

    design_cli.register(commands)
    service_cli.register(commands)

    publication.register(commands)
    operations.register(commands)

    environments.register(commands)

    init = commands.add_parser("init", help="空のディレクトリに組織を作成")
    init.add_argument("path", type=Path, nargs="?", default=Path("."))
    status = commands.add_parser("status", help="組織と活動の概要")
    status.set_defaults(action="status")
    mode = status.add_mutually_exclusive_group()
    mode.add_argument("--snapshot", action="store_true", help="ジョブの現在状態と差分位置")
    mode.add_argument("--since", help="指定カーソル以降のジョブ差分")
    quality = commands.add_parser("quality", help="影響分析と比較試験").add_subparsers(
        required=True
    )
    impact = quality.add_parser("impact")
    impact.add_argument("skill")
    impact.set_defaults(action="quality_impact")
    check = quality.add_parser("check", help="指定スキルの影響を受ける各チームの試験を実行")
    check.add_argument("skill")
    check.add_argument("--repeat", type=int, default=1)
    check.set_defaults(action="quality_check")
    trial = quality.add_parser("run", help="組織のテスト用ワークフローを実行")
    trial.add_argument("team")
    trial.add_argument("--repeat", type=int, default=1)
    trial.set_defaults(action="quality_run")
    results = quality.add_parser("show")
    results.add_argument("run", type=int)
    results.set_defaults(action="quality_show")
    compare = quality.add_parser("compare")
    compare.add_argument("before", type=int)
    compare.add_argument("after", type=int)
    compare.set_defaults(action="quality_compare")
    releases = commands.add_parser("package", help="チームの配布・更新・復元").add_subparsers(
        required=True
    )
    pack = releases.add_parser("build", help="配布用ZIPを新規作成")
    pack.add_argument("team")
    pack.add_argument("output", type=Path)
    pack.set_defaults(action="package_build")
    inspect = releases.add_parser("show", help="内容と整合性の検査")
    inspect.add_argument("archive", type=Path)
    inspect.set_defaults(action="package_show")
    install = releases.add_parser("install", help="組織に取り込み")
    install.add_argument("archive", type=Path)
    install.add_argument("--update", action="store_true")
    install.set_defaults(action="package_install")
    restore = releases.add_parser("restore", help="直前の構成に復元")
    restore.add_argument("team")
    restore.set_defaults(action="package_restore")

    targets = commands.add_parser("deployment", help="担当者の配置").add_subparsers(required=True)
    setup.register(commands, targets)
    from . import delivery

    delivery.register(targets)
    from .models import list_models

    models = targets.add_parser("models", help="接続先のモデル一覧と設定確認")
    models.add_argument("deployment")
    models.add_argument("--model", help="試験セッションだけで指定を確認")
    scope = models.add_mutually_exclusive_group()
    scope.add_argument("--draft", action="store_true")
    scope.add_argument("--candidate")
    models.set_defaults(action="extension", handler=list_models)
    verify = targets.add_parser("check", help="配置と必要ツールの確認")
    verify.add_argument("deployment")
    verify.add_argument("--probe", action="store_true")
    verify.set_defaults(action="extension", handler=environments.check_deployment)
    targets.add_parser("list", help="配置一覧").set_defaults(action="deployments")
    inspect = targets.add_parser("show", help="起動せずに配置と共有スキルを確認")
    inspect.add_argument("deployment")
    inspect.set_defaults(action="deployment")
    ask = commands.add_parser("ask", help="登録済みの ACP 担当者に1件依頼")
    ask.add_argument("deployment")
    ask.add_argument("task")
    ask.add_argument("--project", required=True)
    ask.add_argument("--parent", type=int)
    ask.add_argument("--command-id")
    ask.add_argument("--procedure-team", help="標準手順の依頼と結果照会を許可するチーム")
    ask.add_argument(
        "--timeout", type=int, default=DEFAULT_TIMEOUT, help="待ち時間の上限（秒、既定600）"
    )
    ask.set_defaults(action="ask")

    teams = commands.add_parser("team", help="チーム構成と権限").add_subparsers(required=True)
    teams.add_parser("list").set_defaults(action="teams")
    contacts = teams.add_parser("lookup", help="案件の役割から組織・相談先を照会")
    contacts.add_argument("team")
    contacts.add_argument("role")
    contacts.add_argument("query", nargs="?", default="contacts")
    contacts.add_argument("--project", required=True)
    contacts.set_defaults(action="team_lookup")
    team = teams.add_parser("show")
    team.add_argument("team")
    team.set_defaults(action="team")
    flows = commands.add_parser("workflow", help="Python ワークフロー").add_subparsers(
        required=True
    )
    flows.add_parser("list").set_defaults(action="workflows")
    authoring.register(commands, targets, teams, flows)
    start = flows.add_parser("run", help="信頼できる組織の Python コードを実行")
    start.add_argument("name")
    start.add_argument("task")
    start.add_argument("--project", required=True)
    start.add_argument("--team", required=True)
    start.add_argument("--by", dest="role", default="secretary")
    from .gate_tools import register

    register(flows)
    continuation = start.add_mutually_exclusive_group()
    continuation.add_argument("--resume", type=int)
    continuation.add_argument("--retry", type=int, help="条件不変の失敗した親Python WFを再試行")
    start.add_argument(
        "--inherit",
        type=lambda s: int(s) if s.isdecimal() else s,
        help="前回のWFジョブIDまたはサービス実行IDから会話を継続",
    )
    start.add_argument(
        "--source", action="append", metavar="ROLE=ID", help="担当別にセッションIDまたは new を指定"
    )
    start.add_argument("--release", default="")
    from .generated import correct

    correction = flows.add_parser("correct", help="保留した工程に担当者の訂正JSONを登録")
    correction.add_argument("job", type=int)
    correction.add_argument("--event", required=True)
    correction.add_argument("--by", dest="role", required=True)
    correction.add_argument("--file", type=Path, required=True)
    correction.set_defaults(action="extension", handler=correct)
    start.set_defaults(action="workflow")
    review = flows.add_parser("decide", help="成果を確認して採否を記録")
    review.add_argument("job", type=int)
    review.add_argument("choice", choices=("accept", "reject"))
    review.add_argument("--by", dest="role", default="secretary")
    review.add_argument("--reason", required=True)
    review.set_defaults(action="decide")
    from .coordination import delegate, reconcile, revoke

    assign = flows.add_parser("delegate", help="単独決裁を許可された代理に委譲")
    assign.add_argument("job", type=int)
    assign.add_argument("--by", dest="role", required=True)
    assign.add_argument("--to", required=True)
    assign.add_argument("--reason", required=True)
    assign.set_defaults(action="extension", handler=delegate)
    withdraw = flows.add_parser("revoke", help="対象ジョブの決裁権の委譲を撤回")
    withdraw.add_argument("job", type=int)
    withdraw.add_argument("--by", dest="role", required=True)
    withdraw.add_argument("--reason", required=True)
    withdraw.set_defaults(action="extension", handler=revoke)
    check = flows.add_parser("reconcile", help="結果不明の処理を照合して根拠を記録")
    check.add_argument("job", type=int)
    check.add_argument("outcome", choices=("succeeded", "failed"))
    check.add_argument("--by", dest="role", required=True)
    check.add_argument("--evidence", required=True)
    check.set_defaults(action="extension", handler=reconcile)

    projects = commands.add_parser("project", help="案件と作業場所").add_subparsers(required=True)
    create = projects.add_parser("create", help="案件を登録し作業場所を作成")
    create.add_argument("project", help="例: cfd-01")
    create.set_defaults(action="create_project")
    projects.add_parser("list", help="案件一覧").set_defaults(action="projects")

    sessions = commands.add_parser("session", help="対話の記録").add_subparsers(required=True)
    history = sessions.add_parser("history", help="案件の会話と手順を時系列で取得")
    history.add_argument("--project", required=True)
    history.add_argument("--after", type=int, default=0)
    history.add_argument("--limit", type=int, default=50)
    history.add_argument("--body", action="store_true", help="保存した依頼と回答の本文を含める")
    history.set_defaults(action="conversation_history")
    start = sessions.add_parser("open", help="セッションを記録")
    start.add_argument("project")
    start.add_argument("--agent", help="省略時は秘書")
    start.add_argument("--external-id", help="実行基盤側の識別子")
    start.set_defaults(action="open_session")
    listing = sessions.add_parser("list", help="セッション一覧")
    listing.add_argument("--project")
    listing.set_defaults(action="sessions")
    close = sessions.add_parser("close", help="台帳でセッションを終了")
    close.add_argument("session", type=int)
    close.set_defaults(action="close_session")
    resume = sessions.add_parser("resume", help="既存のACPセッションを再開")
    resume.add_argument("source", type=int)
    resume.add_argument("task")
    resume.add_argument("--handoff", help="復元の代わりに要約を渡して新規セッションを開始")
    resume.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    resume.set_defaults(action="resume")
    from . import budget_cli

    budget_cli.register(commands)
    usage = commands.add_parser("usage", help="ACP文字数・報告されたトークン・クレジット・費用")
    usage.add_argument("--session", type=int, help="再開分を含むセッション系列")
    usage.add_argument("--agent")
    usage.add_argument("--project")
    usage.add_argument("--tools", action="store_true", help="ACPで観測したツール実績だけを集計")
    usage.add_argument("--days", type=int, help="--tools の対象期間（日）")
    usage.set_defaults(action="usage")

    jobs = commands.add_parser("job", help="ジョブと活動履歴").add_subparsers(required=True)
    new = jobs.add_parser("create", help="ジョブを登録")
    new.add_argument("title")
    new.add_argument("--parent", type=int)
    new.set_defaults(action="create_job")
    listing = jobs.add_parser("list", help="ジョブ一覧")
    listing.add_argument("--project")
    listing.add_argument("--state", choices=(*STATES, "waiting", "suspended"))
    listing.set_defaults(action="jobs")
    show = jobs.add_parser("show", help="子ジョブと履歴を表示")
    show.add_argument(
        "--detail", action="store_true", help="直近の障害の保護済み例外文と呼び出し経路"
    )
    show.set_defaults(action="show_job")
    attach = jobs.add_parser("attach", help="セッションを追加")
    attach.set_defaults(action="attach")
    update = jobs.add_parser("update", help="進捗や成果物を記録")
    for cmd in (show, attach, update):
        cmd.add_argument("job", type=int)
    for cmd in (new, attach, update):
        cmd.add_argument("--session", type=int, required=True)
    update.add_argument("state", choices=STATES)
    update.add_argument("--note")
    update.add_argument("--artifact", help="成果物への参照")
    update.set_defaults(action="update_job")
    versions = jobs.add_parser("snapshot", help="対象試行の固定版と失効を確認")
    versions.add_argument("job", type=int)
    versions.add_argument("--attempt", type=int)
    versions.set_defaults(action="snapshot")
    control = jobs.add_parser("control", help="手動ジョブの試行・待機を操作")
    control.add_argument("job", type=int)
    control.add_argument(
        "operation",
        choices=("suspend", "resume", "cancel", "retry", "wait", "resolve", "reconcile"),
    )
    control.add_argument("--attempt", type=int, required=True)
    control.add_argument("--revision", type=int, required=True)
    control.add_argument("--command-id", required=True)
    control.add_argument("--request-id")
    control.add_argument("--reason")
    control.add_argument("--target")
    control.add_argument(
        "--outcome", choices=("met", "impossible", "succeeded", "failed", "cancelled")
    )
    control.add_argument("--evidence", help="照合結果の根拠")
    control.add_argument("--checkpoint")
    control.add_argument("--stopped", action="store_true", help="処理の停止確認済み")
    control.add_argument("--agent", help="再試行の担当者")
    control.set_defaults(action="control")
    return cli


def run(args):
    if "path" in args:
        return initialize(args["path"], with_ledger=True)

    action = args.pop("action")
    if action == "setup":
        from .setup import prepare

        return prepare(**args)
    if action == "package_show":
        from .packages import unpack

        return unpack(args["archive"].read_bytes())[0]
    org = Organization.load(Path.cwd())
    if action == "update":
        from .update import update

        return update(org, **args)
    if action == "reconcile_call":
        from .intake import reconcile

        return reconcile(org, **args)
    if action == "deployment_test":
        from .setup import SetupService

        return SetupService(org).test(
            args["candidate"], args["deployment"], args["mode"], args["test_id"]
        )
    if action in ("start", "stop", "restart"):
        from .operations import control

        return control(org, action, **args)
    if action in ("status", "snapshot", "jobs", "show_job", "sessions", "projects"):
        from .history import StatusManager, VersionManager

        with read_only(org) as db:
            if action == "status" and not args["snapshot"] and args["since"] is None:
                from .operations import OperationService

                return {**db.status(), **OperationService(db).status()}
            if action not in ("snapshot", "status"):
                return getattr(db, action)(**args)
            if not db.version:
                raise ValueError("旧台帳です。初回の書込みで移行後に再取得してください。")
            if action == "snapshot":
                attempt = (
                    args["attempt"]
                    if args["attempt"] is not None
                    else db._job(args["job"])["current_attempt"]
                )
                return VersionManager(db).get_snapshot(args["job"], attempt)
            status = StatusManager(db, viewer=org.secretary, permission_version="local-owner")
            if args["since"] is not None:
                return status.get_events_since(args["since"])
            return status.get_status()
    if action == "budget":
        from . import budget_cli

        return budget_cli.run(org, **args)
    if action == "team_lookup":
        from .directory import lookup
        from .publication import group_for

        with read_only(org) as db:
            if not db.db.execute(
                "SELECT 1 FROM projects WHERE id=?", (args["project"],)
            ).fetchone():
                raise ValueError("未登録の案件です。")
            return lookup(
                db, group_for(db, args["project"], args["team"]), args["role"], args["query"]
            )
    if action == "usage":
        from .usage import report

        return report(org, **args)
    if action == "resume":
        from .dialogue import resume

        return asyncio.run(resume(org, **args))
    if action == "conversation_history":
        from .conversation import history

        return history(org, **args)
    if action == "extension":
        handler = args.pop("handler")
        from . import authoring

        if org.home and handler in (
            authoring.agent_add,
            authoring.skill_add,
            authoring.team_add,
            authoring.workflow_create,
            authoring.deployment_add,
            authoring.runtime_add,
        ):
            org = Organization.load(org.base, draft=True)
        if args.get("probe") and org.home:
            from .intake import activity

            with activity(org, "probe", args):
                return handler(org, **args)
        return handler(org, **args)
    if action.startswith("quality_"):
        from .quality import check_skill, compare, evaluate, impact, report

        if action == "quality_impact":
            return impact(org, **args)
        if action == "quality_check":
            return asyncio.run(check_skill(org, **args))
        if action == "quality_show":
            return report(org, **args)
        if action == "quality_compare":
            return compare(org, **args)
        return asyncio.run(evaluate(org, **args))
    if action.startswith("package_"):
        from .packages import build, install, restore

        if org.home and action in ("package_install", "package_restore"):
            org = Organization.load(org.base, draft=True)
        if action == "package_build":
            return build(org, **args)
        if action == "package_restore":
            return restore(org, **args)
        return install(org, args["archive"].read_bytes(), update=args["update"])
    if action == "deployments":
        return deployments(org)
    if action == "deployment":
        return Deployment.load(org, args["deployment"]).summary()
    if action in ("teams", "team", "workflow", "decide", "workflows"):
        from .workflows import Team, decide, run_workflow

        if action == "teams":
            return [
                vars(Team.load(org, p.stem)) for p in sorted((org.root / "teams").glob("*.yaml"))
            ]
        if action == "team":
            return vars(Team.load(org, args["team"]))
        if action == "workflows":
            return [{"name": p.stem} for p in sorted((org.root / "workflows").glob("*.py"))]
        if action == "decide":
            return decide(org, accepted=args.pop("choice") == "accept", **args)
        from .continuity import cli_sources

        args["sources"] = cli_sources(args.pop("source"))
        return asyncio.run(run_workflow(org, **args))
    if action == "ask":
        from dataclasses import asdict

        from .dialogue import ask

        team = args.pop("procedure_team", None)
        if team:
            from .procedures import procedure_bridge

            args["bridge"] = procedure_bridge(org, args["project"], team, args["deployment"])
        result = asyncio.run(ask(org, **args))
        if "management" in result:
            result["management"] = asdict(result["management"])
        return result
    with connect(org) as ledger:
        if action in ("open_session", "create_project", "attach"):
            from .intake import gate

            gate(ledger)
        if action == "control":
            from .jobs import JobManager

            if (
                ledger.workflow_owner(args["job"])
                or ledger.db.execute(
                    "SELECT 1 FROM acp_turns WHERE job=?", (args["job"],)
                ).fetchone()
            ):
                raise ValueError("手動ジョブを指定してください。")
            return JobManager(ledger).transition(
                action=args.pop("operation"), actor=org.secretary, **args
            )
        if action == "update_job" and ledger.workflow_owner(args["job"]):
            raise ValueError("ワークフローの判定には workflow decide を使ってください。")
        return getattr(ledger, action)(**args)


def line(row):
    return "  ".join(f"{key}={value}" for key, value in row.items() if value is not None)


def display(result):
    if isinstance(result, list):
        return "\n".join(map(line, result)) or "該当なし"
    lines = []
    for key, value in result.items():
        if key == "events":
            lines.append("events:")
            lines.extend(f"  {line(event)}" for event in value)
        elif value is not None:
            if isinstance(value, (list, dict)):
                value = json.dumps(value, ensure_ascii=False)
            lines.append(f"{key}: {value}")
    return "\n".join(lines)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = vars(parser().parse_args(argv))
    is_test = args.get("action") in ("quality_run", "quality_check", "extension", "deployment_test")
    as_json = args.pop("json")
    try:
        result = run(args)
    except (ValueError, OSError, sqlite3.Error, yaml.YAMLError) as exc:
        from .continuity import ContinuationError

        detail = {"error": str(exc)}
        if isinstance(exc, ContinuationError):
            detail["code"] = exc.code
        error = json.dumps(detail, ensure_ascii=False) if as_json else f"agokit: {exc}"
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False) if as_json else display(result))
    if isinstance(result, dict) and result.get("state") == "closing" and "command_id" in result:
        return 2
    if is_test and isinstance(result, dict) and result.get("ok") is False:
        return 1
    if isinstance(result, dict) and "stop_reason" in result and result["stop_reason"] != "end_turn":
        return 1
    return 0
