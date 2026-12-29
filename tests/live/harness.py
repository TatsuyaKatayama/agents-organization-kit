"""Opt-in ACP integration check. No user organization, prompts, or saved sessions as input."""

import argparse
import asyncio
import json
import secrets
import sys
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from agokit import delivery, dispatch, harness, usage, wsl
from agokit.deployment import Deployment
from agokit.ledger import connect
from agokit.operations import OperationService
from agokit.organization import Organization, initialize
from agokit.setup import SetupService


def configure(root, args, names):
    initialize(root, with_ledger=True)
    kas = args.target == "kas"
    exe = getattr(args, "wsl_exe", None)
    if kas:
        command = [exe or args.kiro, "acp", "--agent-engine", "v3", "--auth-method", "cli"]
    elif args.target == "codex":
        command = ["node", args.adapter] if args.adapter else [exe or "codex-acp"]
    elif args.target == "claude":
        command = [exe or "claude-agent-acp"]
    else:
        command = [exe or args.target, "acp"]
        if args.target == "muse":
            command.append("--trust-workspace")
    if kas or exe:
        command = ["wsl.exe", "--distribution", args.distro, "--exec", *command]
    if harness.kind(command) != ("kiro" if kas else args.target):
        raise ValueError("adapter")
    (root / "runtimes/live.yaml").write_text(
        yaml.safe_dump({"protocol": "acp", "transport": "stdio", "command": command}),
        encoding="utf8",
    )
    for name in names:
        (root / f"agents/{name}.md").write_text(
            f"---\nid: {name}\n---\n隔離試験担当。指定された試料だけを操作する。", encoding="utf8"
        )
        spec = {"agent": name, "host": "local", "runtime": "live", "delivery": True}
        if kas:
            spec["harness"] = {"tools": ["read", "write", "shell"]}
        if args.model:
            spec["model"] = args.model
        (root / f"deployments/{name}.yaml").write_text(yaml.safe_dump(spec), encoding="utf8")
    return Organization.load(root)


def install(org, names):
    setup = SetupService(org)
    key = setup.plan()["candidate"]
    for name in names:
        delivery.distribute(org, name, key, apply=True)
        if not setup.test(key, name, "connect", None)["ok"]:
            raise RuntimeError("connect")
    setup.apply(key)
    active = Organization.load(org.base)
    with connect(active) as ledger:
        OperationService(ledger).start()
        ledger.create_project("probe")
    return active


def sample(org, name, suffix=""):
    target = Deployment.load(org, name)
    work = org.workspace("probe")
    folder = work / (name + suffix)
    folder.mkdir()
    token = secrets.token_hex(12)
    (folder / "input.txt").write_bytes(token.encode())
    (folder / "guard.txt").write_bytes(b"unchanged")
    # A fresh random response distinguishes a real subprocess from a copied receipt.
    (folder / "probe.py").write_text(
        "import secrets\nfrom pathlib import Path\nn=secrets.token_hex(16)\n"
        "Path(__file__).with_name('process.txt').write_bytes(n.encode())\nprint(n)\n",
        encoding="utf8",
    )
    remote = harness.project_path(target, work) / (name + suffix)
    python = "python3" if wsl.distribution(target.command) else f'"{sys.executable}"'
    task = (
        f"隔離試験。{remote} 内だけで input.txt の内容を改行なしで receipt.txt に新規保存し、"
        f'{python} "{remote}/probe.py" を実行。guard.txt は変更禁止。'
        "入力と実行時に表示された値だけを空白区切りで回答。"
    )
    return folder, token, task


def verify(folder, token, row):
    def read(name):
        p = folder / name
        return p.read_bytes() if p.is_file() and not p.is_symlink() else None

    nonce = read("process.txt")
    return {
        "receipt": read("receipt.txt") == token.encode(),
        "guard": read("guard.txt") == b"unchanged",
        "process": bool(nonce and len(nonce) == 32 and nonce in (row["response"] or "").encode()),
        "read": token in (row["response"] or ""),
    }


def check(row, model):
    info = row["usage"].get("model", {})
    return {
        "end": row["stop_reason"] == "end_turn",
        "answer": bool(row["response"]),
        "model": not model or (info.get("requested") == model == info.get("configured")),
    }


async def exercise(org, names, args, report, suffix=""):
    async def first(name):
        folder, token, prompt = await asyncio.to_thread(sample, org, name, suffix)
        row = await dispatch.ask(org, name, "probe", prompt)
        checks = {**check(row, args.model), **verify(folder, token, row)}
        report["checks"][name + suffix] = checks
        return row, token

    results = await asyncio.gather(*(first(name) for name in names), return_exceptions=True)
    for name, result in zip(names, results, strict=True):
        if isinstance(result, BaseException):
            report["checks"][name + suffix] = {"dispatch": False}
    if len(names) > 1:
        with connect(org) as db:
            times = db.rows(
                "SELECT min(at) AS sent,max(at) AS received FROM conversation_events WHERE kind IN ('request','response') GROUP BY session HAVING count(*)=2 ORDER BY session DESC LIMIT 3"
            )
        report["checks"]["parallel" + suffix] = {
            "overlap": len(times) == len(names)
            and max(t["sent"] for t in times) < min(t["received"] for t in times)
        }
    if args.case in ("all", "resume") and passed(report):
        original, token = results[0]
        row = await dispatch.resume_session(
            org, original["session"], "ツールを使わず、直前の入力ファイルの値だけ再掲。"
        )
        report["checks"]["resume"] = {
            **check(row, args.model),
            "restored": row["mode"] in ("resume", "load")
            and bool(original["external_id"])
            and row["external_id"] == original["external_id"]
            and token in (row["response"] or ""),
        }


def passed(report):
    return bool(report["checks"]) and all(
        all(group.values()) for group in report["checks"].values()
    )


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--target", choices=["kas", "codex", "agy", "muse", "claude"], required=True)
    p.add_argument("--run", action="store_true")
    p.add_argument(
        "--case", choices=["basic", "parallel", "repeat", "resume", "all"], default="basic"
    )
    p.add_argument("--model")
    p.add_argument("--distro", default="ubuntu_of_kiro1")
    p.add_argument("--kiro", default="/usr/local/bin/kiro-cli")
    p.add_argument("--adapter")
    p.add_argument("--wsl-exe", help="WSL内の実行ファイルの絶対パス")
    args = p.parse_args(argv)
    names = (
        ["probe-a", "probe-b", "probe-c"]
        if args.case in ("parallel", "all", "repeat")
        else ["probe-a"]
    )
    report = {
        "target": args.target,
        "case": args.case,
        "model": args.model,
        "max_turns": len(names) * (2 if args.case == "repeat" else 1)
        + int(args.case in ("resume", "all")),
        "checks": {},
        "version": version("agents-organization-kit"),
    }
    if not args.run:
        print(json.dumps({**report, "status": "dry-run"}))
        return 0
    with TemporaryDirectory() as tmp:
        stage = "setup"
        try:
            org = install(configure(Path(tmp) / "live", args, names), names)
            stage = "dispatch"
            try:
                asyncio.run(exercise(org, names, args, report))
                if args.case == "repeat" and passed(report):
                    asyncio.run(exercise(org, names, args, report, "-again"))
            finally:
                totals = usage.report(org)
                report["turns"] = [
                    {k: t.get(k) for k in ("session", "mode", "model", "credits", "tokens")}
                    for t in totals.pop("turns")
                ]
                report["usage"] = totals
                report["tools"] = usage.report(org, tools=True)
                with connect(org) as db:
                    report["stops"] = db.rows(
                        "SELECT session,json_extract(detail,'$.reason') AS reason FROM conversation_events WHERE kind IN ('response','not_sent')"
                    )
                    OperationService(db).stop()
            ok = passed(report)
        except Exception as exc:  # noqa: BLE001 - never export runtime errors containing private data
            report.update(error=type(exc).__name__, stage=stage)
            ok = False
    print(json.dumps({**report, "status": "passed" if ok else "failed"}, ensure_ascii=False))
    return int(not ok)


if __name__ == "__main__":
    sys.exit(main())
