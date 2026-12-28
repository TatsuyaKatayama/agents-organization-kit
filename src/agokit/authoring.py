"""Create user-owned definitions. Generating a workflow never executes Python."""

import argparse
import ast
from importlib.resources import files

import yaml

from .deployment import Deployment, command, environment, skill_texts
from .organization import validate_id
from .workflows import STARTUP_REMOVED, Team, workflow_path


def create(org, folder, name, text, extension="yaml"):
    directory = org.root / folder
    if directory.resolve() != directory:
        raise ValueError(f"定義の保存先がリンクです: {folder}")
    directory.mkdir(exist_ok=True)
    path = directory / f"{validate_id(name)}.{extension}"
    if any(other.name.casefold() == path.name.casefold() for other in directory.iterdir()):
        raise ValueError(f"登録済みです: {path.name}")
    with path.open("x", encoding="utf-8") as out:
        out.write(text)
    return {"name": name, "file": path.relative_to(org.root).as_posix()}


def config(org, folder, name, data):
    return create(org, folder, name, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


def agent_show(org, name):
    if name not in org.agents:
        raise ValueError(f"未登録の担当者です: {name}")
    targets = []
    for path in sorted((org.root / "deployments").glob("*.yaml")):
        if Deployment.load(org, path.stem, resolve=False).agent == name:
            targets.append(path.stem)
    return {
        "agent": name,
        "skills": list(skill_texts(org, name)),
        "deployments": targets,
        "file": f"agents/{name}.md",
    }


def agent_add(org, name, instructions, skills, description=None):
    if not instructions.strip():
        raise ValueError("指示の本文が必要です。")
    for key in skills:
        validate_id(key)
    # Resolve the full graph before creating a file that could break organization loading.
    from dataclasses import replace

    candidate = replace(org, agents={**org.agents, name: skills})
    skill_texts(candidate, name)
    from .starter import member_guidance

    meta = {"id": validate_id(name), "skills": list(dict.fromkeys(skills))}
    if description is not None:
        if not description.strip() or len(description) > 240 or len(description.splitlines()) > 1:
            raise ValueError("公開する責務は240字以内の1行で指定してください。")
        meta["description"] = description.strip()
    header = yaml.safe_dump(meta, allow_unicode=True)
    return create(
        org, "agents", name, f"---\n{header}---\n\n{member_guidance(instructions.strip())}", "md"
    )


def runtime_add(org, name, argv):
    command(argv, resolve=False, allow_posix=True)
    return config(org, "runtimes", name, {"protocol": "acp", "transport": "stdio", "command": argv})


def skill_add(org, name, instructions):
    if not instructions.strip():
        raise ValueError("共有手順の本文が必要です。")
    parent = org.root / "skills"
    parent.mkdir(exist_ok=True)
    if parent.resolve() != parent or any(
        p.name.casefold() == name.casefold() for p in parent.iterdir()
    ):
        raise ValueError("共有領域がリンクまたは既存のスキル名です。")
    folder = parent / validate_id(name)
    folder.mkdir()
    header = yaml.safe_dump(
        {"name": name, "description": instructions.strip().splitlines()[0]}, allow_unicode=True
    )
    with (folder / "SKILL.md").open("x", encoding="utf-8") as file:
        file.write(f"---\n{header}---\n\n{instructions.strip()}\n")
    return {"name": name, "file": f"skills/{name}/SKILL.md"}


def deployment_add(
    org, name, agent, runtime, env=None, model=None, delivery=False, tools=None, host="local"
):
    if agent not in org.agents:
        raise ValueError(f"未登録の担当者です: {agent}")
    from .deployment import definition

    spec = definition(org, "runtimes", runtime, {"protocol", "transport", "command"})
    if spec["protocol"] != "acp" or spec["transport"] != "stdio":
        raise ValueError("ACP stdio の定義を指定してください。")
    command(spec["command"], False, allow_posix=host != "local")
    if host != "local":
        from .hosts import profile

        profile(org, host)
        if env or not isinstance(spec["command"], list) or not spec["command"][0].startswith("/"):
            raise ValueError(
                "SSH配置には現地の絶対パスを指定し、ツールは --tool で選んでください。"
            )
    data = {"agent": agent, "runtime": runtime, "host": host}
    if tools and not delivery:
        raise ValueError("--tool には --delivery が必要です。")
    if delivery:
        data["delivery"] = True
        data["tools"] = [validate_id(t) for t in tools or []]
    if model is not None:
        from .models import validate

        validate(model)
        data["model"] = model
    if env:
        environment(org, env)
        data["environment"] = env
    return config(org, "deployments", name, data)


def team_add(org, name, member, proposer, approver):
    members = {}
    for pair in member:
        role, _, deployment = pair.partition("=")
        if validate_id(role) in members or role == "secretary":
            raise ValueError("役割名の重複または予約名です。")
        Deployment.load(org, deployment, resolve=False)
        members[role] = deployment
    proposer = proposer or ["secretary"]
    if not {*proposer, approver} <= {*members, "secretary"}:
        raise ValueError("起案者と決裁者は登録した役割から選んでください。")
    return config(
        org, "teams", name, {"members": members, "proposers": proposer, "approver": approver}
    )


def workflow_check(org, name):
    return workflow_plan(org, name)[0]


def workflow_plan(org, name, group=None, role="secretary"):
    path = workflow_path(org, name)
    try:
        text = path.read_text(encoding="utf-8-sig")
        tree = ast.parse(text, filename=str(path))
        compile(tree, str(path), "exec")
    except SyntaxError as exc:
        raise ValueError(f"{path.name}:{exc.lineno}: {exc.msg}") from exc
    functions = [
        node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "run"
    ]
    if len(functions) != 1 or len(functions[0].args.args) != 2:
        raise ValueError("async def run(ctx, task) が必要です。")
    ctx_name = functions[0].args.args[0].arg
    for node in ast.walk(functions[0]):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "startup"
            and isinstance(node.value, ast.Name)
            and node.value.id == ctx_name
        ):
            raise ValueError(f"{path.name}:{node.lineno}: {STARTUP_REMOVED}")
    from .dependencies import inspect_plan

    plan = inspect_plan(org, name, group, role=role)
    return {
        "name": name,
        "ok": True,
        "file": str(path),
        "warnings": plan.warnings,
        "dependencies": sorted(set(plan.files) - {name}),
    }, plan


def workflow_create(org, name, team, steps):
    group = Team.load(org, team)
    lines = [
        f'"""Generated for {team}. Review the responses before deciding."""',
        "",
        "async def run(ctx, task):",
        "    text = task",
    ]
    author = None
    for step in steps:
        kind, sep, rest = step.partition(":")
        if step.startswith("@"):
            sub = validate_id(step[1:])
            workflow_check(org, sub)
            lines.append(f"    reply = await ctx.run({sub!r}, text)")
            author = None
        elif kind == "review" and sep:
            who, _, criterion = rest.partition(":")
            if not author or who == author or who not in group.members or not criterion.strip():
                raise ValueError("審査には直前の作成者、別の審査役、条件が必要です")
            lines.extend(
                [
                    f"    audit = await ctx.audit({author!r}, {who!r}, text, [{criterion!r}])",
                    '    if audit["branch"] == "revise":',
                    '        return str(audit["review"])',
                ]
            )
            continue
        elif kind == "meeting" and sep:
            chair, _, rest = rest.partition(":")
            recorder, _, people = rest.partition(":")
            members = people.split(",")
            if not {chair, recorder, *members} <= group.members.keys() or len(set(members)) != len(
                members
            ):
                raise ValueError("議長・記録者・重複しない参加者を指定してください")
            lines.extend(
                [
                    f"    meeting = await ctx.meeting({chair!r}, {members!r}, text, recorder={recorder!r})",
                    '    text = meeting["minutes"]["text"]',
                ]
            )
            author = None
            continue
        else:
            who = rest if sep else step
            if who not in group.members or (sep and kind not in ("instruction", "consult")):
                raise ValueError(f"手順か役割が不明です: {step}")
            method = "instruct" if sep and kind == "instruction" else "consult"
            lines.append(f"    reply = await ctx.{method}({who!r}, text)")
            author = who
        lines.extend(
            [
                '    if reply["state"] != "approval":',
                '        raise ValueError("担当者の応答を確認できません。")',
                '    text = reply["response"]',
            ]
        )
    lines.append("    return text")
    source = "\n".join(lines) + "\n"
    compile(source, name, "exec")
    children = [{"name": s[1:]} for s in steps if s.startswith("@")]
    if (org.root / "workflows" / f"{name}.dependencies.yaml").exists():
        raise ValueError("依存定義が既に存在します")
    result = create(org, "workflows", name, source, "py")
    if children:
        create(org, "workflows", name, yaml.safe_dump({"children": children}), "dependencies.yaml")
    return result


def guide(org, topic=None):
    from .starter import guide_sources

    name = "management.md"
    if topic:
        sources = guide_sources()
        if topic not in sources:
            raise ValueError("項目名を指定してください " + " ".join(sources))
        name = sources[topic]
    return {
        "skill": "agokit-management",
        "instructions": (files("agokit") / "templates" / name).read_text(encoding="utf-8"),
    }


def register(commands, targets, teams, flows):
    guidance = commands.add_parser("guide", help="現行版の秘書用手順を項目別に表示")
    guidance.add_argument("topic", nargs="?", help="省略時は基本手順と項目名一覧")
    guidance.set_defaults(action="extension", handler=guide)
    agents = commands.add_parser("agent", help="担当者の管理").add_subparsers(required=True)
    runtimes = commands.add_parser("runtime", help="実行基盤の登録").add_subparsers(required=True)

    def sub(group, verb, handler):
        p = group.add_parser(verb)
        p.add_argument("name")
        p.set_defaults(action="extension", handler=handler)
        return p

    sub(agents, "show", agent_show)
    skills = commands.add_parser("skill", help="共有スキルの管理").add_subparsers(required=True)
    sub(skills, "add", skill_add).add_argument("--instructions", required=True)
    a = sub(agents, "add", agent_add)
    a.add_argument("--instructions", required=True)
    a.add_argument("--description", help="チーム内で公開する責務（240字以内）")
    a.add_argument("--skill", dest="skills", action="append", default=[])
    r = sub(runtimes, "add", runtime_add)
    r.add_argument("--command", dest="argv", nargs=argparse.REMAINDER, required=True)
    d = sub(targets, "add", deployment_add)
    d.add_argument("--agent", required=True)
    d.add_argument("--host", default="local")
    d.add_argument("--delivery", action="store_true")
    d.add_argument("--tool", dest="tools", action="append")
    d.add_argument("--model")
    d.add_argument("--runtime", required=True)
    d.add_argument("--environment", dest="env")
    t = sub(teams, "add", team_add)
    t.add_argument("--member", action="append", required=True)
    t.add_argument("--proposer", action="append")
    t.add_argument("--approver", default="secretary")
    w = sub(flows, "create", workflow_create)
    w.add_argument("--team", required=True)
    w.add_argument("--step", dest="steps", action="append", required=True)
    sub(flows, "check", workflow_check)
    from .workflow_parts import mock, parts

    lookup = flows.add_parser("parts", help="目的別の標準手順と呼出例")
    lookup.add_argument("query", nargs="?", default="")
    lookup.add_argument("--detail")
    lookup.set_defaults(action="extension", handler=parts)
    trial = sub(flows, "mock", mock)
    trial.add_argument("--team", required=True)
    trial.add_argument("--by", dest="role", default="secretary", help="実行元の役割")
    trial.add_argument("--scenario", help="結果列と期待経路を指定する JSON ファイル")
    trial.add_argument("--draft", action="store_true")
    from . import compiler

    for verb, handler in [("generate", compiler.generate), ("publish", compiler.publish)]:
        flow = sub(flows, verb, handler)
        flow.add_argument("--source", required=True)
        flow.add_argument("--team", required=True)
    for field in ("by", "tested", "approval", "tests"):
        flow.add_argument("--" + field, required=True)
    sub(flows, "withdraw", compiler.withdraw).add_argument("--by", required=True)
    from .environments import inventory

    for group, folder in [(runtimes, "runtimes"), (agents, "agents"), (skills, "skills")]:
        group.add_parser("list").set_defaults(action="extension", handler=inventory, folder=folder)
