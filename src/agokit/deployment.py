"""Resolve a deployment without launching its runtime."""

import hashlib
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

import yaml

from .organization import Organization, read_markdown, validate_id


def definition(
    org: Organization, folder: str, name: str, fields: set[str], optional=frozenset()
) -> dict:
    path = org.root / folder / f"{validate_id(name)}.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not fields <= set(data) <= fields | optional:
        raise ValueError(f"{path.name}: 定義項目は {', '.join(sorted(fields))} です。")
    return data


def command(value, resolve=True, *, allow_posix=False):
    cmd = value.get("windows" if os.name == "nt" else "linux") if isinstance(value, dict) else value
    if (
        not isinstance(cmd, list)
        or not cmd
        or not all(isinstance(arg, str) and arg.strip() and "\x00" not in arg for arg in cmd)
    ):
        raise ValueError("command は実行ファイルと引数のリストで指定してください。")
    if allow_posix and not resolve and cmd[0].startswith("/"):
        return cmd
    if not Path(cmd[0]).is_absolute() and Path(cmd[0]).name != cmd[0]:
        raise ValueError("実行ファイルは絶対パスまたは PATH 上の名前で指定してください。")
    if not resolve:
        return cmd
    exe = shutil.which(cmd[0])
    if not exe:
        raise ValueError(f"実行ファイルが見つかりません: {cmd[0]}")
    return [str(Path(exe).absolute()), *cmd[1:]]


def environment(org, name):
    cfg = definition(org, "environments", name, {"tools"}, {"platforms", "description"})
    tools = cfg["tools"]
    platforms = cfg.get("platforms", ["windows", "linux"])
    if (
        not isinstance(platforms, list)
        or not platforms
        or not all(p in ("linux", "windows") for p in platforms)
    ):
        raise ValueError("platforms は windows または linux のリストです。")
    if not isinstance(tools, list) or not tools:
        raise ValueError("tools はツール ID のリストです。")
    result = {}
    for key in tools:
        tool = definition(org, "tools", key, {"command"}, {"probe", "expect"})
        command(tool["command"], False)
        if "probe" in tool:
            command(tool["probe"], False)
        if "expect" in tool and ("probe" not in tool or not isinstance(tool["expect"], str)):
            raise ValueError("expect には probe と照合する文字列が必要です。")
        result[key] = tool
    return {"name": name, "platforms": platforms, "tools": result}


def skill_texts(org: Organization, agent: str) -> dict[str, str]:
    """Collect dependencies before dependents. Never scan unrelated skill contents."""
    selected = {}
    visiting = set()

    def include(skill):
        validate_id(skill)
        if skill in selected:
            return
        if skill in visiting:
            raise ValueError(f"スキルの循環参照: {skill}")
        visiting.add(skill)
        path = org.root / "skills" / skill / "SKILL.md"
        if not path.is_file() or not path.resolve().is_relative_to(org.root / "skills"):
            raise ValueError(f"共有スキルが存在しないか共有領域外です: {skill}")
        meta, body = read_markdown(path)
        if meta.get("name") != skill or not body:
            raise ValueError(f"{skill}: name と本文を確認してください。")
        requires = meta.get("requires", [])
        if not isinstance(requires, list) or not all(isinstance(s, str) for s in requires):
            raise ValueError(f"{skill}: requires はスキル ID のリストで指定してください。")
        for dependency in requires:
            include(dependency)
        selected[skill] = body
        visiting.remove(skill)

    for skill in org.agents[agent]:
        include(skill)
    return selected


@dataclass(frozen=True)
class Deployment:
    name: str
    agent: str
    runtime: str
    command: list[str]
    instructions: str
    skills: dict[str, str]
    environment: dict | None = None
    remote: dict | None = None

    model: str | None = None
    delivery: dict | None = None
    harness_tools: tuple[str, ...] | None = None

    def summary(self):
        config = vars(self).copy()
        if not self.remote:
            config.pop("remote")
        if self.model is None:
            config.pop("model")
        if not self.delivery:
            config.pop("delivery")
        if self.harness_tools is None:
            config.pop("harness_tools")
        encoded = json.dumps(config, ensure_ascii=False).encode()
        return {
            "deployment": self.name,
            "model": self.model,
            "agent": self.agent,
            "delivery": bool(self.delivery),
            "host": self.remote["name"] if self.remote else "local",
            "runtime": self.runtime,
            "protocol": "acp",
            "transport": "stdio",
            "command": self.command,
            "skills": list(self.skills),
            "environment": self.environment and self.environment["name"],
            "tools": list(self.environment["tools"]) if self.environment else [],
            **self.harness_summary(),
            "revision": hashlib.sha256(encoded).hexdigest(),
        }

    def harness_summary(self):
        return {} if self.harness_tools is None else {"harness_tools": list(self.harness_tools)}

    @property
    def native(self):
        return (self.delivery or {}).get("harness")

    def prompt(self, task: str, *, contacts=None):
        context = ""
        if contacts:
            context = "関係者（役割と公開責務） " + json.dumps(
                contacts, ensure_ascii=False, separators=(",", ":")
            )
        if self.native:
            return f"{context}\n{task}" if context else task
        parts = [f"# 担当 {self.agent}\n{self.instructions}"]
        # Peers may persist everything from the last skill heading up to the task.
        if context:
            parts.append(f"# {context}")
        parts.extend(f"# 共有スキル {key}\n{body}" for key, body in self.skills.items())
        parts.append(f"# 今回の依頼\n{task}")
        return "\n\n".join(parts)

    @classmethod
    def load(cls, org: Organization, name: str, *, resolve=True):
        cfg = definition(
            org,
            "deployments",
            name,
            {"agent", "host", "runtime"},
            {"environment", "model", "delivery", "tools", "harness"},
        )
        if "model" in cfg:
            from .models import validate

            validate(cfg["model"])
        remote = None
        if cfg["host"] != "local":
            from .hosts import profile

            remote = {"name": cfg["host"], **profile(org, cfg["host"])}
            if "environment" in cfg:
                raise ValueError("LAN 配置ではローカルツール環境を指定できません。")
        agent = validate_id(cfg["agent"])
        if agent not in org.agents:
            raise ValueError(f"未登録のエージェントです: {agent}")
        runtime = validate_id(cfg["runtime"])
        spec = definition(org, "runtimes", runtime, {"protocol", "transport", "command"})
        if (spec["protocol"], spec["transport"]) != ("acp", "stdio"):
            raise ValueError("現在は ACP の stdio 接続のみ利用できます。")
        if remote:
            cmd = spec["command"]
            if (
                not isinstance(cmd, list)
                or not cmd
                or not all(isinstance(s, str) and s and "\x00" not in s for s in cmd)
                or not cmd[0].startswith("/")
            ):
                raise ValueError("LAN 実行には絶対パスと引数リストが必要です。")
        else:
            cmd = command(spec["command"], resolve)
        env = environment(org, cfg["environment"]) if "environment" in cfg else None
        meta, body = read_markdown(org.root / "agents" / f"{agent}.md")
        if not body:
            raise ValueError(f"{agent}: 指示の本文が必要です。")
        instructions = f"{meta.get('description', '')}\n{body}".strip()
        target = cls(
            name,
            agent,
            runtime,
            cmd,
            instructions,
            skill_texts(org, agent),
            env,
            remote,
            cfg.get("model"),
        )
        if type(cfg.get("delivery", False)) is not bool or (
            "tools" in cfg and not cfg.get("delivery")
        ):
            raise ValueError("tools には delivery: true が必要です。")
        if "harness" in cfg and not cfg.get("delivery"):
            raise ValueError("harness には delivery: true が必要です。")
        if cfg.get("delivery"):
            from dataclasses import replace

            from . import harness
            from .delivery import describe

            if harness.kind(cmd) == "kiro":
                target = replace(target, harness_tools=harness.kiro_tools(cfg.get("harness", {})))
            elif "harness" in cfg:
                raise ValueError("harness.tools は Kiro のネイティブ配布でのみ指定できます。")

            target = replace(target, delivery=describe(org, target, cfg.get("tools", [])))
        return target


def deployments(org: Organization):
    return [
        Deployment.load(org, p.stem).summary()
        for p in sorted((org.root / "deployments").glob("*.yaml"))
    ]
