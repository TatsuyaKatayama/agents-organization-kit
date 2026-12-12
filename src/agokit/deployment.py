"""Resolve a local deployment without launching its runtime."""

import hashlib
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

import yaml

from .organization import Organization, read_markdown, validate_id


def definition(org: Organization, folder: str, name: str, fields: set[str]) -> dict:
    path = org.root / folder / f"{validate_id(name)}.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or set(data) != fields:
        raise ValueError(f"{path.name}: 定義項目は {', '.join(sorted(fields))} です。")
    return data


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

    def summary(self):
        encoded = json.dumps(vars(self), ensure_ascii=False).encode()
        return {
            "deployment": self.name,
            "agent": self.agent,
            "host": "local",
            "runtime": self.runtime,
            "protocol": "acp",
            "transport": "stdio",
            "command": self.command,
            "skills": list(self.skills),
            "revision": hashlib.sha256(encoded).hexdigest(),
        }

    def prompt(self, task: str):
        parts = [f"# 担当 {self.agent}\n{self.instructions}"]
        parts.extend(f"# 共有スキル {key}\n{body}" for key, body in self.skills.items())
        parts.append(f"# 今回の依頼\n{task}")
        return "\n\n".join(parts)

    @classmethod
    def load(cls, org: Organization, name: str, *, resolve=True):
        cfg = definition(org, "deployments", name, {"agent", "host", "runtime"})
        if cfg["host"] != "local":
            raise ValueError("現在のホストは local のみ指定できます。")
        agent = validate_id(cfg["agent"])
        if agent not in org.agents:
            raise ValueError(f"未登録のエージェントです: {agent}")
        runtime = validate_id(cfg["runtime"])
        spec = definition(org, "runtimes", runtime, {"protocol", "transport", "command"})
        if (spec["protocol"], spec["transport"]) != ("acp", "stdio"):
            raise ValueError("現在は ACP の stdio 接続のみ利用できます。")
        cmd = spec["command"]
        if isinstance(cmd, dict):
            cmd = cmd.get("windows" if os.name == "nt" else "linux")
        if (
            not isinstance(cmd, list)
            or not cmd
            or not all(isinstance(arg, str) and arg.strip() and "\x00" not in arg for arg in cmd)
        ):
            raise ValueError("command は実行ファイルと引数のリストで指定してください。")
        if not Path(cmd[0]).is_absolute() and Path(cmd[0]).name != cmd[0]:
            raise ValueError("実行ファイルは絶対パスまたは PATH 上の名前で指定してください。")
        if resolve:
            exe = shutil.which(cmd[0])
            if not exe:
                raise ValueError(f"実行ファイルが見つかりません: {cmd[0]}")
            cmd = [str(Path(exe).absolute()), *cmd[1:]]
        meta, body = read_markdown(org.root / "agents" / f"{agent}.md")
        if not body:
            raise ValueError(f"{agent}: 指示の本文が必要です。")
        instructions = f"{meta.get('description', '')}\n{body}".strip()
        return cls(
            name,
            agent,
            runtime,
            cmd,
            instructions,
            skill_texts(org, agent),
        )


def deployments(org: Organization):
    return [
        Deployment.load(org, p.stem).summary()
        for p in sorted((org.root / "deployments").glob("*.yaml"))
    ]
