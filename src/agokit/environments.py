"""Local tool inventory and bounded, explicit executions."""

import os
import subprocess
from dataclasses import replace
from tempfile import TemporaryFile

from . import wsl
from .deployment import Deployment, command, environment
from .execution import VersionRef
from .ledger import connect


def invoke(argv, cwd, timeout):
    # Pass only basic OS settings, never the full CLI environment.
    keys = {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "HOME",
        "USERPROFILE",
        "LANG",
        "TMP",
        "TEMP",
        "TMPDIR",
        "APPDATA",
        "LOCALAPPDATA",
        "HOMEDRIVE",
        "HOMEPATH",
        "LC_ALL",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in keys}
    with TemporaryFile() as stream:
        proc = subprocess.run(
            command(argv),
            cwd=cwd,
            timeout=timeout,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            check=False,
        )
        stream.seek(0)
        return proc.returncode, stream.read(65536).decode("utf-8", "replace").strip()


def inspect_environment(org, config, probe=False):
    platform = "windows" if os.name == "nt" else "linux"
    results = {}
    for name, spec in config["tools"].items():
        try:
            item = {"command": command(spec["command"]), "ok": True}
            if probe and "probe" in spec:
                code, text = invoke(spec["probe"], org.root, 10)
                item.update(ok=code == 0 and spec.get("expect", "") in text, output=text)
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            item = {"ok": False, "error": str(exc)}
        results[name] = item
    supported = platform in config["platforms"]
    return {
        "environment": config["name"],
        "platform": platform,
        "supported": supported,
        "tools": results,
        "ok": supported and all(t["ok"] for t in results.values()),
    }


def check(org, name, probe=False):
    return inspect_environment(org, environment(org, name), probe)


def check_deployment(org, deployment, probe=False):
    target = Deployment.load(org, deployment, resolve=False)
    result = target.summary()
    result["ok"] = True
    if target.remote:
        result["connection"] = "unknown"
        if probe:
            from .hosts import inspect

            inspect(target.remote)
            result["settings_checked"] = True
        return result
    if target.environment:
        report = inspect_environment(org, target.environment, probe)
        result.update(checks=report, ok=report["ok"])
    try:
        result.update(replace(target, command=command(target.command)).summary())
        distro = wsl.distribution(result["command"])
        if distro:
            result["wsl"] = distro
            if probe:
                wsl.probe(result["command"])
    except ValueError as exc:
        result.update(ok=False, error=str(exc))
    return result


def require_environment(org, target):
    if target.environment and not inspect_environment(org, target.environment)["ok"]:
        raise ValueError(f"ツール実行環境を確認してください: agokit deployment check {target.name}")


def run_tool(
    org, deployment, tool, project, timeout=120, parent=None, *, route=None, route_role=None
):
    from .intake import activity

    with activity(org, "tool", [deployment, tool, project, parent]):
        return _run_tool(org, deployment, tool, project, timeout, parent, route, route_role)


def _run_tool(org, deployment, tool, project, timeout, parent, route, route_role):
    from .intake import bind, gate
    from .runtime import DeploymentManager

    target = Deployment.load(org, deployment, resolve=bool(org.home))
    if not target.environment or tool not in target.environment["tools"]:
        raise ValueError(f"配置に割り当てられていないツールです: {tool}")
    if timeout < 1:
        raise ValueError("タイムアウトは1秒以上で指定してください。")
    require_environment(org, target)
    spec = target.environment["tools"][tool]
    with connect(org) as db:
        if org.home:
            DeploymentManager(db).current(target)
        from .designs import require_route

        require_route(db, project, route)
        if route:
            route.verify(db, route_role, target)
        session = db.open_session(project, target.agent)["id"]
        ref = VersionRef("deployment", deployment, target.summary()["revision"])
        job = db.create_job(
            f"{deployment}: {tool}",
            session,
            parent,
            refs=(ref, *route.refs(db)) if route else (ref,),
            tasks=(route.task,) if route else (),
        )["id"]
        bind(db, job)
        db.update_job(job, session, "running", note=target.summary()["revision"])
    state, note = "unknown", "interrupted"
    try:
        if "probe" in spec:
            code, text = invoke(spec["probe"], org.root, min(timeout, 10))
            if code or spec.get("expect", "") not in text:
                raise ValueError(f"{tool} の実行条件を満たしていません。")
        if org.home or route:
            with connect(org) as db:
                gate(db)
                if route:
                    route.verify(db, route_role, target)
        code, text = invoke(spec["command"], org.workspace(project), timeout)
        state = "completed" if code == 0 else "failed"
        note = f"exit={code}"
        return {"job": job, "tool": tool, "ok": code == 0, "exit_code": code, "output": text}
    except subprocess.TimeoutExpired as exc:
        note = "timeout"
        raise ValueError(f"ジョブ {job} は時間切れです。") from exc
    except (OSError, ValueError) as exc:
        state, note = "failed", type(exc).__name__
        raise
    finally:
        with connect(org) as db:
            db.update_job(job, session, state, note=note)
            db.close_session(session)


def inventory(org, folder):
    if folder == "skills":
        return [{"name": p.parent.name} for p in sorted((org.root / "skills").glob("*/SKILL.md"))]
    if folder == "agents":
        return [{"name": name, "skills": skills} for name, skills in org.agents.items()]
    return [{"name": p.stem} for p in sorted((org.root / folder).glob("*.yaml"))]


def register(commands):
    for title, folder in (("environment", "environments"), ("tool", "tools")):
        sub = commands.add_parser(
            title, help="実行環境" if title == "environment" else "業務ツール"
        ).add_subparsers(required=True)
        sub.add_parser("list").set_defaults(action="extension", handler=inventory, folder=folder)
        if title == "environment":
            verify = sub.add_parser("check")
            verify.add_argument("name")
            verify.add_argument("--probe", action="store_true", help="定義内の確認用コマンドを実行")
            verify.set_defaults(action="extension", handler=check)
        else:
            run = sub.add_parser("run", help="登録済みコマンドを案件内で実行")
            run.add_argument("deployment")
            run.add_argument("tool")
            run.add_argument("--project", required=True)
            run.add_argument("--timeout", type=int, default=120)
            run.set_defaults(action="extension", handler=run_tool)
