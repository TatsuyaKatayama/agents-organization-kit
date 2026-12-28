"""Standard startup composed from the existing consultation and trial mechanisms."""

import asyncio
import json
import subprocess
from pathlib import Path

from . import coordination, directory, harness, hosts, workspace_trial, wsl
from .deployment import Deployment
from .harness import project_path
from .ledger import read_only
from .planning import fingerprint


def validate(team, checks):
    if (
        not isinstance(checks, dict)
        or not checks
        or any(
            role not in team.members or mode not in ("role", "read", "submit")
            for role, mode in checks.items()
        )
    ):
        raise ValueError("チームの役割ごとに role / read / submit を指定してください。")


def trial(target, root, key, submit, expected=None):
    if not target.remote:
        return workspace_trial.sample(root, key, submit, expected)
    code = Path(workspace_trial.__file__).read_text(encoding="utf8")
    argv, _ = hosts.launch(target.remote, ["python3", "-I", "-c", code], root.name)
    result = subprocess.run(
        argv,
        input=json.dumps({"key": key, "submit": submit, "expected": expected}),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(result.stdout)


async def startup(ctx, checks, key, probes=None):
    team = ctx._current()
    validate(team, checks)
    if probes is None:
        probes = {}
    if (
        not isinstance(probes, dict)
        or set(probes) - set(checks)
        or any(
            not isinstance(items, dict)
            or not all(isinstance(x, str) and x.strip() for pair in items.items() for x in pair)
            for items in probes.values()
        )
    ):
        raise ValueError("追加確認は役割別にツール名と確認操作を指定してください。")
    plans = []
    with read_only(ctx.org) as db:
        agents = directory.members(ctx.org, team)
        for role, mode in checks.items():
            coordination.allow(team, "consult", ctx.role, role)
            target = Deployment.load(ctx.org, team.members[role], resolve=False)
            contacts = directory.lookup(db, team, role, agents=agents)
            plans.append((role, mode, target, contacts))

    paths = {}

    async def resolve(target):
        async with wsl.connecting(ctx.org, target):
            return await asyncio.to_thread(project_path, target, ctx.workspace)

    async def workspace(target):
        distro = None if target.remote else wsl.distribution(target.command)
        if not distro:
            return await asyncio.to_thread(project_path, target, ctx.workspace)
        if distro.casefold() not in paths:
            paths[distro.casefold()] = asyncio.create_task(resolve(target))
        return await paths[distro.casefold()]

    async def confirm(role, mode, target, contacts):
        from . import checkpoints
        from .ledger import connect

        requested = probes.get(role, {})
        token = fingerprint(
            [
                ctx.org.name,
                ctx.project,
                ctx.job,
                key,
                role,
                mode,
                target.summary()["revision"],
                contacts,
                requested,
            ]
        )[:24]
        slot = "startup-" + token
        task = (
            f"配属確認。{role}の責務・権限・提出先と矛盾や不足を簡潔に報告。関係者 "
            + json.dumps(contacts, ensure_ascii=False, separators=(",", ":"))
        )
        submit = mode == "submit"
        if mode != "role":
            try:
                base = await workspace(target)
                challenge = checkpoints.recall(ctx, slot)
                if challenge is None:
                    challenge = await asyncio.to_thread(trial, target, ctx.workspace, token, submit)
                    if (
                        not isinstance(challenge, str)
                        or len(challenge) != 24
                        or not challenge.isalnum()
                    ):
                        raise ValueError("sample")
                    with connect(ctx.org) as db:
                        checkpoints.remember(db, ctx.job, slot, challenge)
            except wsl.WslError as exc:
                return {"capability": "unconfirmed", "reason": harness.failure("workspace", exc)}
            except (OSError, ValueError, subprocess.SubprocessError):
                return {"capability": "unconfirmed", "reason": "prepare"}
            path = base / ".agokit-trials" / token
            task += f" {path / 'input.txt'} を読み値を回答に含める。"
            if submit:
                task += f"同じ値だけを {path / 'receipt.txt'} に新規保存。"
        if requested:
            task += " 指定ツールで動作確認 " + json.dumps(requested, ensure_ascii=False)
        answer = await ctx.consult(role, task, key=slot)
        text = answer["response"]
        result = {
            "job": answer["job"],
            "response": text,
            "work_result": answer.get("work_result", "unknown"),
            "capability": "not_requested",
        }
        if answer["state"] != "approval" or not text.strip():
            result.update(capability="unconfirmed", reason=answer.get("stop_reason", "no_reply"))
        elif mode != "role":
            result["response"] = text.replace(challenge, "<確認値>")
            if challenge not in text:
                result.update(capability="fail", reason="read")
            else:
                try:
                    verified = await asyncio.to_thread(
                        trial, target, ctx.workspace, token, submit, challenge
                    )
                    if verified is True:
                        result["capability"] = "pass"
                    else:
                        result.update(capability="fail", reason="sample")
                except (OSError, ValueError, subprocess.SubprocessError):
                    result.update(capability="unconfirmed", reason="verify")
        if requested:
            with read_only(ctx.org) as db:
                row = db.db.execute(
                    "SELECT usage FROM acp_turns WHERE session=? AND job=?",
                    (answer["session"], answer["job"]),
                ).fetchone()
            observed = json.loads(row[0] or "{}").get("observed_tools", []) if row else []
            done = {t["name"] for t in observed if t["completed"]}
            result["unconfirmed_tools"] = sorted(set(requested) - done)
        return result

    results = await asyncio.gather(*(confirm(*plan) for plan in plans), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return dict(zip(checks, results, strict=True))
