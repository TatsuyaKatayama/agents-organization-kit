"""Immutable design alternatives and effective assignments for a confirmed analysis."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from .execution import OnHold, TaskRef, VersionRef
from .ledger import now
from .mediation import require

PARAMETERS = (
    "職務の専門化",
    "行動の公式化",
    "訓練と教化",
    "部門編成",
    "部門規模",
    "計画・統制",
    "連絡調整手段",
    "垂直的分権化",
    "水平的分権化",
)


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("空でない文字列が必要です。")
    return value


class DesignStore:
    """Part of OrganizationManager. Drafts are immutable, adoption is append-only."""

    def save_organization_design(
        self,
        name,
        revision,
        analysis,
        version,
        *,
        situation,
        parameters,
        roles,
        independent=(),
        resources=None,
    ):
        for field in (name, revision, analysis, version, situation):
            text(field)
        if set(parameters) - set(PARAMETERS):
            raise ValueError("未知の設計パラメータです。")
        for item in parameters.values():
            if set(item) == {"choice", "reason"}:
                text(item["choice"])
                text(item["reason"])
            elif set(item) == {"hold"}:
                text(item["hold"])
            else:
                raise ValueError("選択と理由、または保留条件を指定してください。")
        for role, entry in roles.items():
            text(role)
            if set(entry) - {
                "tasks",
                "agent",
                "deployment",
                "features",
                "approver",
                "model",
                "series",
                "verify",
            }:
                raise ValueError("未知の役割設定です。")
            for key in ("tasks", "features"):
                values = entry.get(key, [])
                if not isinstance(values, list) or any(not text(v) for v in values):
                    raise ValueError("タスク・能力を一覧で指定してください。")
            for key in ("agent", "deployment", "model", "series"):
                if key in entry:
                    text(entry[key])
            for key in ("approver", "verify"):
                if type(entry.get(key, False)) is not bool:
                    raise ValueError("決裁・検証区分が不正です。")
        for pair in independent:
            if (
                not isinstance(pair, (list, tuple))
                or len(pair) != 2
                or not set(pair) <= roles.keys()
            ):
                raise ValueError("兼任禁止の役割対が不正です。")
        body = {
            "situation": situation,
            "parameters": parameters,
            "roles": roles,
            "independent": independent,
        }
        if resources is not None:
            from .resource_plans import validate

            validate(resources, roles)
            body["resources"] = resources
        self.db.execute(
            "INSERT INTO organization_designs VALUES (?,?,?,?,?)",
            (name, revision, analysis, version, json.dumps(body, ensure_ascii=False)),
        )
        return self.validate_organization_design(name, revision)

    def list_organization_designs(self, analysis, version):
        return self.ledger.rows(
            "SELECT name,revision FROM organization_designs WHERE analysis=? AND version=? ORDER BY name,revision",
            analysis,
            version,
        )

    def get_organization_design(self, name, revision):
        row = self.db.execute(
            "SELECT * FROM organization_designs WHERE name=? AND revision=?", (name, revision)
        ).fetchone()
        if not row:
            raise ValueError("設計案がありません。")
        return {k: row[k] for k in ("name", "revision", "analysis", "version")} | json.loads(
            row["body"]
        )

    def get_task_coverage(self, name, revision):
        d = self.get_organization_design(name, revision)
        tasks = {
            r[0]
            for r in self.db.execute(
                "SELECT task FROM task_analysis WHERE analysis=? AND version=?",
                (d["analysis"], d["version"]),
            )
        }
        if not tasks:
            raise ValueError("業務分析がありません。")
        roles = d["roles"]
        coverage = {
            t: [k for k, r in roles.items() if t in r.get("tasks", [])] for t in sorted(tasks)
        }
        return {
            "coverage": coverage,
            "unknown": sorted({t for r in roles.values() for t in r.get("tasks", [])} - tasks),
            "unassigned": [t for t, v in coverage.items() if not v],
            "missing_agent": [
                k for k, r in roles.items() if r.get("agent") not in self.ledger.org.agents
            ],
            "missing_approver": [
                t for t, v in coverage.items() if not any(roles[k].get("approver") for k in v)
            ],
            "conflicts": [
                [a, b]
                for a, b in d["independent"]
                if roles[a].get("agent") and roles[a]["agent"] == roles[b].get("agent")
            ],
            "unconfirmed": [
                t
                for t in sorted(tasks)
                if not self.confirmation(TaskRef(d["analysis"], d["version"], t))
            ],
        }

    def validate_organization_design(self, name, revision):
        d = self.get_organization_design(name, revision)
        params = d["parameters"]
        result = self.get_task_coverage(name, revision)
        result["missing"] = [p for p in PARAMETERS if p not in params]
        result["pending"] = [p for p in PARAMETERS if "hold" in params.get(p, {})]
        result["ready"] = not any(v for k, v in result.items() if k != "coverage")
        return result

    def compare_designs(self, *keys, project=None):
        designs = [self.get_organization_design(*k) for k in keys]
        if len(set(keys)) < 2 or len({(d["analysis"], d["version"]) for d in designs}) != 1:
            raise ValueError("同一の分析版に対する異なる案を指定してください。")
        from .resource_plans import alternatives

        checks = [self.validate_organization_design(*k) for k in keys]
        return {
            **(alternatives(self.ledger, project, designs, checks) if project is not None else {}),
            "designs": designs,
            "checks": checks,
            "differences": {
                p: values
                for p in PARAMETERS
                if (values := [d["parameters"].get(p) for d in designs])
                and any(v != values[0] for v in values)
            },
        }

    def adopt(self, project, name, revision, actor, reason):
        require(self.check, actor, "adopt", (project, name, revision))
        checks = self.validate_organization_design(name, revision)
        if not checks["ready"]:
            raise OnHold("設計案の不足・保留・兼任制限を確認してください。")
        d = self.get_organization_design(name, revision)
        from .budgets import BudgetManager
        from .resource_plans import assess

        plan = assess(self.ledger, project, d)
        if plan or BudgetManager(self.ledger).active_plan(project):
            require(self.check, actor, "budget_allocate", (project, name, revision, plan))
        for t in checks["coverage"]:
            self.link(
                TaskRef(d["analysis"], d["version"], t),
                "decision",
                VersionRef("design", name, revision),
            )
        adoption = self.db.execute(
            "INSERT INTO adoptions(project,name,revision,actor,reason,at) VALUES (?,?,?,?,?,?)",
            (project, name, revision, actor, text(reason), now()),
        ).lastrowid

        self.db.execute("DELETE FROM allocations WHERE project=?", (project,))
        self.db.executemany(
            "INSERT INTO allocations VALUES(?,?,?,?)",
            ((project, key, total, adoption) for key, total in plan.get("shares", {}).items()),
        )
        return adoption

    def adoption_history(self, project):
        return self.ledger.rows("SELECT * FROM adoptions WHERE project=? ORDER BY id", project)


@dataclass(frozen=True)
class ProjectRoute:
    project: str
    adoption: int
    task: TaskRef
    check: object
    artifacts: tuple[int, ...] = ()
    purpose: str = "execute"
    pinned: tuple = ()

    @classmethod
    def current(cls, ledger, project, task_id, check, artifacts=(), purpose="execute"):
        row = ledger.db.execute(
            """SELECT a.id,d.analysis,d.version FROM adoptions a JOIN organization_designs d
            ON a.name=d.name AND a.revision=d.revision WHERE a.project=? ORDER BY a.id DESC LIMIT 1""",
            (project,),
        ).fetchone()
        if not row:
            return None
        if not check or not task_id:
            raise OnHold("採用案の対象タスクと権限判定が必要です。")
        from .requirements import RequirementManager

        task = TaskRef(row[1], row[2], task_id)
        _, pinned = RequirementManager(ledger, check).resolve(project, task, text(purpose))
        return cls(project, row[0], task, check, tuple(artifacts), purpose, pinned)

    def design(self, ledger):
        from .planning import OrganizationManager

        manager = OrganizationManager(ledger, self.check)
        current = manager.adoption_history(self.project)[-1]
        if current["id"] != self.adoption or not manager.confirmation(self.task):
            raise OnHold("採用版またはタスク確認が変更されています。")
        d = manager.get_organization_design(current["name"], current["revision"])
        if not any(self.task.task_id in r.get("tasks", []) for r in d["roles"].values()):
            raise OnHold("設計案に対象タスクがありません。")
        return d

    def verify_approver(self, ledger, team):
        role = team.approver
        r = self.design(ledger)["roles"].get(role, {})
        if (
            not r.get("approver")
            or self.task.task_id not in r["tasks"]
            or r["agent"] != team.agent(ledger.org, role)
        ):
            raise OnHold("採用案とチームの決裁担当が一致しません。")

    def resolve(self, ledger, role, default):
        from .planning import OrganizationManager
        from .runtime import DeploymentManager

        d = self.design(ledger)
        roles = d["roles"]
        r = roles.get(role, {})
        if self.task.task_id not in r.get("tasks", []):
            raise OnHold("案件の役割にタスクが割り当てられていません。")
        from .requirements import RequirementManager

        rules, _ = RequirementManager(ledger, self.check).resolve(
            self.project, self.task, self.purpose, pinned=self.pinned
        )
        contributors = set()
        independent = r.get("verify", False) or rules.get("independent", False)
        if independent:
            for key in self.artifacts:
                item = ledger.db.execute(
                    "SELECT project,author FROM artifacts WHERE id=?", (key,)
                ).fetchone()
                if not item or item[0] != self.project:
                    raise OnHold("検証対象の作成履歴が不明です。")
                contributors.add(item[1])
        manager = OrganizationManager(ledger, self.check)
        agent = manager.resolve(
            self.project,
            self.task,
            role,
            datetime.now(UTC),
            independent=independent,
            contributors=contributors,
        )
        if agent != r["agent"]:
            raise OnHold("採用案と実担当が一致しません。")
        for key, value in rules.items():
            require(
                self.check,
                agent,
                "requirement",
                (self.project, self.task, self.purpose, key, value),
            )
        name = r.get("deployment", default)
        require(self.check, agent, "deployment", (self.project, self.task, role, name))
        m = DeploymentManager(ledger, self.check)
        target = m.select(
            agent, name, r.get("features", []), model=r.get("model"), series=r.get("series")
        )
        if not m.current(target):
            raise OnHold("案件の配置を有効化してください。")
        return target

    def verify(self, ledger, role, target):
        selected = self.resolve(ledger, role, target.name)
        if (
            selected.summary()["revision"] != target.summary()["revision"]
            or selected.name != target.name
        ):
            raise OnHold("送信先と案件の指定配置が異なります。")

    def refs(self, ledger):
        d = self.design(ledger)
        return (
            *self.pinned,
            VersionRef("design", d["name"], d["revision"]),
            VersionRef("adoption", self.project, str(self.adoption)),
        )


def require_route(ledger, project, route):
    if route is not None:
        if route.project != project:
            raise OnHold("別案件の実行情報です。")
        route.design(ledger)
    elif (
        ledger.version >= 11
        and ledger.db.execute("SELECT 1 FROM adoptions WHERE project=?", (project,)).fetchone()
    ):
        raise OnHold("採用済みの案件にはタスク指定が必要です。")
