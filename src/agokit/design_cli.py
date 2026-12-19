"""Organization planning commands available before a team is configured."""

import asyncio
import json
from importlib.resources import files
from pathlib import Path

from . import authoring, work_analysis
from .knowledge import catalog, reading
from .organization import Organization
from .organization_review import REVIEWER, review_organization


def install(org):
    org = Organization.load(org.base, draft=True)

    def body(name):
        return (files("agokit") / "templates" / (name + ".md")).read_text(encoding="utf8")

    added = []
    for name in ("dacum-analysis", "star-model-review"):
        path = org.root / "skills" / name / "SKILL.md"
        if not path.exists():
            authoring.skill_add(org, name, body(name))
            added.append(name)
    if REVIEWER not in org.agents:
        authoring.agent_add(org, REVIEWER, body(REVIEWER), ["star-model-review"])
        added.append(REVIEWER)
    return {"added": added, "scope": "draft"}


def register(commands):
    actions = commands.add_parser("design", help="組織設計の分析・知識・独立審査").add_subparsers(
        required=True
    )

    def sub(name):
        p = actions.add_parser(name)
        p.set_defaults(action="extension", handler=execute, operation=name)
        return p

    sub("install")
    sub("knowledge").add_argument("query", nargs="?", default="")
    for name in ("validate", "record"):
        sub(name).add_argument("document", type=Path)
    p = sub("review-organization")
    p.add_argument("document", type=Path)
    for option in ("project", "request", "secretary", "reviewer"):
        p.add_argument("--" + option, required=True)
    for option in ("previous", "diff", "impact"):
        p.add_argument("--" + option)


def execute(org, operation, **args):
    if operation == "install":
        return install(org)
    if operation == "knowledge":
        query = args["query"].casefold()
        if query.upper() in catalog():
            return {"items": [catalog()[query.upper()]]}
        return {
            "items": [row for code, row in catalog().items() if query in reading(code).casefold()]
        }
    data = json.loads(args.pop("document").read_text(encoding="utf-8-sig"))
    if operation == "validate":
        errors = work_analysis.validate_work_analysis(data)
        return {"ok": not errors, "errors": errors}
    if operation == "record":
        return work_analysis.record(org, data)
    if type(data) is not dict:
        raise ValueError("設計案はオブジェクトで指定してください")
    return asyncio.run(review_organization(org, design=data, **args))
