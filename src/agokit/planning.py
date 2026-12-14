"""Task provenance, reporting lines and effective project assignments."""

import hashlib
import json
from dataclasses import astuple
from datetime import UTC

from .designs import DesignStore
from .execution import OnHold, TaskRef, VersionRef
from .ledger import now
from .mediation import require


def canonical(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _time(value):
    if value.utcoffset() is None:
        raise ValueError("タイムゾーンが必要です。")
    return value.astimezone(UTC).isoformat()


class OrganizationManager(DesignStore):
    def __init__(self, ledger, check):
        self.ledger = ledger
        self.db = ledger.db
        self.check = check

    def _task(self, ref):
        row = self.db.execute(
            "SELECT * FROM task_analysis WHERE analysis=? AND version=? AND task=?", astuple(ref)
        ).fetchone()
        if not row:
            raise ValueError("業務分析に存在しないタスクです。")
        return row

    def analyze(self, ref: TaskRef, body, basis, dependencies, *, previous=None):
        if not body.strip() or not basis.strip():
            raise ValueError("タスクと推定根拠を記録してください。")
        links = sorted({astuple(d) for d in dependencies})
        digest = fingerprint([body, basis, links])
        inherits = None
        if previous:
            old = self._task(previous)
            if old["analysis"] != ref.analysis_id:
                raise ValueError("分析 ID が一致しません。")
            if (
                old["task"] == ref.task_id
                and old["digest"] == digest
                and self.confirmation(previous)
            ):
                inherits = previous.analysis_version
        self.db.execute(
            "INSERT INTO task_analysis VALUES (?,?,?,?,?,?,?)",
            (*astuple(ref), body, basis, digest, inherits),
        )
        self.db.executemany(
            "INSERT INTO task_links VALUES (?,?,?,?,?,?,?)",
            [(*astuple(ref), "declared", *link) for link in links],
        )
        if previous:
            self.link(
                ref, "predecessor", VersionRef("task", previous.task_id, previous.analysis_version)
            )

    def confirm(self, ref, actor, evidence, *, accepted=True):
        self._task(ref)
        require(self.check, actor, "confirm", ref)
        if not evidence.strip() or type(accepted) is not bool:
            raise ValueError("確認結果と根拠が必要です。")
        self.db.execute(
            "INSERT INTO task_reviews(analysis,version,task,reviewer,evidence,confirmed,at) VALUES (?,?,?,?,?,?,?)",
            (*astuple(ref), actor, evidence, accepted, now()),
        )

    def confirmation(self, ref):
        while True:
            row = self._task(ref)
            review = self.db.execute(
                "SELECT * FROM task_reviews WHERE analysis=? AND version=? AND task=? ORDER BY id DESC LIMIT 1",
                astuple(ref),
            ).fetchone()
            if review:
                return dict(review) if review["confirmed"] else None
            if not row["inherits"]:
                return None
            ref = TaskRef(ref.analysis_id, row["inherits"], ref.task_id)

    def link(self, ref, relation, asset: VersionRef):
        self._task(ref)
        if relation not in ("used", "untracked", "predecessor", "result", "decision"):
            raise ValueError("不明な実績の関係です。")
        self.db.execute(
            "INSERT OR IGNORE INTO task_links VALUES (?,?,?,?,?,?,?)",
            (*astuple(ref), relation, *astuple(asset)),
        )

    def get_dependencies(self, ref):
        if isinstance(ref, TaskRef):
            return self.ledger.rows(
                "SELECT * FROM task_links WHERE analysis=? AND version=? AND task=?", *astuple(ref)
            )
        return self.ledger.rows(
            """SELECT l.* FROM task_links l WHERE (analysis,version,task) IN
            (SELECT analysis,version,task FROM task_links WHERE kind=? AND object_id=? AND revision=?)""",
            *astuple(ref),
        )

    def views(self):
        """Derive direct reporting and declared tool references, including nested skills."""
        from .deployment import skill_texts
        from .organization import Organization, read_markdown, validate_id

        org = Organization.load(self.ledger.org.root)
        agents = {agent: sorted(skill_texts(org, agent)) for agent in org.agents}
        tools = {}
        requires = {}
        for file in sorted((org.root / "skills").glob("*/SKILL.md")):
            skill = validate_id(file.parent.name)
            meta, _ = read_markdown(file)
            requires[skill] = meta.get("requires", [])
            if not isinstance(requires[skill], list):
                raise TypeError("スキルの依存はリストで指定してください。")
            declared = meta.get("tools", [])
            if not isinstance(declared, list):
                raise TypeError("スキルの tools はリストで指定してください。")
            tools[skill] = sorted({validate_id(item) for item in declared})

        def paths(skill, ancestors=()):
            if skill in ancestors or skill not in requires:
                raise ValueError("スキルの依存が循環または欠落しています。")
            path = (*ancestors, skill)
            yield list(path)
            for dep in sorted(set(requires[skill])):
                yield from paths(dep, path)

        departments = dict(self.db.execute("SELECT name,parent FROM departments ORDER BY name"))
        reporting = self.ledger.rows("SELECT * FROM reporting ORDER BY agent,supervisor")

        def diagram(names, edges):
            ids = {name: f"n{i}" for i, name in enumerate(sorted(names))}
            lines = ["flowchart TD"]
            for name, node in ids.items():
                label = "".join(c if c.isalnum() else f"#{ord(c)};" for c in name)
                lines.append(f'    {node}["{label}"]')
            lines.extend(f"    {ids[a]} --> {ids[b]}" for a, b in edges)
            return "\n".join(lines)

        return {
            "departments": departments,
            "reporting": reporting,
            "department_mermaid": diagram(
                departments, [(p, c) for c, p in departments.items() if p]
            ),
            "reporting_mermaid": diagram(
                set(agents) | {a for row in reporting for a in row.values()},
                [(r["supervisor"], r["agent"]) for r in reporting],
            ),
            "direct_skills": org.agents,
            "skill_paths": {
                a: [path for skill in skills for path in paths(skill)]
                for a, skills in org.agents.items()
            },
            "tool_paths": {
                s: [[*path, t] for path in paths(s) for t in tools[path[-1]]] for s in tools
            },
            "agent_skills": agents,
            "skill_tools": tools,
        }

    def department(self, name, parent=None):
        if (
            not name.strip()
            or name == parent
            or self.db.execute(
                """WITH RECURSIVE ancestors(n) AS
            (SELECT ? UNION SELECT parent FROM departments d JOIN ancestors a ON a.n=d.name)
            SELECT 1 FROM ancestors WHERE n=?""",
                (parent, name),
            ).fetchone()
        ):
            raise ValueError("部門の階層を確認してください。")
        self.db.execute(
            "INSERT INTO departments VALUES (?,?) ON CONFLICT(name) DO UPDATE SET parent=excluded.parent",
            (name, parent),
        )

    def report_to(self, agent, supervisor):
        if (
            not {agent, supervisor} <= self.ledger.org.agents.keys()
            or self.db.execute(
                """WITH RECURSIVE bosses(n) AS
            (SELECT ? UNION SELECT supervisor FROM reporting r JOIN bosses b ON r.agent=b.n)
            SELECT 1 FROM bosses WHERE n=?""",
                (supervisor, agent),
            ).fetchone()
        ):
            raise ValueError("未登録の担当者または指揮系統の循環です。")
        self.db.execute("INSERT INTO reporting VALUES (?,?)", (agent, supervisor))

    def assign(self, project, ref, role, agent, start, end):
        key = (project, *astuple(ref), role)
        start, end = _time(start), _time(end)
        if (
            not self.confirmation(ref)
            or agent not in self.ledger.org.agents
            or start >= end
            or self.db.execute(
                """SELECT 1 FROM assignments WHERE project=? AND analysis=? AND version=? AND task=? AND role=? AND start<? AND end>?""",
                (*key, end, start),
            ).fetchone()
        ):
            raise OnHold("タスクの確認、担当者または割当期間を確認してください。")
        self.db.execute(
            "INSERT INTO assignments VALUES (?,?,?,?,?,?,?,?)", (*key, agent, start, end)
        )

    def resolve(self, project, ref, role, at, *, independent=False, contributors=None):
        key = (project, *astuple(ref), role)
        at = _time(at)
        row = self.db.execute(
            "SELECT agent FROM assignments WHERE project=? AND analysis=? AND version=? AND task=? AND role=? AND start<=? AND end>?",
            (*key, at, at),
        ).fetchone()
        if not row or not self.confirmation(ref):
            raise OnHold("確認済みの有効な割当てがありません。")
        agent = row[0]
        if independent and (not contributors or agent in contributors):
            raise OnHold("独立性を確認できません。")
        require(self.check, agent, "qualified", key)
        require(self.check, agent, "execute", key)
        return agent
