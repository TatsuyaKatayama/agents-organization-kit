"""Explicit publication of bounded snapshots. The catalog is never a filesystem crawler."""

import hashlib
import json
from datetime import UTC, datetime
from uuid import uuid4

from .compiler import release, verified
from .ledger import connect, read_only
from .organization import read_markdown, validate_id
from .workflows import Team, config_version, project_team

PROCEDURE = "catalog-publish"
ENTRY = b"from agokit.publication import publish\n\nasync def run(ctx, task):\n    return await publish(ctx, task)\n"
TABLE = """CREATE TABLE IF NOT EXISTS publications(
 token TEXT PRIMARY KEY, project TEXT NOT NULL, team TEXT NOT NULL, name TEXT NOT NULL,
 data TEXT NOT NULL, state TEXT NOT NULL, job INTEGER UNIQUE REFERENCES jobs,
 approval_id INTEGER UNIQUE REFERENCES approvals, use_id TEXT UNIQUE REFERENCES approval_uses,
 target TEXT, snapshot TEXT)"""


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def require(valid):
    if not valid:
        raise ValueError("公開対象・承認・対象版を確認してください")


def install(org):
    path = org.root / "workflows" / (PROCEDURE + ".py")
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(ENTRY)
    require(path.read_bytes() == ENTRY)
    return {"file": str(path)}


def source(db, kind, name, registry=None):
    org = db.org
    if kind == "tool":
        require(registry is not None)
        tool = registry.resolve(name)
        require(not tool.binding.internal and tool.permissions)
        return {
            "version": registry.version,
            "hash": fingerprint([tool.get_schema(), sorted(tool.permissions)]),
            "description": tool.description,
        }
    if kind == "skill":
        root = org.root / "skills"
        path = root / name / "SKILL.md"
        require(path.resolve().is_relative_to(root.resolve()))
        meta, _ = read_markdown(path)
        require(meta.get("name") == name)
        return {
            "hash": hashlib.sha256(path.read_bytes()).hexdigest(),
            "description": meta.get("description", ""),
            "dependencies": meta.get("requires", []),
        }
    require(kind == "workflow" and name != PROCEDURE)
    manifest = release(db, name)
    if manifest:
        verified(org, manifest)
        row = db.db.execute(
            "SELECT approval,tests FROM workflow_releases WHERE name=? AND version=?",
            (name, manifest["version"]),
        ).fetchone()
        require(row and all(row))
        return {
            "hash": manifest["python"],
            "version": manifest["candidate"],
            "team": manifest["team"],
            "config": manifest["config"],
            "evidence": fingerprint(list(row)),
        }
    root = org.root / "workflows"
    path = root / (name + ".py")
    require(path.resolve().is_relative_to(root.resolve()))
    return {"hash": hashlib.sha256(path.read_bytes()).hexdigest()}


def text(value):
    return isinstance(value, str) and value.strip() and len(value) <= 2000


def group_for(db, project, team):
    return project_team(db, Team.load(db.org, team), project)


def matches_approval(row):
    from .workflow_gate import digest

    history = json.loads(row["history"])
    if len(history) != 1:
        return False
    result = next(iter(history.values()))
    event = result["record"]
    return (
        event["text"] == row["snapshot"]
        and event["id"] == row["use_id"]
        and event["approval"] == row["approval_id"]
        and event["choice"] == "approved"
        and digest(
            [
                row["identity"],
                row["job"],
                1,
                event["id"],
                event["key"],
                event["text"],
                event["contract"],
                "{}",
            ]
        )
        == row["target"]
    )


def valid_source(db, data, registry=None):
    if datetime.fromisoformat(data["expires"]) <= datetime.now(UTC):
        return False
    if data["kind"] == "doc":
        return True
    if data["kind"] == "tool" and registry is None:
        return False
    return data["source"] == source(db, data["kind"], data["name"], registry)


class PublicationRegistry:
    def __init__(self, org, registry=None):
        self.org = org
        self.registry = registry

    def prepare(
        self,
        project,
        team,
        *,
        name,
        kind,
        version,
        readers,
        expires,
        category,
        purpose,
        tests,
        aliases=(),
        related=(),
        constraints="",
        example="",
        excerpt="",
        concept_ids=(),
        technical_uses=(),
    ):
        from .knowledge import attributes

        tags = attributes(concept_ids, technical_uses)
        validate_id(name)
        require(kind in ("tool", "workflow", "skill", "doc"))
        require(all(text(v) for v in (version, category, purpose, tests)))
        require(len(category) <= 64 and len(version) <= 128 and len(purpose) <= 180)
        require(isinstance(readers, (list, tuple)) and readers)
        require(all(isinstance(v, (list, tuple)) and len(v) <= 64 for v in (aliases, related)))
        require(all(text(v) for v in aliases))
        require(all(isinstance(v, str) and len(v) <= 1200 for v in (constraints, example)))
        require(
            isinstance(excerpt, str)
            and len(excerpt) <= 32000
            and bool(excerpt.strip()) == (kind == "doc")
        )
        end = datetime.fromisoformat(expires)
        require(end.tzinfo and end > datetime.now(UTC))
        token = uuid4().hex
        with connect(self.org) as db:
            group = group_for(db, project, team)
            rule = group.coordination.get("decision", {})
            require(
                rule.get("rule", "single") == "single"
                and not rule.get("delegates")
                and rule.get("voters", [group.approver]) == [group.approver]
            )
            people = {validate_id(r): group.agent(self.org, r) for r in readers}
            ref = (
                source(db, kind, name, self.registry)
                if kind != "doc"
                else {"hash": fingerprint(excerpt)}
            )
            require(
                "team" not in ref
                or (ref["team"] == team and ref["config"] == config_version(self.org, group))
            )
            data = {
                "name": name,
                "kind": kind,
                "version": version,
                "readers": people,
                "expires": end.isoformat(),
                "category": category,
                "purpose": purpose,
                "tests": tests,
                "aliases": list(aliases),
                **tags,
                "related": [validate_id(r) for r in related],
                "constraints": constraints,
                "example": example,
                "excerpt": excerpt,
                "source": ref,
                "project": project,
                "team": team,
                "token": token,
                "config": config_version(self.org, group),
            }
            db.db.execute(TABLE)
            db.db.execute(
                "UPDATE publications SET state='revoked',snapshot=NULL WHERE project=? AND team=? AND name=? AND state!='revoked'",
                (project, team, name),
            )
            db.db.execute(
                "INSERT INTO publications(token,project,team,name,data,state) VALUES(?,?,?,?,?,'pending')",
                (token, project, team, name, canonical(data)),
            )
        return token

    def revoke(self, token):
        with connect(self.org) as db:
            db.db.execute(TABLE)
            require(
                db.db.execute(
                    "UPDATE publications SET state='revoked',snapshot=NULL WHERE token=?", (token,)
                ).rowcount
                == 1
            )
        return {"state": "revoked"}

    def refresh(self):
        with connect(self.org) as db:
            db.db.execute(TABLE)
            tokens = [
                r[0]
                for r in db.db.execute(
                    "SELECT token,data FROM publications WHERE state IN ('building','active','hidden')"
                )
                if self.registry is not None or json.loads(r[1])["kind"] != "tool"
            ]
        return {token: self.build(token) for token in tokens}

    def build(self, token):
        with connect(self.org) as db:
            row = db.db.execute("SELECT * FROM publications WHERE token=?", (token,)).fetchone()
            require(row and row["state"] in ("building", "active", "hidden"))
            data = json.loads(row["data"])
            db.db.execute(
                "UPDATE publications SET state='building',snapshot=NULL WHERE token=?", (token,)
            )
        try:
            with connect(self.org) as db:
                require(valid_source(db, data, self.registry))
                require(
                    config_version(self.org, group_for(db, data["project"], data["team"]))
                    == data["config"]
                )
                require(
                    db.db.execute(
                        "UPDATE publications SET state='active',snapshot=? WHERE token=? AND state='building' AND data=?",
                        (canonical(data), token, canonical(data)),
                    ).rowcount
                    == 1
                )
            return "active"
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            with connect(self.org) as db:
                db.db.execute(
                    "UPDATE publications SET state='hidden' WHERE token=? AND state='building'",
                    (token,),
                )
            return "hidden"


async def publish(ctx, task):
    require(ctx.execution.parent_job_id is None)
    key = "publication:" + task
    with read_only(ctx.org) as db:
        row = db.db.execute("SELECT * FROM publications WHERE token=?", (task,)).fetchone()
        require(row and row["project"] == ctx.project and row["team"] == ctx.team.name)
        require(
            row["state"] == "pending"
            or (row["job"] == ctx.job and row["state"] in ("active", "building", "hidden"))
        )
        data = json.loads(row["data"])
        require(data["config"] == config_version(ctx.org, ctx.team))
    contract = {
        "kind": "approval",
        "role": ctx.team.approver,
        "options": ["approved", "rejected", "returned", "expired"],
        "policy": {"seconds": 86400, "owner_reserved": True},
    }
    choice, _ = ctx.gate(key, contract, row["data"])
    if choice == "approved" and data["kind"] != "tool":
        return PublicationRegistry(ctx.org).build(task)
    return "building" if choice == "approved" else choice


def commit_publication(db, job, event, target):
    from .checkpoints import get

    identity = json.loads(get(db, job)["identity"])
    if identity["name"] != PROCEDURE:
        return
    require(identity["parent"] is None and identity["version"] == hashlib.sha256(ENTRY).hexdigest())
    data = json.loads(event["text"])
    token = data["token"]
    require(
        identity["task"] == hashlib.sha256(token.encode()).hexdigest()
        and event["key"].startswith("gate:publication:" + token + ":")
    )
    require(
        identity["team"] == data["team"]
        and identity["project"] == data["project"]
        and identity["config"] == data["config"]
    )
    require(
        event["contract"]["policy"]["owner_reserved"]
        and event["voter"] == event["contract"]["role"]
    )
    require(datetime.fromisoformat(data["expires"]) > datetime.now(UTC))
    if data["kind"] != "tool":
        require(valid_source(db, data))
    require(
        db.db.execute(
            """UPDATE publications SET state='building',job=?,approval_id=?,use_id=?,target=?
        WHERE token=? AND state='pending' AND data=?""",
            (job, event["approval"], event["id"], target.digest, token, event["text"]),
        ).rowcount
        == 1
    )


def register(commands):
    from pathlib import Path

    from .organization import Organization

    def manage(org, command_name, spec=None, token=None):
        if command_name == "install":
            return install(Organization.load(org.base, draft=True) if org.home else org)
        admin = PublicationRegistry(org)
        if command_name == "prepare":
            data = json.loads(Path(spec).read_text(encoding="utf-8-sig"))
            try:
                return {"token": admin.prepare(**data)}
            except TypeError as e:
                raise ValueError("登録案の項目を確認してください") from e
        if command_name == "refresh":
            return admin.refresh()
        return admin.revoke(token)

    catalog = commands.add_parser("catalog", help="公開登録の管理").add_subparsers(required=True)
    for name in ("install", "prepare", "refresh", "revoke"):
        cmd = catalog.add_parser(name)
        if name == "prepare":
            cmd.add_argument("spec")
        if name == "revoke":
            cmd.add_argument("token")
        cmd.set_defaults(action="extension", handler=manage, command_name=name)
