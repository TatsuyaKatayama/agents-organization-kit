"""Permission-filtered discovery. No selected operation is executed by a lookup."""

import json
import sqlite3
import time
import unicodedata
from datetime import UTC, datetime
from types import MappingProxyType

from .coordination import allow
from .deployment import skill_texts
from .execution import Access, ExecutionContext, VersionRef
from .ledger import read_only
from .organization import Organization
from .publication import canonical, group_for, valid_source
from .registry import Binding, ToolRegistry
from .workflows import _deployment, config_version

OPERATIONS = {
    "organization_lookup": "discovery.organization",
    "search_capabilities": "discovery.search",
    "search_docs": "discovery.docs",
    "inspect_capability": "discovery.inspect",
}


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def score(query, item):
    # Preserve literal aliases containing an ampersand.
    direct = term_score(query, item)
    if direct is not None or " & " not in query:
        return direct
    ranks = [term_score(term.strip(), item) for term in query.split(" & ")]
    return None if None in ranks else max(ranks)


def term_score(query, item):
    if not query:
        return None
    for word in (
        *item.get("concept_ids", ()),
        *item.get("technical_uses", ()),
        *(c["name"] for c in item.get("concepts", ())),
    ):
        term = normalize(word)
        if query in term:
            return 0 if query == term else 1
    name = normalize(item["name"])
    if name == query or any(normalize(a) == query for a in item["aliases"]):
        return 0
    if query in name or any(query in normalize(a) for a in item["aliases"]):
        return 1
    if any(query in normalize(item[k]) for k in ("category", "purpose", "excerpt")):
        return 2
    return None


def search_visible(items, word, documents):
    """Rank authorized publications, materializing excerpts only up to the response limit."""
    hits = []
    for key, item in items.items():
        if documents != (item["kind"] == "doc"):
            continue
        rank = score(word, item)
        if rank is not None:
            hits.append((rank, key))
    return bounded(
        snippet(items[key], word)
        if documents
        else {k: items[key][k] for k in ("name", "kind", "purpose", "version")}
        for _, key in sorted(hits)
    )


def bounded(items):
    result = {"status": "empty", "items": [], "truncated": False}
    for item in items:
        result["status"] = "ok"
        if (
            len(result["items"]) >= 5
            or len(canonical({**result, "items": [*result["items"], item]})) > 2000
        ):
            result["truncated"] = True
            break
        result["items"].append(item)
    return result


def snippet(data, query):
    content = data["excerpt"]
    offset = next((n for n, line in enumerate(content.splitlines()) if query in normalize(line)), 0)
    line = content.splitlines()[offset]
    index = max(0, normalize(line).find(query) - 30)
    excerpt = line[index : index + 200]
    return {
        "name": data["name"],
        "version": data["version"],
        "line": offset + 1,
        "excerpt": excerpt,
        "shortened": len(excerpt) < len(content),
    }


class DiscoveryService:
    def __init__(self, org, registry, check, team):
        self.org = org
        self.registry = registry
        self.check = check
        self.team = team

    def scope(self):
        return VersionRef("discovery", self.team, self.registry.version)

    def _authorized(self, ctx, operation):
        return (
            ctx.organization_id == self.org.name
            and ctx.team_id in (None, self.team)
            and ctx.role_id
            and ctx.project_id
            and ctx.config_version == self.registry.version
            and datetime.now(UTC) < ctx.deadline
            and self.check(ctx, OPERATIONS[operation]) is Access.ALLOW
            and self.check(ctx, operation) is Access.ALLOW
        )

    def actions(self, ctx, ref):
        from .workflow_gate import interact

        return interact(
            self.org,
            int(ref.object_id),
            ctx.role_id,
            event=ref.version,
            agent=ctx.executor_id,
            project=ctx.project_id,
        )["actions"]

    def allowed(self, ctx, name, ref):

        try:
            if (
                not ctx.role_id
                or not ctx.project_id
                or datetime.now(UTC) >= ctx.deadline
                or ctx.organization_id != self.org.name
                or ctx.config_version != self.registry.version
            ):
                return False
            if name in OPERATIONS:
                if ref != self.scope():
                    return False
                self._snapshot(ctx, name, time.monotonic() + 5)
                return True
            tool = self.registry.resolve(name)
            if any(self.check(ctx, p) is not Access.ALLOW for p in (*tool.permissions, name)):
                return False
            if name in ("meeting", "request_approval", "route_actions"):
                if ref.kind != "workflow_gate":
                    return False
                actions = self.actions(ctx, ref)
                if name == "meeting":
                    return bool(
                        set(actions) & {"open", "opinions", "proposals", "minutes", "select"}
                    )
                return name == "route_actions" or "request" in actions
            return ref.kind not in ("discovery", "workflow_gate")
        except (KeyError, OSError, ValueError, RuntimeError, sqlite3.Error):
            return False

    def _visible(self, db, ctx, group, data):
        role = ctx.role_id
        name = data["name"]
        if (
            data["readers"].get(role) != ctx.executor_id
            or data["config"] != config_version(db.org, group)
            or self.check(ctx, "discovery.read." + name) is not Access.ALLOW
        ):
            return False
        kind = data["kind"]
        if kind == "tool":
            tool = self.registry.resolve(name)
            if (
                tool.binding.internal
                or not tool.permissions
                or any(self.check(ctx, p) is not Access.ALLOW for p in (*tool.permissions, name))
            ):
                return False
        if kind == "skill":
            if name not in skill_texts(db.org, ctx.executor_id):
                return False
            allow(group, "skills", role, name)
        if kind == "workflow":
            if role not in group.proposers:
                return False
            allow(group, "procedures", role, name)
        return valid_source(db, data, self.registry)

    def _snapshot(self, ctx, operation, until):
        if ctx.config_version != self.registry.version:
            raise RuntimeError("configuration")
        if not self._authorized(ctx, operation):
            raise PermissionError
        org = Organization.load(self.org.base)
        if org.root != self.org.root or org.name != self.org.name:
            raise RuntimeError("configuration")
        visible = {}
        with read_only(org) as db:
            group = group_for(db, ctx.project_id, self.team)
            agent, ref = _deployment(org, group, ctx.role_id)
            if ref and ctx.deployment_ref != ref:
                from .deployment import Deployment

                current = Deployment.load(org, ref.object_id)
                ref = VersionRef("deployment", current.name, current.summary()["revision"])
            if ctx.executor_id != agent or ctx.deployment_ref != ref:
                raise PermissionError
            if operation == "organization_lookup":
                return group
            if (
                db.db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE name IN ('publications','workflow_boundaries') AND type='table'"
                ).fetchone()[0]
                != 2
            ):
                return visible
            for row in db.db.execute(
                """SELECT p.*,b.identity,b.history FROM publications p JOIN workflow_boundaries b ON b.job=p.job JOIN approvals a ON a.id=p.approval_id
                JOIN approval_uses u ON u.id=p.use_id AND u.approval=a.id
                WHERE p.project=? AND p.team=? AND p.state='active' AND a.state='used'
                AND a.target=p.target AND a.job=p.job AND a.attempt=1 AND u.state='completed'
                AND p.snapshot=p.data""",
                (ctx.project_id, self.team),
            ):
                if time.monotonic() >= until:
                    raise TimeoutError
                from .publication import matches_approval

                if not matches_approval(row):
                    raise RuntimeError("公開記録の不一致")
                data = json.loads(row["snapshot"])
                if any(data[key] != row[key] for key in ("name", "token", "team", "project")):
                    raise RuntimeError("公開先の不一致")
                try:
                    if self._visible(db, ctx, group, data):
                        visible[data["name"]] = data
                except (KeyError, ValueError, OSError):
                    continue
        return visible

    def _run(self, ctx, operation, query="", name="", version="", categories=False):
        until = time.monotonic() + 5
        denied = {"status": "unavailable"}
        try:
            items = self._snapshot(ctx, operation, until)
            if categories:
                result = sorted(
                    {
                        data["category"]
                        for data in items.values()
                        if (data["kind"] == "doc") == (operation == "search_docs")
                    }
                )
            elif operation == "inspect_capability":
                data = items.get(name)
                if not data or data["version"] != version or data["kind"] == "doc":
                    return denied
                value = {
                    k: data[k]
                    for k in (
                        "name",
                        "kind",
                        "version",
                        "purpose",
                        "constraints",
                        "tests",
                        "example",
                    )
                }
                for attr in ("concept_ids", "technical_uses"):
                    if data.get(attr):
                        value[attr] = data[attr]
                value["related"] = [r for r in data["related"] if r in items]
                value["origin"] = {
                    "definition": data["source"]["hash"],
                    "manual": ["purpose", "constraints", "tests", "example"],
                }
                value["description"] = data["source"].get("description", "")
                result = bounded([value])
                for field in (
                    "related",
                    "description",
                    "example",
                    "constraints",
                    "tests",
                    "technical_uses",
                    "concept_ids",
                ):
                    if result["items"]:
                        break
                    value.pop(field, None)
                    result = bounded([value])
                    result["truncated"] = True
            else:
                if (
                    not isinstance(query, str)
                    or len(query) > 128
                    or not 0 < len(normalize(query)) <= 128
                ):
                    return {"status": "invalid"}
                word = normalize(query)
                result = search_visible(items, word, operation == "search_docs")
            if items != self._snapshot(ctx, operation, until):
                return denied
            if time.monotonic() >= until or datetime.now(UTC) >= ctx.deadline:
                raise TimeoutError
            return result
        except PermissionError:
            return denied
        except (OSError, sqlite3.Error, ValueError, KeyError, RuntimeError):
            return {"status": "offline"}

    def search_capabilities(self, ctx, query):
        return self._run(ctx, "search_capabilities", query)

    def search_docs(self, ctx, query):
        return self._run(ctx, "search_docs", query)

    def inspect_capability(self, ctx, name, version):
        return self._run(ctx, "inspect_capability", name=name, version=version)

    def categories(self, ctx, operation):
        result = self._run(ctx, operation, categories=True)
        return result if isinstance(result, list) else []

    def tools(self):
        from .publication import PublicationRegistry

        PublicationRegistry(self.org, self.registry).refresh()

        def verify(ctx):
            if ctx.target_refs != (self.scope(),):
                raise ValueError("公開範囲が一致しません")

        async def organization_lookup(ctx: ExecutionContext, query: str) -> dict:
            from .directory import lookup

            verify(ctx)
            team = self._snapshot(ctx, "organization_lookup", time.monotonic() + 5)
            with read_only(self.org) as db:
                return lookup(db, team, ctx.role_id, query)

        async def search_capabilities(ctx: ExecutionContext, query: str) -> dict:
            verify(ctx)
            return self.search_capabilities(ctx, query)

        async def search_docs(ctx: ExecutionContext, query: str) -> dict:
            verify(ctx)
            return self.search_docs(ctx, query)

        async def inspect_capability(ctx: ExecutionContext, name: str, version: str) -> dict:
            verify(ctx)
            return self.inspect_capability(ctx, name, version)

        bindings = {
            f.__name__: Binding(f, (OPERATIONS[f.__name__],), readonly=True)
            for f in (search_capabilities, search_docs, inspect_capability, organization_lookup)
        }
        definitions = [
            {"name": k, "type": "basic", "handler": k, "timeout": 5, "permissions": [OPERATIONS[k]]}
            for k in bindings
        ]
        registry = ToolRegistry.build(self.registry.version, json.dumps(definitions), bindings)
        if registry.tools.keys() & self.registry.tools.keys():
            raise ValueError("検索操作名の重複")
        return ToolRegistry(
            registry.version, MappingProxyType({**self.registry.tools, **registry.tools})
        )
