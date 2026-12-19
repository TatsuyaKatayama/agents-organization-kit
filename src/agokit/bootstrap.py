"""Trusted management-side setup. Remote agents never receive ledger access."""

import asyncio
import hashlib
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import uuid4

from . import delivery, hosts, probes
from .budgets import BudgetManager
from .configuration import load_version, verify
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


class Bootstrap:
    def __init__(
        self, org, candidate, project, contract, machines, requirements, driver, expires, workers=2
    ):
        self.org = org
        self.key = candidate
        self.project = project
        self.contract = contract
        self.machines = dict(machines)
        self.items = tuple(requirements)
        self.driver = driver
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

    def change(self, target, item, agent):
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

    def ensure(self, target, item):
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
            result = self.change(target, item, True)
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

    def stage(self, approved, through, *, machine=None):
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
        return self._run(approved, through, machine)

    def run(self, approved):
        return self._run(approved, "apply", None)

    def _run(self, approved, through, machine):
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
                import json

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
            return service._apply(self.key, self.owner)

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
