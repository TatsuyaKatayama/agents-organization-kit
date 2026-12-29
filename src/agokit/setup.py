"""Prepare and approve organization versions. Never launch a runtime during planning."""

import asyncio
import json
import socket
from pathlib import Path
from uuid import uuid4

from . import delivery, probes
from .configuration import files, hashes, load_version, snapshot, verify
from .deployment import Deployment
from .execution import Access, OnHold
from .intake import claim_file, recover
from .ledger import connect, now, read_only
from .operations import OperationService, check_construction
from .organization import Organization, initialize
from .planning import canonical, fingerprint
from .runtime import DeploymentManager
from .workflows import Team


def _test_actions(name, key, needs_delivery):
    args = f"{name} --candidate {key}"
    if needs_delivery:
        preview = f"agokit deployment distribute {args}"
        yield preview
        yield preview + " --apply"
        return
    yield f"agokit deployment test {args} --connect"


def _plan(ledger, key):
    row = ledger.db.execute("SELECT * FROM setup_plans WHERE id=?", (key,)).fetchone()
    if not row:
        raise ValueError("組織の候補 ID を確認してください。")
    return row


def _latest(ledger, key, name):
    return ledger.db.execute(
        "SELECT * FROM setup_tests WHERE plan=? AND deployment=? ORDER BY rowid DESC LIMIT 1",
        (key, name),
    ).fetchone()


def _connection(target):
    """Role prose and skill bodies do not affect the connection contract."""
    config = {**vars(target), "instructions": None}
    if not target.delivery:
        return fingerprint(config)
    role_files = {
        "AGENTS.md",
        "CLAUDE.md",
        f"agents/{target.agent}.md",
        f".kiro/agents/agokit-{target.agent}.json",
    }
    manifest = {
        path: None if path.endswith("/SKILL.md") or path in role_files else value
        for path, value in target.delivery["manifest"].items()
    }
    return fingerprint(
        {
            **config,
            "skills": list(target.skills),
            "delivery": {**target.delivery, "manifest": manifest},
        }
    )


def _reuse(ledger, previous, target):
    if not previous:
        return {}
    row = ledger.db.execute(
        """SELECT m.revision,m.test_id,t.at,t.state,c.error FROM managed_targets m
        JOIN setup_tests t ON t.id=m.test_id AND t.deployment=m.name
        LEFT JOIN machine_checks c ON c.name=m.name
        WHERE m.name=? AND m.config=?""",
        (target.name, previous.root.name),
    ).fetchone()
    if not row or row["error"] or row["state"] != "passed":
        return {}
    try:
        old = Deployment.load(previous, target.name, resolve=False)
        if _connection(old) != _connection(target):
            return {}
    except (OSError, ValueError):
        return {}
    result = {"base_revision": row["revision"]}
    if target.delivery and old.delivery == target.delivery:
        result["reuse_delivery"] = True
    if delivery.fresh(row["at"]):
        result["reuse_test"] = row["test_id"]
    return result


def _evidence(ledger, key, name, info):
    current = _latest(ledger, key, name)
    if current is not None or not info.get("reuse_test"):
        return current
    if (
        info["delivery"]
        and not info.get("reuse_delivery")
        and not delivery.delivered(ledger, key, name)
    ):
        return None
    return ledger.db.execute(
        """SELECT t.* FROM setup_tests t JOIN managed_targets m ON m.test_id=t.id
        WHERE t.id=? AND m.name=? AND m.revision=? AND t.state='passed'""",
        (info["reuse_test"], name, info["base_revision"]),
    ).fetchone()


def _check_idle(ledger, plan):
    row = OperationService(ledger).row()
    if row and row["state"] != "closed":
        from .service_worker import can_reload

        changes = json.loads(plan["report"])["changes"]

        def reloadable(path):
            if path.startswith("agents/"):
                # A role edit can be reloaded, adding/removing a role requires a closed intake.
                return all(
                    (ledger.org.base / ".agokit" / "versions" / version / path).is_file()
                    for version in (row["config"], plan["config"])
                )
            return path.startswith(("workflows/", "skills/"))

        if not (
            row["state"] == "open"
            and changes
            and all(reloadable(p) for p in changes)
            and can_reload(ledger.db, row["generation"])
        ):
            raise OnHold("適用前に agokit stop で受付を終了してください。")
    if (row["revision"] if row else 0) != plan["base_revision"]:
        raise OnHold("受付状態が変わりました。setup で候補を再取得してください。")
    for table, condition in (
        ("operation_calls", "state IN ('reserved','sending','unknown')"),
        ("setup_tests", "state IN ('reserved','sending','unknown')"),
        ("jobs", "state IN ('running','unknown')"),
        ("acp_runs", "stop_reason IS NULL"),
        ("invocations", "state='unknown'"),
        ("approval_uses", "state='unknown'"),
        ("external_work", "state NOT IN ('finished','stopped')"),
    ):
        if ledger.db.execute(f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1").fetchone():
            raise OnHold("実行中または未照合の処理があります。")


class SetupService:
    def __init__(self, org):
        self.org = org

    def plan(self):
        candidate, manifest, held = snapshot(self.org)
        digest = candidate.root.name
        targets = {}
        native = {}
        definitions = {}
        for path in sorted((candidate.root / "deployments").glob("*.yaml")):
            target = Deployment.load(candidate, path.stem, resolve=False)
            definitions[path.stem] = target
            if target.native:
                native[target.name] = fingerprint(target.delivery)
            targets[target.name] = {
                "agent": target.agent,
                "host": target.summary()["host"],
                "runtime": target.runtime,
                "model": target.model,
                "delivery": bool(target.delivery),
                **target.harness_summary(),
            }
        teams = {}
        for path in sorted((candidate.root / "teams").glob("*.yaml")):
            teams[path.stem] = Team.load(candidate, path.stem).members
        with connect(self.org) as ledger:
            recover(ledger)
            row = OperationService(ledger).row()
            if row and row["organization"] != candidate.name:
                raise ValueError("管理中の組織名を変更できません。")
            active = load_version(self.org.base, row["config"]) if row else None
            previous = hashes(files(active.root)) if active else {}
            for name, target in definitions.items():
                targets[name].update(_reuse(ledger, active, target))
            revision = row["revision"] if row else 0
            # Never reuse pre-native setup receipts for a different rendered bundle.
            identity = [candidate.name, digest, revision]
            if native:
                identity.append(native)
            reuse = {n: t for n, t in targets.items() if "base_revision" in t}
            if reuse:
                identity.append(reuse)
            key = fingerprint(identity)
            diff = sorted(
                k for k in previous.keys() | manifest.keys() if previous.get(k) != manifest.get(k)
            )
            info = {
                "candidate": key,
                "organization": candidate.name,
                "config": digest,
                "changes": diff,
                "deployments": targets,
                "teams": teams,
                "held": held,
            }
            ledger.db.execute(
                "INSERT OR IGNORE INTO setup_plans VALUES (?,?,?,?,?,NULL,NULL)",
                (key, digest, revision, canonical(info), now()),
            )
            for name, target in targets.items():
                test = _evidence(ledger, key, name, target)
                target["test"] = test["state"] if test else "untested"
                if test:
                    target["test_id"] = test["id"]
                    target["tested_at"] = test["at"]
            info["next_actions"] = []
            for name, t in targets.items():
                if t["test"] == "passed":
                    continue
                pending = (
                    t["delivery"]
                    and not t.get("reuse_delivery")
                    and not delivery.delivered(ledger, key, name)
                )
                info["next_actions"].extend(_test_actions(name, key, pending))
            if not info["next_actions"]:
                info["next_actions"].append(f"agokit setup --apply {key}")
            return info

    def test(self, key, name, mode, test_id):
        lock = uuid4().hex
        with claim_file(self.org, lock):
            return self._test(key, name, mode, test_id, lock)

    def _test(self, key, name, mode, test_id, lock):
        if mode == "prompt" and not test_id:
            raise ValueError("課金の可能性があるため --test-id を指定してください。")
        test_id = test_id or uuid4().hex
        with connect(self.org) as ledger:
            plan = _plan(ledger, key)
            prior = ledger.db.execute("SELECT * FROM setup_tests WHERE id=?", (test_id,)).fetchone()
            if prior:
                if (prior["plan"], prior["deployment"], prior["mode"]) != (key, name, mode):
                    raise ValueError("試験 ID が別の対象に使用されています。")
                return self._result(prior)
            if plan["approved"]:
                raise OnHold("適用済みです。新しい候補を作成してください。")
            if not test_id.strip():
                raise ValueError("試験 ID が必要です。")
            org = load_version(self.org.base, plan["config"])
            target = Deployment.load(org, name)
            if (
                target.delivery
                and not json.loads(plan["report"])["deployments"][name].get("reuse_delivery")
                and not delivery.delivered(ledger, key, name)
            ):
                preview, apply = _test_actions(name, key, True)
                raise OnHold(
                    f"この候補・配置の配布成功記録がありません。{preview} で一覧を確認し、"
                    f"承認範囲で {apply} を実行後、setup で次の操作を確認してください。"
                )
            if ledger.db.execute(
                "SELECT 1 FROM setup_tests WHERE deployment=? AND state IN ('reserved','sending','unknown')",
                (name,),
            ).fetchone():
                raise OnHold("進行中または結果不明の配置試験があります。")
            ledger.db.execute(
                """INSERT INTO setup_tests VALUES (?,?,?,?,?,NULL,'reserved','user',?,NULL,?,?)""",
                (
                    test_id,
                    key,
                    name,
                    mode,
                    target.summary()["revision"],
                    now(),
                    socket.gethostname(),
                    lock,
                ),
            )

        def mark_prompt(client=None, text=None):
            with connect(self.org) as ledger:
                verify(org.root, plan["config"])
                if (
                    ledger.db.execute(
                        "UPDATE setup_tests SET state='sending',at=? WHERE id=? AND state='reserved'",
                        (now(), test_id),
                    ).rowcount
                    != 1
                ):
                    raise OnHold("送信予約を確認できません。")
                if client is not None:
                    event = f"probe:{test_id}"
                    client.usage["characters"] = client.meter.begin(
                        ledger, target.name, event, "@probe", text
                    )
                    return self.org, event

        binary = None
        detail = None
        checking_delivery = bool(target.delivery)
        try:
            options = {}
            if checking_delivery:
                path = delivery.transfer(org, target)
                if target.native:
                    options["asset_path"] = path
                checking_delivery = False
            binary = probes.executable_hash(target)
            verify(org.root, plan["config"])
            passed = asyncio.run(probes.probe(target, mode, mark_prompt, **options))
            state = "passed" if passed else "failed"
            if not passed:
                detail = "unexpected_response"
        except Exception as exc:  # noqa: BLE001 - do not expose runtime output or secrets
            state = "error"
            detail = "delivery_check_failed" if checking_delivery else type(exc).__name__
        with connect(self.org) as ledger:
            if detail == "delivery_check_failed":
                ledger.db.execute(
                    "DELETE FROM setup_deliveries WHERE plan=? AND deployment=?", (key, name)
                )
            ledger.db.execute(
                """UPDATE setup_tests SET state=CASE WHEN ?='error' THEN CASE WHEN state='sending' THEN 'unknown' ELSE 'failed' END ELSE ? END,
                binary=?,detail=?,at=? WHERE id=? AND state IN ('reserved','sending')""",
                (state, state, binary, detail, now(), test_id),
            )
            return self._result(
                ledger.db.execute("SELECT * FROM setup_tests WHERE id=?", (test_id,)).fetchone()
            )

    @staticmethod
    def _result(row):
        result = {
            "test_id": row["id"],
            "deployment": row["deployment"],
            "mode": row["mode"],
            "state": row["state"],
            "ok": row["state"] == "passed",
            "detail": row["detail"],
        }

        if row["detail"] == "delivery_check_failed":
            result["guidance"] = (
                "配布確認に失敗し、ACP試験は開始していません。配布一覧・接続先・定義・ツールを確認し、"
                "必要な場合のみ承認範囲で配布してから接続を再試験してください。"
                "試験IDを指定する場合は新しいIDを使用してください。"
            )
            result["next_actions"] = list(_test_actions(row["deployment"], row["plan"], True))
        return result

    @staticmethod
    async def workspace_trial(cwd, request, inputs, output, trial, actor):
        from .workspace_trial import workspace_trial

        return await workspace_trial(cwd, request, inputs, output, trial, actor)

    def apply(self, key):
        return self._apply(key, None)

    def _apply(self, key, owner):
        from contextlib import ExitStack

        from .intake import claim_file

        with ExitStack() as locks:
            try:
                locks.enter_context(claim_file(self.org, "setup-application"))
            except OSError as exc:
                raise OnHold("構成適用と再接続が競合しています") from exc
            return self._apply_locked(key, owner)

    def _apply_locked(self, key, owner):
        with read_only(self.org) as ledger:
            plan = _plan(ledger, key)
            if plan["approved"]:
                if OperationService(ledger).row()["config"] != plan["config"]:
                    raise OnHold("旧版の適用には新たな候補の承認が必要です。")
                return OperationService(ledger).status()
            _check_idle(ledger, plan)
            check_construction(ledger, owner)
            org = load_version(self.org.base, plan["config"])
            report = json.loads(plan["report"])
            tests = {
                name: _evidence(ledger, key, name, info)
                for name, info in report["deployments"].items()
            }
            active = (
                load_version(self.org.base, OperationService(ledger).row()["config"])
                if any(t and t["plan"] != key for t in tests.values())
                else None
            )
        prepared = {}
        paths = {}
        for name, test in tests.items():
            if not test or test["state"] != "passed":
                if report["deployments"][name].get("delivery"):
                    raise OnHold("配布対象の全配置を試験してください。")
                continue
            target = Deployment.load(org, name)
            expected = test["revision"]
            if test["plan"] != key:
                old = Deployment.load(active, name)
                if old.summary()["revision"] != report["deployments"][name][
                    "base_revision"
                ] or _connection(old) != _connection(target):
                    raise OnHold("接続条件が変わりました。再試験してください。")
                expected = target.summary()["revision"]
            if (
                expected != target.summary()["revision"]
                or probes.executable_hash(target) != test["binary"]
            ):
                raise OnHold("試験後に実行環境が変わりました。再試験してください。")
            if target.delivery:
                paths[name] = delivery.transfer(org, target)
            prepared[name] = target
        with connect(org) as ledger:
            _check_idle(ledger, plan)
            check_construction(ledger, owner)
            verify(org.root, plan["config"])
            if _plan(ledger, key)["approved"]:
                raise OnHold("適用済みです。")
            ops = OperationService(ledger)
            manager = DeploymentManager(
                ledger,
                lambda actor, op, scope: (
                    Access.ALLOW
                    if actor == "user" and op == "activate" and scope[0] in prepared
                    else Access.DENY
                ),
            )
            for name, test in tests.items():
                if test != _evidence(ledger, key, name, report["deployments"][name]):
                    raise OnHold("試験結果が変更されました。")
            ledger.db.execute("DELETE FROM managed_targets")
            ledger.db.execute("DELETE FROM machine_checks")
            for name, test in tests.items():
                if name not in prepared:
                    continue
                if not delivery.fresh(test["at"]):
                    raise OnHold("配置試験から24時間を過ぎています。")
                old = manager.latest(name)
                revision = prepared[name].summary()["revision"]
                manager._activate_checked(
                    prepared[name],
                    revision,
                    old["generation"] if old else 0,
                    "user",
                    test["id"],
                    retain=test["plan"] != key,
                )
                ledger.db.execute(
                    "INSERT INTO managed_targets VALUES (?,?,?,?)",
                    (name, plan["config"], revision, test["id"]),
                )
                if name in paths:
                    ledger.db.execute(
                        "INSERT INTO machine_checks VALUES (?,?,?,?,?,NULL)",
                        (
                            name,
                            manager.latest(name)["generation"],
                            paths[name],
                            test["binary"],
                            test["at"],
                        ),
                    )
            ops.configure(plan["config"], reload_idle=True)
            if owner:
                ledger.db.execute("DELETE FROM construction WHERE owner=?", (owner,))
            ledger.db.execute(
                "UPDATE setup_plans SET approved=?,actor='user' WHERE id=?", (now(), key)
            )
            return ops.status()


def prepare(directory, apply):
    path = directory.resolve()
    if not (path / "organization.yaml").is_file():
        if apply:
            raise ValueError("対象組織のルートで適用してください。")
        initialize(path)
    org = Organization.load(path, draft=True)
    service = SetupService(org)
    if apply:
        return service.apply(apply)
    return service.plan()


def register(commands, targets):
    update = commands.add_parser("update", help="適用済み組織の差分配布・接続確認・適用")
    update.set_defaults(action="update")
    cmd = commands.add_parser("setup", help="組織の初期化と構成候補の作成")
    cmd.add_argument("directory", type=Path, nargs="?", default=Path("."))
    cmd.add_argument("--apply", metavar="ID")
    cmd.set_defaults(action="setup")
    test = targets.add_parser("test", help="候補専用の ACP 接続試験")
    test.add_argument("deployment")
    test.add_argument("--candidate", required=True)
    modes = test.add_mutually_exclusive_group(required=True)
    modes.add_argument("--connect", dest="mode", action="store_const", const="connect")
    modes.add_argument(
        "--prompt",
        dest="mode",
        action="store_const",
        const="prompt",
        help="固定応答試験。課金の可能性があります",
    )
    test.add_argument("--test-id")
    test.set_defaults(action="deployment_test")
