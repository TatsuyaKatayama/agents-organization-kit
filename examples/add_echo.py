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
        "deployments/checker-local.yaml": "agent: checker\nhost: local\nruntime: echo\nenvironment: local-tools\n",
        "environments/local-tools.yaml": "tools: [python-version]\n",
        "tools/python-version.yaml": yaml.safe_dump(
            {
                "command": {"windows": ["python", "--version"], "linux": ["python3", "--version"]},
                "probe": {"windows": ["python", "--version"], "linux": ["python3", "--version"]},
                "expect": "Python 3.",
            }
        ),
        "packages/demo.yaml": """include:
  - workflows/request.dependencies.yaml
  - workflows/contract.dependencies.yaml
  - workflows/request.py
  - workflows/review.py
  - workflows/contract.py
  - tests/demo.yaml
""",
        "tests/demo.yaml": """variants:
  team: contract
cases:
  handoff:
    input: "確認を依頼します"
    expected: "OK"
""",
        "workflows/request.dependencies.yaml": "children: [{name: review}]",
        "workflows/contract.dependencies.yaml": "children: [{name: review}]",
        "workflows/contract.py": """async def run(ctx, task):
    child = await ctx.run("review", task)
    answer = child["response"]
    ok = "合否とその根拠" in answer and "agokit-management" not in answer
    ctx.review(child["job"], ok, "必要な手順と未指定スキルの混入を検査")
    return "OK" if ok else "NG"
""",
        "teams/demo.yaml": """members:
  reviewer: checker-local
proposers: [secretary, reviewer]
approver: secretary
""",
        "workflows/review.py": """async def run(ctx, task):
    reply = await ctx.consult("reviewer", task)
    ctx.note("担当者からの回答を確認")
    if reply["state"] != "approval":
        raise ValueError("正常な回答がありません。")
    if ctx.role == ctx.team.approver:
        ok = task in reply["response"]
        ctx.review(reply["job"], ok, "依頼文の一致を検査")
        if not ok:
            raise ValueError("依頼文が一致しません。")
    return reply["response"]
""",
        "workflows/request.py": """async def run(ctx, task):
    child = await ctx.run("review", task)
    if ctx.role == ctx.team.approver:
        ctx.review(child["job"], True, "照合の成功を確認")
    return child["response"]
""",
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
