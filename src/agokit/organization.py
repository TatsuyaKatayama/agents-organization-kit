"""Organization files are portable. The runtime database is local."""

import os
import re
import shutil
from contextlib import suppress
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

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


def _check_empty(root: Path, stage: Path | None = None) -> None:
    if not root.is_dir() or any(p.name != ".git" and p != stage for p in root.iterdir()):
        raise ValueError("初期化には空のディレクトリを指定してください（.git は可）。")


def _publish(stage: Path, root: Path) -> None:
    # Never merge directories. Publish the discovery marker last.
    marker = stage / "organization.yaml"
    entries = sorted(stage.rglob("*"), key=lambda p: (p == marker, len(p.parts)))
    _check_empty(root, stage)
    created = []
    try:
        for source in entries:
            target = root / source.relative_to(stage)
            if source.is_dir():
                target.mkdir()
                created.append((target, target.stat(), True))
            else:
                with source.open("rb") as reader, target.open("xb") as writer:
                    created.append((target, os.fstat(writer.fileno()), False))
                    shutil.copyfileobj(reader, writer)
    except BaseException:
        for path, original, directory in reversed(created):
            # A competing writer may have replaced a file or populated a directory.
            with suppress(OSError):
                if path.resolve() == path and os.path.samestat(original, path.stat()):
                    path.rmdir() if directory else path.unlink()
        raise


def initialize(path: Path, *, with_ledger: bool = False) -> dict:
    root = path.resolve()
    missing = []
    for parent in (root, *root.parents):
        if parent.exists():
            break
        missing.append(parent)
    made = []
    try:
        for folder in reversed(missing):
            folder.mkdir()
            made.append(folder)
        _check_empty(root)
        with TemporaryDirectory(dir=root, prefix=".init-") as temp:
            stage = Path(temp)
            _prepare(stage, root.name)
            if with_ledger:
                from .ledger import connect

                with connect(Organization.load(stage)):
                    pass
            _publish(stage, root)
    except BaseException:
        for folder in reversed(made):
            with suppress(OSError):
                folder.rmdir()
        raise
    return {"root": str(root), "agent_file": "agents/secretary.md"}


def _prepare(root: Path, organization_name: str) -> None:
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
    config = {"name": organization_name, "secretary": "secretary"}
    (root / "organization.yaml").write_text(
        yaml.safe_dump(config, allow_unicode=True), encoding="utf-8"
    )
    from .design_cli import install

    install(Organization.load(root, draft=True))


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
