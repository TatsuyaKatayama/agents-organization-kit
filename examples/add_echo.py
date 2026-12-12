"""Add a local, offline ACP demonstration to an initialized organization."""

import sys
from pathlib import Path

import yaml


def add_echo(root: Path):
    if not (root / "organization.yaml").is_file():
        raise ValueError("組織のルートディレクトリで実行してください。")
    runtime = {
        "protocol": "acp",
        "transport": "stdio",
        "command": [sys.executable, str(Path(__file__).resolve().with_name("echo_acp.py"))],
    }
    definitions = {
        "agents/checker.md": """---
id: checker
description: 動作確認担当
skills: [review]
---

依頼された条件を確認する。
""",
        "skills/review/SKILL.md": """---
name: review
description: 判定手順
---

合否とその根拠を報告する。
""",
        "runtimes/echo.yaml": yaml.safe_dump(runtime, allow_unicode=True),
        "deployments/checker-local.yaml": "agent: checker\nhost: local\nruntime: echo\n",
    }
    for name in definitions:
        if (root / name).exists():
            raise FileExistsError(name)
    for name, text in definitions.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as out:
            out.write(text)


if __name__ == "__main__":
    add_echo(Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd())
