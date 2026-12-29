"""Native ACP harness conventions. No organization or workflow policy here."""

import json
import logging
import re
import shlex
import subprocess
from contextlib import contextmanager
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path, PurePosixPath, PureWindowsPath

from acp.exceptions import RequestError

from . import hosts, receiver, wsl
from .budgets import amount
from .organization import read_markdown


class HarnessError(ValueError):
    """A deployment or role check failed before the task was sent."""

    def __init__(self, message, *, stage=None):
        super().__init__(message)
        self.stage = stage


def failure(stage, error):
    """Keep only the phase and exception metadata, never commands or stderr."""
    while error.__cause__ is not None:
        error = error.__cause__
    code = f"{stage}:{type(error).__name__}"
    if isinstance(error, subprocess.TimeoutExpired):
        code += f":{error.timeout}s"
    elif isinstance(error, subprocess.CalledProcessError):
        code += f":exit={error.returncode}"
    return code


def kind(command):
    argv = command[4:] if wsl.distribution(command) else command
    path = PureWindowsPath(argv[0])
    exe = (
        path.stem.lower() if path.suffix.lower() in (".exe", ".cmd", ".bat") else path.name.lower()
    )
    if exe in ("kiro-cli", "agy", "antigravity", "muse") and argv[1:2] == ["acp"]:
        return {"kiro-cli": "kiro", "agy": "agy", "antigravity": "agy", "muse": "muse"}.get(exe)
    for adapter, native in (("codex-acp", "codex"), ("claude-agent-acp", "claude")):
        if exe == adapter or (
            exe == "node" and len(argv) > 1 and adapter in PureWindowsPath(argv[1]).parts
        ):
            return native
    return None


def message_phase(meta):
    """Only interpret recognised vendor metadata, never infer a phase from prose."""
    vendor = meta.get("jetbrains")
    air = vendor.get("air") if isinstance(vendor, dict) else None
    phase = air.get("phase") if isinstance(air, dict) else None
    return phase if phase in ("commentary", "final_answer") else None


def kiro_tools(config):
    """A missing list selects built-ins. Never widen an explicit empty list."""
    if not isinstance(config, dict) or config.keys() - {"tools"}:
        raise ValueError("harness には tools を指定してください。")
    tools = config.get("tools", ["@builtin"])
    if (
        not isinstance(tools, list)
        or not all(t in ("read", "write", "shell", "web", "subagent", "@builtin") for t in tools)
        or len(set(tools)) != len(tools)
        or ("@builtin" in tools and len(tools) != 1)
    ):
        raise ValueError(
            "harness.tools は '@builtin' または read, write, shell, web, subagent のリストです。"
        )
    return tuple(tools)


def launch_at(target, path):
    """Start the configured command at an already verified native directory."""
    if target.remote:
        argv, _ = hosts.launch(target.remote, target.command, "probe")
        argv[-1] = f"cd {shlex.quote(path)} && exec {shlex.join(target.command)}"
        return argv
    if wsl.distribution(target.command):
        return [*target.command[:3], "--cd", path, *target.command[3:]]
    return target.command


def project_path(target, workspace):
    if target.remote:
        return PurePosixPath(target.remote["root"]) / workspace.name
    if wsl.distribution(target.command):
        _, remote = wsl.launch(target.command, workspace)
        return PurePosixPath(remote)
    return workspace


def launch_role(target, project, asset_path):
    """The project remains the work location. Only the agent startup cwd differs."""
    path = str(receiver.role_directory(project, Path(asset_path).name))
    return launch_at(target, path), path


def files(root, target, native):
    """Render only the selected role and its transitive skill set."""
    folder = ".claude" if native == "claude" else ".agents"
    if native == "kiro":
        role = "agokit-" + target.agent
        config = {
            "name": role,
            "description": target.agent,
            "prompt": target.instructions,
            "tools": target.harness_tools,
            "resources": ["skill://" + key for key in target.skills],
        }
        yield f".kiro/agents/{role}.json", json.dumps(config, ensure_ascii=False).encode()
    else:
        if native == "muse" and "--trust-workspace" not in target.command:
            raise ValueError(
                "Muse の定義とスキルを読ませるには、配布先の信頼範囲を確認し muse acp --trust-workspace を明示してください。"
            )
        yield "CLAUDE.md" if native == "claude" else "AGENTS.md", target.instructions.encode()
    from .starter import guide_paths

    for name in guide_paths(root, target):
        path = root / name
        if path.resolve() != path:
            raise ValueError("管理手順のリンク先を確認してください。")
        yield folder + "/" + name, path.read_bytes()
    for key, body in target.skills.items():
        source = root / "skills" / key / "SKILL.md"
        if source.resolve() != source:
            raise ValueError("スキル定義のリンク先を確認してください。")
        meta, _ = read_markdown(source)
        if isinstance(meta.get("description"), str) and meta["description"].strip():
            yield f"{folder}/skills/{key}/SKILL.md", source.read_bytes()
            continue
        description = body.splitlines()[0].lstrip("# ").strip()[:100] or key
        header = json.dumps(description, ensure_ascii=False)
        yield (
            f"{folder}/skills/{key}/SKILL.md",
            f"---\nname: {key}\ndescription: {header}\n---\n{body}\n".encode(),
        )


async def new_session(conn, cwd, target, *, native=None, project=None):
    options = {}
    if native == "kiro":
        options["kiro"] = {"modeId": "agokit-" + target.agent}
    if native and project:
        options["additional_directories"] = [project]
    session = await conn.new_session(cwd=cwd, mcp_servers=[], **options)
    verify_role(session, target, native)
    return session


def verify_role(session, target, native):
    if (
        native == "kiro"
        and getattr(getattr(session, "modes", None), "current_mode_id", None)
        != "agokit-" + target.agent
    ):
        raise HarnessError("Kiro の担当モードが一致しません。配布と v3 の設定を確認してください。")


@contextmanager
def codex_notifications():
    # Python SDK 1.1 has no route for this optional Codex status notification.
    # Only ignore its method-not-found log. Never ignore request failures.
    def supported(record):
        return not (
            record.args == ("quota/status_update",)
            and record.exc_info
            and isinstance(record.exc_info[1], RequestError)
            and record.exc_info[1].code == -32601
        )

    logger = logging.getLogger("acp.connection")
    logger.addFilter(supported)
    try:
        yield
    finally:
        logger.removeFilter(supported)


def kiro_catalog(target):
    cmd = target.command
    offset = 4 if not target.remote and wsl.distribution(cmd) else 0
    if kind(cmd) != "kiro":
        return []
    args = [cmd[offset], "chat", "--list-models"]
    if target.remote:
        argv, _ = hosts.launch(target.remote, args, "probe")
        argv[-1] = "exec " + shlex.join(args)
    else:
        argv = [*cmd[:offset], *args]
    result = subprocess.run(
        argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=True
    )
    return re.findall(r"(?m)^[ *]+([\w.:-]+)\s+[\d.]+x\s+credits\b", result.stdout.decode())


def shared_picker(info):
    meta = getattr(info.agent_capabilities, "field_meta", None)
    kiro = meta.get("kiro") if isinstance(meta, dict) else None
    return isinstance(kiro, dict) and kiro.get("sharedModelPicker") is True


def kiro_metadata(meter, meta, usage):
    if not isinstance(meta, dict) or meter.closed:
        return
    # KAS session_usage.credits is cumulative, including restored turns.
    if meta.get("kind") == "turn_completion":
        summaries = meta.get("promptTurnSummaries")
        for entry in summaries if isinstance(summaries, list) else []:
            if not isinstance(entry, dict) or entry.get("unit") != "credit":
                continue
            try:
                raw = Decimal(str(entry["usage"]))
                if not raw.is_finite() or raw < 0:
                    raise ValueError("不正な利用実績です。")
                value = raw.quantize(Decimal("0.000000000001"), rounding=ROUND_CEILING)
                amount(value)
            except (KeyError, ValueError, InvalidOperation):
                meter.conflict = True
            else:
                meter.conflict |= meter.credit is not None and meter.credit != value
                meter.credit = value
        if meter.conflict:
            usage.pop("credits", None)
        elif meter.credit is not None:
            usage["credits"] = str(meter.credit)
    data = meta.get("breakdown")
    if isinstance(data, dict):
        usage["context_breakdown"] = {
            k: data[k]["tokens"]
            for k in (
                "tools",
                "contextFiles",
                "memory",
                "kiroResponses",
                "yourPrompts",
                "sessionFiles",
            )
            if isinstance(data.get(k), dict)
            and type(data[k].get("tokens")) is int
            and data[k]["tokens"] >= 0
        }
