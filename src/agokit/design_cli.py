"""Organization planning commands available before a team is configured."""

import asyncio
import json
from pathlib import Path

from . import work_analysis
from .knowledge import catalog, describe
from .organization import Organization
from .organization_review import review_organization


def install(org):
    org = Organization.load(org.base, draft=True)

    from .starter import install_files

    return install_files(org.root)


def register(commands):
    actions = commands.add_parser("design", help="組織設計の分析・知識・独立審査").add_subparsers(
        required=True
    )

    def sub(name):
        p = actions.add_parser(name)
        p.set_defaults(action="extension", handler=execute, operation=name)
        return p

    sub("install")
    guide = sub("knowledge")
    guide.add_argument("query", nargs="?", default="")
    guide.add_argument("--index", action="store_true", help="概念IDと名称だけを表示")
    for name in ("validate", "record"):
        sub(name).add_argument("document", type=Path)
    p = sub("review-organization")
    p.add_argument("document", type=Path)
    for option in (
        "project",
        "request",
        "secretary",
        "reviewer",
        "designer",
        "expected-version",
        "expected-sha256",
    ):
        p.add_argument("--" + option, required=True)
    for option in ("previous", "diff", "impact"):
        p.add_argument("--" + option)


def execute(org, operation, **args):
    if operation == "install":
        return install(org)
    if operation == "knowledge":
        query = args["query"].casefold()
        rows = catalog()
        if query.upper() in rows:
            items = [rows[query.upper()]]
        else:
            items = [r for r in rows.values() if not query or query in describe(r).casefold()]
        if args.get("index"):
            items = [{"id": r["id"], "name": r["name"]} for r in items]
        return {"items": items}
    data = json.loads(args.pop("document").read_text(encoding="utf-8-sig"))
    if operation == "validate":
        errors = work_analysis.validate_work_analysis(data)
        return {"ok": not errors, "errors": errors}
    if operation == "record":
        return work_analysis.record(org, data)
    if type(data) is not dict:
        raise ValueError("設計案はオブジェクトで指定してください")
    return asyncio.run(review_organization(org, design=data, **args))
