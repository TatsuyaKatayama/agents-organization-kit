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
from .ledger import STATES, connect
from .organization import Organization, initialize


def parser():
    cli = argparse.ArgumentParser(prog="agokit", description="組織・案件・作業履歴の管理")
    cli.add_argument("--version", action="version", version=version("agents-organization-kit"))
    cli.add_argument("--json", action="store_true", help="JSON で出力")
    commands = cli.add_subparsers(required=True)

    init = commands.add_parser("init", help="空のディレクトリに組織を作成")
    init.add_argument("path", type=Path, nargs="?", default=Path("."))
    commands.add_parser("status", help="組織と活動の概要").set_defaults(action="status")

    targets = commands.add_parser("deployment", help="担当者の配置").add_subparsers(required=True)
    targets.add_parser("list", help="配置一覧").set_defaults(action="deployments")
    inspect = targets.add_parser("show", help="起動せずに配置と共有スキルを確認")
    inspect.add_argument("deployment")
    inspect.set_defaults(action="deployment")
    ask = commands.add_parser("ask", help="ローカルの ACP 担当者に1件依頼")
    ask.add_argument("deployment")
    ask.add_argument("task")
    ask.add_argument("--project", required=True)
    ask.add_argument("--parent", type=int)
    ask.add_argument("--timeout", type=int, default=120, help="待ち時間の上限（秒）")
    ask.set_defaults(action="ask")

    projects = commands.add_parser("project", help="案件と作業場所").add_subparsers(required=True)
    create = projects.add_parser("create", help="案件を登録し作業場所を作成")
    create.add_argument("project", help="例: cfd-01")
    create.set_defaults(action="create_project")
    projects.add_parser("list", help="案件一覧").set_defaults(action="projects")

    sessions = commands.add_parser("session", help="対話の記録").add_subparsers(required=True)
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

    jobs = commands.add_parser("job", help="ジョブと活動履歴").add_subparsers(required=True)
    new = jobs.add_parser("create", help="ジョブを登録")
    new.add_argument("title")
    new.add_argument("--parent", type=int)
    new.set_defaults(action="create_job")
    listing = jobs.add_parser("list", help="ジョブ一覧")
    listing.add_argument("--project")
    listing.add_argument("--state", choices=STATES)
    listing.set_defaults(action="jobs")
    show = jobs.add_parser("show", help="子ジョブと履歴を表示")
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
    return cli


def run(args):
    if "path" in args:
        result = initialize(args["path"])
        org = Organization.load(Path(result["root"]))
        with connect(org):
            return result

    org = Organization.load(Path.cwd())
    action = args.pop("action")
    if action == "deployments":
        return deployments(org)
    if action == "deployment":
        return Deployment.load(org, args["deployment"]).summary()
    if action == "ask":
        from .dispatch import ask

        return asyncio.run(ask(org, **args))
    with connect(org) as ledger:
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
    as_json = args.pop("json")
    try:
        result = run(args)
    except (ValueError, OSError, sqlite3.Error, yaml.YAMLError) as exc:
        error = json.dumps({"error": str(exc)}, ensure_ascii=False) if as_json else f"agokit: {exc}"
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False) if as_json else display(result))
    if isinstance(result, dict) and "stop_reason" in result and result["stop_reason"] != "end_turn":
        return 1
    return 0
