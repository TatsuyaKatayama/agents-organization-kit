"""Delivery of an approved subset of the immutable setup snapshot."""

import asyncio
import base64
import hashlib
import json
import shlex
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import harness, hosts, probes, receiver, wsl
from .configuration import load_version, verify
from .deployment import Deployment, definition
from .execution import OnHold
from .ledger import connect, now, read_only
from .organization import validate_id
from .planning import fingerprint
from .runtime import DeploymentManager


def describe(org, target, tools):
    if not isinstance(tools, list) or len(tools) != len({str(k) for k in tools}):
        raise ValueError("tools はツールIDのリストです。")
    native = harness.kind(target.command)
    paths = (
        []
        if native
        else [f"agents/{target.agent}.md", *(f"skills/{key}/SKILL.md" for key in target.skills)]
    )
    if not native:
        from .starter import guide_paths

        paths.extend(guide_paths(org.root, target))
    keys = [validate_id(key) for key in tools]
    if target.environment:
        paths.append("environments/" + target.environment["name"] + ".yaml")
        keys.extend(target.environment["tools"])
    commands = []
    for key in sorted(set(keys)):
        tool = definition(org, "tools", key, {"command"}, {"probe", "expect"})
        paths.append("tools/" + key + ".yaml")
        cmd = tool["command"]
        if isinstance(cmd, dict):
            import os

            cmd = cmd.get(
                "linux"
                if target.remote or wsl.distribution(target.command) or os.name != "nt"
                else "windows"
            )
        if (
            not isinstance(cmd, list)
            or not cmd
            or not all(isinstance(s, str) and s and "\x00" not in s for s in cmd)
        ):
            raise ValueError("実行先用のツール定義が必要です。")
        if not cmd[0].startswith("/") and "/" in cmd[0] and not Path(cmd[0]).is_absolute():
            raise ValueError("実行先の絶対パスまたはコマンド名が必要です。")
        commands.append(cmd[0])
    manifest = {}
    for name in paths:
        path = org.root / name
        if path.resolve() != path or not path.is_file():
            raise ValueError("配布定義のリンク・欠落を確認してください。")
        raw = path.read_bytes()
        manifest[name] = {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    result = {"manifest": manifest, "commands": commands}
    if native:
        result["harness"] = native
        for name, raw in harness.files(org.root, target, native):
            manifest[name] = {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    return result


def transfer(org, target, *, apply=False, workspace=None):
    return _transfer(org, target, apply=apply, stage=False, workspace=workspace)


def _transfer(org, target, *, apply, stage, workspace=None):
    if not target.delivery or not org.home:
        raise ValueError("delivery: true の保存済み構成が必要です。")
    verify(org.root, org.root.name)
    revision = target.summary()["revision"]
    key = fingerprint([org.root.name, target.name, revision])
    if not stage:
        # Existing installations use a key derived from the first snapshot that
        # deployed this revision. Keep that directory across unrelated edits.
        with read_only(org) as ledger:
            active = ledger.db.execute(
                """SELECT path FROM machine_checks JOIN managed_targets USING(name)
                WHERE name=? AND revision=?""",
                (target.name, revision),
            ).fetchone()
        if active:
            key = Path(active["path"]).name
    data = {**target.delivery, "root": None, "key": key}
    if stage:
        data["stage"] = True
    if apply:
        rendered = dict(harness.files(org.root, target, target.native)) if target.native else {}
        data["payload"] = {
            k: base64.b64encode(
                rendered[k] if k in rendered else (org.root / k).read_bytes()
            ).decode()
            for k in data["manifest"]
        }
    if workspace is not None:
        data["workspace"] = str(workspace)
    cmd = target.command
    try:
        if not target.remote and not wsl.distribution(cmd):
            data["root"] = str(org.base)
            return receiver.receive(data)
        script = Path(receiver.__file__).read_bytes()
        invocation = [
            "python3",
            "-I",
            "-c",
            "import base64;exec(base64.b64decode(" + repr(base64.b64encode(script)) + "))",
        ]
        if target.remote:
            data["root"] = target.remote["root"]
            argv, _ = hosts.launch(target.remote, invocation, "probe")
            argv[-1] = "exec " + shlex.join(invocation)
        else:
            argv = [*cmd[:4], *invocation]
        result = subprocess.run(
            argv, input=json.dumps(data).encode(), capture_output=True, timeout=45, check=True
        )
        path = json.loads(result.stdout)
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or not path.endswith(("/.agokit-staging/" if stage else "/.agokit-assets/") + key)
            or any(ord(ch) < 32 for ch in path)
        ):
            raise ValueError("path")
        return path
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ValueError("配布先の接続・定義の完全性・ツールの実在を確認してください。") from exc


def delivered(ledger, candidate, deployment):
    """A receipt gates testing. The live files are still verified before ACP starts."""
    if not ledger.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='setup_deliveries'"
    ).fetchone():
        return False
    return bool(
        ledger.db.execute(
            "SELECT 1 FROM setup_deliveries WHERE plan=? AND deployment=?",
            (candidate, deployment),
        ).fetchone()
    )


def verify_tools(plan, target):
    if target.native == "kiro":
        planned = json.loads(plan["report"])["deployments"][target.name]
        if planned.get("harness_tools") != list(target.harness_tools):
            raise OnHold("KAS の公開ツールを setup で再確認し、新しい候補を指定してください。")


def distribute(org, deployment, candidate, apply=False):
    from .setup import _plan

    with read_only(org) as ledger:
        plan = _plan(ledger, candidate)
    version = load_version(org.base, plan["config"])
    target = Deployment.load(version, deployment)
    if not target.delivery:
        raise ValueError("配置に delivery: true を指定してください。")
    verify_tools(plan, target)
    result = {
        "runtime": target.runtime,
        "distribution": None if target.remote else wsl.distribution(target.command),
        "deployment": deployment,
        "candidate": candidate,
        "host": target.summary()["host"],
        "files": target.delivery["manifest"],
        **target.harness_summary(),
        "applied": apply,
    }
    if apply:
        result["path"] = transfer(version, target, apply=True)
        with connect(org) as ledger:
            ledger.db.execute(
                "CREATE TABLE IF NOT EXISTS setup_deliveries("
                "plan TEXT REFERENCES setup_plans, deployment TEXT, at TEXT, "
                "PRIMARY KEY(plan, deployment))"
            )
            ledger.db.execute(
                "INSERT OR REPLACE INTO setup_deliveries VALUES (?,?,?)",
                (candidate, deployment, now()),
            )
    return result


def fresh(at):
    age = datetime.now(UTC) - datetime.fromisoformat(at)
    return timedelta(0) <= age < timedelta(hours=24)


def status(ledger):
    if ledger.version < 16:
        return {}
    return {
        r["name"]: {
            **dict(r),
            "state": ("failed" if r["error"] else "ready" if fresh(r["at"]) else "expired"),
        }
        for r in ledger.db.execute("SELECT * FROM machine_checks ORDER BY name")
    }


def ensure(ledger, target, path=None):
    row = status(ledger).get(target.name)
    if (
        not row
        or row["state"] != "ready"
        or row["generation"] != DeploymentManager(ledger).current(target)
        or (path is not None and row["path"] != path)
    ):
        raise OnHold("配布先を再確認してください。deployment standby が必要です。")
    return row


def preflight(org, target, project=None):
    with read_only(org) as ledger:
        row = ensure(ledger, target)
    stage = "workspace"
    try:
        local_wsl = not target.remote and wsl.distribution(target.command)
        workspace = (
            harness.project_path(target, org.workspace(project))
            if (target.native or local_wsl) and project
            else None
        )
        stage = "transfer"
        path = transfer(org, target, workspace=workspace if target.native else None)
        if path != row["path"]:
            raise ValueError("配布先のパスが変わりました。")
        stage = "executable_hash"
        if probes.executable_hash(target) != row["binary"]:
            raise ValueError("配布先の実体が変わりました。")
    except (ValueError, OSError) as exc:
        with connect(org) as ledger:
            ledger.db.execute(
                "UPDATE machine_checks SET error=?,at=? WHERE name=? AND generation=? AND at=?",
                (harness.failure(stage, exc), now(), target.name, row["generation"], row["at"]),
            )
        raise harness.HarnessError(str(exc), stage=stage) from exc
    return path, workspace


def standby(org, deployment):
    target = Deployment.load(org, deployment)
    if not target.delivery or not org.home:
        raise ValueError("配布済みの有効配置を指定してください。")
    with read_only(org) as ledger:
        generation = DeploymentManager(ledger).current(target)
        row = ledger.db.execute(
            "SELECT * FROM machine_checks WHERE name=?", (deployment,)
        ).fetchone()
        if not row or generation != row["generation"]:
            raise OnHold("配置を再適用してください。")
    error = None
    try:
        if transfer(org, target) != row["path"] or probes.executable_hash(target) != row["binary"]:
            raise ValueError("実体変更")
        if not asyncio.run(probes.probe(target, "connect", None)):
            raise ValueError("接続失敗")
    except Exception as exc:  # noqa: BLE001 - persist only the exception class
        error = type(exc).__name__
    with connect(org) as ledger:
        if (
            ledger.db.execute(
                "UPDATE machine_checks SET at=?,error=? WHERE name=? AND generation=? AND at=?",
                (now(), error, deployment, generation, row["at"]),
            ).rowcount
            != 1
        ):
            raise OnHold("確認中に配置または確認結果が変更されました。")
        return {**status(ledger)[deployment], "ok": not error}


def destinations(org, draft=False):
    """Resolve registered destinations without launching SSH or WSL."""
    from .organization import Organization

    if draft:
        org = Organization.load(org.base, draft=True)
    rows = [{"host": "local", "transport": "local"}]
    for path in sorted((org.root / "hosts").glob("*.yaml")):
        item = hosts.profile(org, path.stem)
        rows.append(
            {
                "host": path.stem,
                "transport": "ssh",
                "address": item["address"],
                "port": item["port"],
            }
        )
    for path in sorted((org.root / "runtimes").glob("*.yaml")):
        spec = definition(org, "runtimes", path.stem, {"protocol", "transport", "command"})
        argv = spec["command"]
        if isinstance(argv, dict):
            argv = argv.get("windows")
        if isinstance(argv, list) and argv and isinstance(argv[0], str):
            distro = wsl.distribution(argv)
            if distro:
                rows.append(
                    {
                        "host": "local",
                        "transport": "wsl",
                        "distribution": distro,
                        "runtime": path.stem,
                    }
                )
    return rows


def register(targets):
    cmd = targets.add_parser("hosts", help="SSH登録先とWSL実行基盤を接続せずに照会")
    cmd.add_argument("--draft", action="store_true")
    cmd.set_defaults(action="extension", handler=destinations)
    cmd = targets.add_parser("distribute", help="候補の配布一覧・現地への配置")
    cmd.add_argument("deployment")
    cmd.add_argument("--candidate", required=True)
    cmd.add_argument("--apply", action="store_true")
    cmd.set_defaults(action="extension", handler=distribute)
    cmd = targets.add_parser("standby", help="有効配置の待機状態を更新")
    cmd.add_argument("deployment")
    cmd.set_defaults(action="extension", handler=standby)
