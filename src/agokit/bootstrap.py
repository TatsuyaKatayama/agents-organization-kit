"""Trusted management-side setup. Remote agents never receive ledger access."""

import asyncio
import hashlib
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import uuid4

from . import delivery, hosts, probes
from .budgets import BudgetManager
from .configuration import load_version, verify
from .connections import ConstructionApprovals, audit, configuration_lock
from .deployment import Deployment
from .execution import OnHold
from .intake import claim_file
from .ledger import connect, now, read_only
from .planning import fingerprint
from .setup import SetupService, _check_idle, _plan


def require(ok, reason):
    if not ok:
        raise OnHold(reason)


def guard(db, owner=None):
    active = None
    if db.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='construction'"
    ).fetchone():
        active = db.db.execute("SELECT owner FROM construction").fetchone()
    require((active[0] if active else None) == owner, "構築中または構築記録が失効しました")


def ssh(profile, script, digest, timeout=600):
    """Run only a host-approved byte sequence, without requiring Python or a project."""
    require(hashlib.sha256(script).hexdigest() == digest, "手順版の不一致")
    argv, _ = hosts.launch(profile, ["sh"], "probe")
    argv[-1] = "exec /bin/sh -eu -s"
    return subprocess.run(
        argv, input=script, timeout=timeout, capture_output=True, check=True
    ).stdout


DIAG = b"uname -sm; id -u; df -Pk .; command -v python3 || :; command -v sftp || :"


def diagnose(profile):
    return ssh(profile, DIAG, hashlib.sha256(DIAG).hexdigest(), 30).decode()


@dataclass(frozen=True)
class Requirement:
    phase: str
    deployment: str
    name: str
    version: str
    acceptance: str
    limit: str
    procedure: str

    @property
    def sha256(self):
        return self.procedure


class Bootstrap:
    def __init__(
        self,
        org,
        candidate,
        project,
        contract,
        machines,
        requirements,
        driver,
        expires,
        workers=2,
        *,
        recovery_policy=None,
        workspace_roles=None,
        policy_id=None,
        connections=None,
    ):
        self.org = org
        self.key = candidate
        self.project = project
        self.contract = contract
        self.machines = dict(machines)
        self.items = tuple(requirements)
        self.driver = driver
        self.connections = connections
        self._recoverable = set()
        self.recovery_policy = recovery_policy
        self.policy_id = policy_id
        self.workspace_roles = None if workspace_roles is None else dict(workspace_roles)
        if workspace_roles is not None:
            require(
                set(workspace_roles) == set(machines)
                and all(v in ("read", "submit") for v in workspace_roles.values()),
                "全配置の共有権限が必要です",
            )
        require(not recovery_policy or policy_id, "復旧方針の版を確認してください")
        self.expires = expires
        self.workers = workers
        self.staged = {}
        require(workers >= 1 and machines and self.items, "構築対象が必要です")
        for r in self.items:
            require(
                r.phase in ("base", "common", "individual")
                and r.deployment in machines
                and all(isinstance(x, str) and x.strip() for x in asdict(r).values()),
                "要件が不正です",
            )
        self.digest = self._digest()

    def _digest(self):
        return fingerprint(
            [
                self.key,
                self.project,
                self.contract,
                self.machines,
                [asdict(r) for r in self.items],
                self.expires.isoformat(),
                self.workers,
                *(
                    [self.workspace_roles, self.policy_id]
                    if self.workspace_roles is not None or self.policy_id
                    else []
                ),
            ]
        )

    def current(self):
        require(self.digest == self._digest() and datetime.now(UTC) < self.expires, "構築期限切れ")
        with read_only(self.org) as db:
            guard(db, self.owner)
        verify(self.version.root, self.version.root.name)

    def agent(self, target, item, token):
        require(self.driver.isolated(target, item) is True, "権限隔離を確認できません")
        message = target.prompt(
            "構築専用。指定された専用環境内だけで調査・導入。昇格・認証操作禁止。成功時のみAGOKIT_OKと回答。"
            + str(asdict(item))
            + " 仮配置先 "
            + self.staged[target.name]
        )

        def mark(client, text):
            with connect(self.org) as db:
                guard(db, self.owner)
                require(datetime.now(UTC) < self.expires, "構築期限切れ")
                client.usage["characters"] = client.meter.begin(
                    db, target.name, token, self.project, text
                )
            return self.org, token

        return asyncio.run(probes.probe(target, "prompt", mark, setup_text=message))

    def change(self, target, item, agent, *, receipt=None):
        self.current()
        require(self.driver.checkpoint(self.owner, target, item) is True, "変更前記録が必要です")
        event = "build-" + uuid4().hex
        if agent:
            require(self.driver.isolated(target, item) is True, "担当環境が未隔離です")
        with connect(self.org) as db:
            guard(db, self.owner)
            BudgetManager(db).reserve(
                event, self.contract, self.project, {"operations": 1}, guaranteed={"operations"}
            )
            db.db.execute(
                "INSERT INTO construction_events VALUES(?,?,?,?,?,?,?)",
                (
                    event,
                    self.owner,
                    target.name,
                    item.name,
                    "agent" if agent else "standard",
                    "pending",
                    now(),
                ),
            )
        if receipt is not None:
            receipt.update(session=event + "-acp", reservation=event, resources={"operations": 1})
        outcome = (
            ("ok" if self.agent(target, item, event + "-acp") else "hold")
            if agent
            else self.driver.install(target, item)
        )
        require(outcome in ("ok", "recoverable", "hold"), "結果不明")
        with connect(self.org) as db:
            charge = db.db.execute(
                "SELECT state FROM spending WHERE id=?", (event + "-acp",)
            ).fetchone()
            require(not charge or charge[0] == "closed", "ACP消費を照合してください")
            BudgetManager(db).settle(event, {"operations": 1}, "bootstrap")
            db.db.execute("UPDATE construction_events SET state=? WHERE event=?", (outcome, event))
        return outcome

    def reconnect(self, machine, item, session):
        require(self.connections is not None, "接続ドライバーが必要です")
        if (
            item not in self.items
            or item.phase != "common"
            or self.machines[item.deployment] != machine
            or self.digest != self._digest()
        ):
            return {"decision": "hold", "reason": "denied"}
        return self.connections.reconnect(machine, item, session, ConstructionApprovals(self.org))

    def cancel(self, machine, item, session, connection_id):
        require(self.connections is not None, "接続ドライバーが必要です")
        return self.connections.cancel(machine, item, session, connection_id)

    def delegate_recovery(self, target, item, *, locked=False):
        require(
            item in self._recoverable
            and item.phase == "common"
            and item in self.items
            and target.name == item.deployment,
            "復旧対象の不一致",
        )
        self._recoverable.remove(item)
        started = now()
        evidence = {
            "deployment": target.name,
            "item": item.name,
            "version": item.version,
            "sha256": item.sha256,
            "procedure": item.procedure,
            "machine": self.machines[item.deployment],
            "lock": "acquired" if locked else "unconfirmed",
            "session": None,
            "resources": {},
            "reason": "pending",
            "contract": self.contract,
            "project": self.project,
            "owner": self.owner,
            "inspector": "driver",
            "online": False,
            "result": "hold",
        }
        try:
            evidence["inspection"] = self.driver.inspect(target, item)
            evidence["checked"] = now()
            require(evidence["inspection"] == "missing", "未導入の確認が必要です")
            require(self.recovery_policy is not None, "復旧方針がありません")
            grant = self.recovery_policy(target, item)
            require(isinstance(grant, dict), "復旧の許可がありません")
            evidence["grant"] = {
                k: grant.get(k)
                for k in (
                    "deployment",
                    "expires",
                    "revoked",
                    "procedure",
                    "operation",
                    "version",
                    "evidence",
                )
            }
            end = datetime.fromisoformat(grant.get("expires") or "")
            require(
                end.tzinfo is not None
                and end > datetime.now(UTC)
                and grant.get("deployment") == target.name
                and grant.get("operation") == "install"
                and grant.get("revoked") is False
                and grant.get("version") == item.version
                and grant.get("procedure") == item.procedure
                and grant.get("evidence"),
                "復旧権限の範囲外です",
            )
            evidence["online"] = asyncio.run(probes.probe(target, "connect", None)) is True
            require(evidence["online"], "復旧担当の在席未確認")
            self.current()
            require(
                self.recovery_policy(target, item) == evidence["grant"] and end > datetime.now(UTC),
                "復旧許可が失効しました",
            )
            require(locked, "排他未確認")
            evidence["result"] = self.change(target, item, True, receipt=evidence)
            evidence["reason"] = evidence["result"]
            return evidence["result"]
        except (ValueError, TypeError, RuntimeError, OSError, KeyError) as exc:
            evidence["reason"] = str(exc) if isinstance(exc, OnHold) else type(exc).__name__
            raise OnHold("復旧担当・許可を確認してください") from exc
        finally:
            audit(self.org, "recovery", started, **evidence)

    def ensure(self, target, item):
        if item.phase != "common":
            return self._ensure(target, item)
        machine = self.machines[item.deployment]
        started = now()
        locked = False
        try:
            with configuration_lock(self.org, machine, item.name):
                locked = True
                event = uuid4().hex
                record = "common:" + json.dumps(
                    {
                        "version": item.version,
                        "sha256": item.sha256,
                        "expires": self.expires.isoformat(),
                        "plan": self.digest,
                    }
                )
                with connect(self.org) as db:
                    guard(db, self.owner)
                    db.db.execute(
                        "INSERT INTO construction_events VALUES(?,?,?,?,?,?,?)",
                        (event, self.owner, machine, item.name, record, "hold", now()),
                    )
                self._ensure(target, item, locked=True)
                self.current()
                with connect(self.org) as db:
                    guard(db, self.owner)
                    db.db.execute(
                        "UPDATE construction_events SET state='ok' WHERE event=?", (event,)
                    )
        except TimeoutError:
            raise
        except OSError as exc:
            audit(
                self.org,
                "common",
                started,
                machine=machine,
                item=item.name,
                lock="acquired" if locked else "conflict",
                reason=type(exc).__name__,
            )
            raise OnHold("共通導入の競合または入出力エラー") from exc

    def _ensure(self, target, item, *, locked=False):
        state = self.driver.inspect(target, item)
        if state == "ok":
            return
        require(state == "missing", "環境・権限・容量を確認してください")
        result = self.change(target, item, item.phase == "individual")
        if result == "recoverable" and item.phase == "common":
            state = self.driver.inspect(target, item)
            if state == "ok":
                return
            require(state == "missing", "共通導入の状態が不明です")
            self._recoverable.add(item)
            result = self.delegate_recovery(target, item, locked=locked)
        require(
            result == "ok" and self.driver.inspect(target, item) == "ok", "導入の検収が必要です"
        )

    def child(self, machine, through="individual"):
        self.current()
        names = [n for n, m in self.machines.items() if m == machine]
        for name in names:
            target = self.targets[name]
            if target.remote:
                require(
                    self.driver.environment(target, diagnose(target.remote)) is True,
                    "未対応環境です",
                )
            if through == "diagnose":
                continue
            for r in self.items:
                if r.deployment == name and r.phase == "base":
                    self.ensure(target, r)
            self.current()
            if through == "base":
                continue
            target = Deployment.load(self.version, name)
            self.targets[name] = target
            require(asyncio.run(probes.probe(target, "connect", None)), "構築用接続に失敗しました")
            self.current()
            if through == "connect":
                continue
            self.staged[name] = delivery._transfer(self.version, target, apply=True, stage=True)
        if through in ("diagnose", "base", "connect", "definitions"):
            return
        for phase in ("common", "individual"):
            for r in self.items:
                if r.deployment in names and r.phase == phase:
                    self.ensure(self.targets[r.deployment], r)

            if through == phase:
                return

    def stage(self, approved, through, *, machine=None, finish=False):
        """Verify earlier stages again, only installing missing requirements."""
        require(
            through
            in ("diagnose", "base", "connect", "definitions", "common", "individual", "test"),
            "未知の段階",
        )
        require(
            machine is None or (machine in self.machines.values() and through != "test"),
            "検証は全配置を指定してください",
        )
        require(
            not finish
            or (machine is None and through == "common" and self.workspace_roles is not None),
            "全配置の共通段階を確認してください",
        )
        return self._run(approved, through, machine, finish=finish)

    def run(self, approved):
        return self._run(approved, "apply", None)

    def _run(self, approved, through, machine, *, finish=False):
        with claim_file(self.org, "bootstrap"):
            require(
                approved == self.digest == self._digest() and datetime.now(UTC) < self.expires,
                "計画未承認または期限切れ",
            )
            with connect(self.org) as db:
                plan = _plan(db, self.key)
                _check_idle(db, plan)
                require(not plan["approved"], "適用済み")
                self.version = load_version(self.org.base, plan["config"])

                require(
                    set(self.machines) == set(json.loads(plan["report"])["deployments"]),
                    "全配置を指定してください",
                )
                self.targets = {
                    n: Deployment.load(self.version, n, resolve=False) for n in self.machines
                }
                hosts_seen = {}
                for name, target in self.targets.items():
                    identity = (
                        target.remote["address"]
                        if target.remote
                        else delivery.wsl.distribution(target.command) or "local"
                    )
                    require(
                        hosts_seen.setdefault(identity, self.machines[name]) == self.machines[name],
                        "同一環境に複数マシンIDがあります",
                    )
                common = [
                    (self.machines[r.deployment], r.name) for r in self.items if r.phase == "common"
                ]
                require(len(common) == len(set(common)), "共通要件が重複しています")
                require(all(t.delivery for t in self.targets.values()), "配布設定が必要です")
                db.db.execute(
                    "CREATE TABLE IF NOT EXISTS construction(id INTEGER PRIMARY KEY CHECK(id=1), owner TEXT, digest TEXT)"
                )
                db.db.execute(
                    "CREATE TABLE IF NOT EXISTS construction_events(event TEXT PRIMARY KEY,owner TEXT,deployment TEXT,item TEXT,actor TEXT,state TEXT,at TEXT)"
                )
                db.db.execute(
                    "INSERT OR IGNORE INTO construction VALUES(1,?,?)", (uuid4().hex, approved)
                )
                self.owner, digest = db.db.execute(
                    "SELECT owner,digest FROM construction"
                ).fetchone()
                require(digest == approved, "別の構築が未完了です")
                require(
                    not db.db.execute(
                        "SELECT 1 FROM construction_events WHERE state='pending'"
                    ).fetchone(),
                    "結果不明の操作を照合してください",
                )
            self.current()
            with ThreadPoolExecutor(max_workers=self.workers) as pool:
                targets = [machine] if machine is not None else sorted(set(self.machines.values()))
                list(pool.map(lambda m: self.child(m, through), targets))
            result = {"plan": approved, "through": through, "machines": targets, "applied": False}
            if self.workspace_roles is not None and through in (
                "common",
                "individual",
                "test",
                "apply",
            ):
                for name, mode in self.workspace_roles.items():
                    if self.machines[name] in targets:
                        self._trial(name, mode)
            if finish:
                self.current()
                with connect(self.org) as db:
                    guard(db, self.owner)
                    require(
                        not db.db.execute(
                            "SELECT 1 FROM construction_events WHERE owner=? AND state='pending'",
                            (self.owner,),
                        ).fetchone(),
                        "未照合の構築操作があります",
                    )
                    db.db.execute("DELETE FROM construction WHERE owner=?", (self.owner,))
                result["finished"] = True
            if through not in ("test", "apply"):
                return result
            service = SetupService(self.org)
            for name in self.machines:
                self.current()
                delivery.distribute(self.org, name, self.key, True)
                require(service.test(self.key, name, "connect", None)["ok"], "ACP接続試験失敗")
            for r in self.items:
                require(
                    self.driver.inspect(self.targets[r.deployment], r) == "ok",
                    "適用前の再検査に失敗",
                )
            require(self.driver.sharing(self.targets) is True, "共有の権限検査に失敗")
            self.current()
            if through == "test":
                return result
            from contextlib import ExitStack

            with ExitStack() as locks:
                for locked_machine, name in sorted(set(common)):
                    try:
                        locks.enter_context(configuration_lock(self.org, locked_machine, name))
                    except OSError as exc:
                        raise OnHold("構成適用と再接続が競合しています") from exc
                return service._apply(self.key, self.owner)

    def _trial(self, name, mode):
        self.current()
        event = uuid4().hex
        with connect(self.org) as db:
            guard(db, self.owner)
            prior = db.db.execute(
                "SELECT state FROM construction_events WHERE owner=? AND deployment=? "
                "AND item=? AND actor='workspace' ORDER BY rowid DESC LIMIT 1",
                (self.owner, name, mode),
            ).fetchone()
            if prior and prior[0] == "ok":
                return
            db.db.execute(
                "INSERT INTO construction_events VALUES(?,?,?,?,?,?,?)",
                (event, self.owner, name, mode, "workspace", "pending", now()),
            )
        try:
            result = asyncio.run(
                probes.probe_workspace(
                    self.org, self.targets[name], self.project, event, read_only=mode == "read"
                )
            )
        except (OSError, ValueError, RuntimeError, OnHold) as exc:
            result = {"decision": "hold", "reason": type(exc).__name__}
        ok = (
            result.get("decision") == "pass"
            and result.get("trial") == event
            and result.get("actor") == name
        )
        with connect(self.org) as db:
            guard(db, self.owner)
            db.db.execute(
                "UPDATE construction_events SET state=? WHERE event=?",
                ("ok" if ok else "hold", event),
            )
        require(ok, "共有疎通が未確認です: " + name + " " + str(result.get("reason", "")))

    def recover(self, approved, evidence, *, abort=False):
        """Administrator attests actual outcomes after rechecking machines and charges."""
        require(approved == self.digest and evidence.strip(), "復旧根拠が必要です")
        with claim_file(self.org, "bootstrap"):
            with connect(self.org) as db:
                owner = self._reconcile(db, approved, evidence)
            if abort:
                require(self.driver.rollback(owner) is True, "旧版の復元が必要です")
                require(self.driver.restored() is True, "旧版の復旧を確認してください")
                with connect(self.org) as db:
                    guard(db, owner)
                    db.db.execute(
                        "UPDATE construction_events SET state='revoked' WHERE owner=? AND actor LIKE 'common:%'",
                        (owner,),
                    )
                    db.db.execute("DELETE FROM construction WHERE owner=?", (owner,))

    def _reconcile(self, db, approved, evidence):
        row = db.db.execute("SELECT owner,digest FROM construction").fetchone()
        require(row and row["digest"] == approved, "対象計画が違います")
        db.db.execute(
            "CREATE TABLE IF NOT EXISTS construction_recovery(owner TEXT,evidence TEXT,at TEXT)"
        )
        for (event,) in db.db.execute(
            "SELECT event FROM construction_events WHERE owner=? AND state='pending'",
            (row["owner"],),
        ).fetchall():
            if db.db.execute(
                "SELECT 1 FROM construction_events WHERE event=? AND actor='workspace'", (event,)
            ).fetchone():
                db.db.execute("UPDATE construction_events SET state='hold' WHERE event=?", (event,))
                continue
            budget = BudgetManager(db)
            charge = db.db.execute(
                "SELECT state FROM spending WHERE id=?", (event + "-acp",)
            ).fetchone()
            require(not charge or charge[0] == "closed", "ACP消費を先に照合してください")
            budget.settle(event, {"operations": 1}, "recovery")
            db.db.execute("UPDATE construction_events SET state='checked' WHERE event=?", (event,))
        db.db.execute(
            "INSERT INTO construction_recovery VALUES(?,?,?)", (row["owner"], evidence, now())
        )
        return row["owner"]


class ScriptDriver:
    """Administrator-owned scripts. No agent output is used as a command."""

    def __init__(self, scripts, *, isolated, sharing, restored, environment, checkpoint, rollback):
        self.checkpoint = checkpoint
        self.rollback = rollback
        self.scripts = dict(scripts)
        self.isolated = isolated
        self.sharing = sharing
        self.restored = restored
        self.environment = environment

    @staticmethod
    def pin(check, install=b""):
        return fingerprint([hashlib.sha256(b).hexdigest() for b in (check, install)])

    def _run(self, target, item, install):
        pair = self.scripts[item.procedure]
        require(self.pin(*pair) == item.procedure, "手順のハッシュが不一致です")
        script = pair[int(install)]
        require(bool(script), "承認手順なし")
        if target.remote:
            data = ssh(target.remote, script, hashlib.sha256(script).hexdigest())
        else:
            import sys

            command = (
                [*target.command[:4], "/bin/sh", "-eu", "-s"]
                if delivery.wsl.distribution(target.command)
                else [sys.executable, "-I", "-"]
            )
            data = subprocess.run(
                command,
                input=script,
                check=True,
                capture_output=True,
                timeout=600,
            ).stdout
        return data.decode().strip()

    def inspect(self, target, item):
        return self._run(target, item, False)

    def install(self, target, item):
        require(item.phase != "individual", "個別導入は担当者が行います")
        return self._run(target, item, True)
