"""Organization files are portable. The runtime database is local."""

import re
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

import yaml


def validate_id(value: str, *, project: bool = False) -> str:
    pattern = r"[a-z0-9][a-z0-9_-]{0,63}" if project else r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}"
    if (
        not isinstance(value, str)
        or not re.fullmatch(pattern, value)
        or re.fullmatch(r"con|prn|aux|nul|(?:com|lpt)[0-9]", value, re.IGNORECASE)
    ):
        raise ValueError(
            f"無効な ID: {value!r}。使用できる形式は {pattern} です。Windows の予約名は使えません。"
        )
    return value


def initialize(path: Path) -> dict:
    root = path.resolve()
    if root.exists() and (not root.is_dir() or any(p.name != ".git" for p in root.iterdir())):
        raise ValueError("初期化には空のディレクトリを指定してください（.git は可）。")

    root.mkdir(parents=True, exist_ok=True)
    for name in (
        "agents",
        "skills/agokit-management",
        "teams",
        "tools",
        "environments",
        "hosts",
        "runtimes",
        "deployments",
        "workflows",
        "tests",
        "packages",
        "workspaces",
    ):
        (root / name).mkdir(parents=True)

    templates = files("agokit") / "templates"
    for source, target in (
        ("secretary.md", "agents/secretary.md"),
        ("management.md", "skills/agokit-management/SKILL.md"),
    ):
        (root / target).write_bytes((templates / source).read_bytes())
    (root / ".gitignore").write_text("/.agokit/\n/workspaces/\n.env\n", encoding="utf-8")
    config = {"name": root.name, "secretary": "secretary"}
    (root / "organization.yaml").write_text(
        yaml.safe_dump(config, allow_unicode=True), encoding="utf-8"
    )
    return {"root": str(root), "agent_file": "agents/secretary.md"}


def read_markdown(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8-sig")
    parts = re.split(r"^---[ \t]*$", text, maxsplit=2, flags=re.MULTILINE)
    if len(parts) != 3 or parts[0].strip():
        raise ValueError(f"{path.name}: YAML フロントマターが必要です。")
    meta = yaml.safe_load(parts[1])
    if not isinstance(meta, dict) or not meta:
        raise ValueError(f"{path.name}: フロントマターはマッピングで指定してください。")
    return meta, parts[2].strip()


@dataclass(frozen=True)
class Organization:
    root: Path
    name: str
    secretary: str
    agents: dict[str, list[str]]
    home: Path | None = None

    @property
    def base(self):
        return self.home or self.root

    @classmethod
    def load(cls, path: Path, *, draft=False):
        start = path.resolve()
        for root in (start, *start.parents):
            config = root / "organization.yaml"
            if config.is_file():
                break
        else:
            raise ValueError(
                "組織が見つかりません。組織内で実行するか agokit init で作成してください。"
            )

        home = None
        if not draft:
            from .configuration import active_root

            active = active_root(root)
            if active:
                home, root = root, active
                config = root / "organization.yaml"
        data = yaml.safe_load(config.read_text(encoding="utf-8-sig"))
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("name"), str)
            or not data["name"].strip()
        ):
            raise ValueError("organization.yaml に name を指定してください。")
        secretary = validate_id(data.get("secretary"))
        agents = {}
        known_names = set()
        shared_skills = {
            skill.parent.name for skill in (root / "skills").glob("*/SKILL.md") if skill.is_file()
        }
        for agent in sorted((root / "agents").glob("*.md")):
            if agent.stem.lower() in known_names:
                raise ValueError(
                    f"大文字・小文字だけが異なるエージェントが存在します: {agent.name}"
                )
            known_names.add(agent.stem.lower())
            meta, _ = read_markdown(agent)
            if meta.get("id") != validate_id(agent.stem):
                raise ValueError(f"{agent.name}: id をファイル名に合わせてください。")
            skills = meta.get("skills", [])
            if not isinstance(skills, list) or not all(isinstance(s, str) for s in skills):
                raise ValueError(f"{agent.name}: skills はリストで指定してください。")
            for skill in skills:
                if validate_id(skill) not in shared_skills:
                    raise ValueError(f"{agent.name}: 共有スキル {skill} が見つかりません。")
            agents[agent.stem] = skills
        if secretary not in agents:
            raise ValueError(f"秘書の定義 agents/{secretary}.md が見つかりません。")
        return cls(root, data["name"], secretary, agents, home)

    def workspace(self, project: str) -> Path:
        path = self.base / "workspaces" / validate_id(project, project=True)
        if path.resolve() != path:
            raise ValueError("ワークスペースのリンク先が標準の作業場所と異なります。")
        return path
