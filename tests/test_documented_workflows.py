"""Exercise shipped examples and check discovery links against this checkout."""

import argparse
import re
from pathlib import Path

from test_cli import OrganizationCase

from agokit.cli import parser
from agokit.compiler import generate, publish
from agokit.organization import Organization

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


def children(command):
    return next(
        (a.choices for a in command._actions if isinstance(a, argparse._SubParsersAction)), {}
    )


class DocumentedWorkflows(OrganizationCase):
    def test_public_examples(self):
        self.run_cli("runtime", "add", "engine", "--command", "python")
        for team, roles, filename, name in [
            ("pair", ["kas", "codex"], "workflow-generated.yaml", "assess"),
            ("panel", ["alpha", "beta", "gamma"], "meeting-example.yaml", "verify"),
        ]:
            members = []
            for role in roles:
                self.run_cli("agent", "add", role, "--instructions", "fixture")
                self.run_cli("deployment", "add", role, "--agent", role, "--runtime", "engine")
                members.extend(["--member", role + "=" + role])
            self.run_cli("team", "add", team, *members)
            args = (Organization.load(self.root), name, DOCS / "examples" / filename, team)
            candidate = generate(*args)
            publish(*args, "secretary", candidate["candidate"], "isolated fixture", "syntax")
            self.assertTrue(self.run_cli("workflow", "check", name)["ok"])
            self.assertNotIn(name, [r["name"] for r in self.run_cli("workflow", "list")])

    def test_requirements_summary(self):
        columns = ["実装", "部分", "未実装", "未検証", "対象外"]
        counts = dict.fromkeys(columns, 0)
        ids = set()
        for path in (DOCS / "rtm").glob("*.md"):
            status = None
            for line in path.read_text(encoding="utf8").splitlines():
                cells = [v.strip() for v in line.split("|")[1:-1]]
                if not cells:
                    status = None
                    continue
                if cells[0] == "ID":
                    status = next((i for i, v in enumerate(cells) if v in ("判定", "状態")), None)
                elif status is not None and re.fullmatch("[A-Z][A-Z0-9_-]*[0-9]+", cells[0]):
                    self.assertNotIn(cells[0], ids)
                    ids.add(cells[0])
                    counts[cells[status]] += 1
        summary = (DOCS / "RTM.md").read_text(encoding="utf8")
        line = next(s for s in summary.splitlines() if s.startswith("| **合計**"))
        self.assertEqual([int(n) for n in re.findall("[0-9]+", line)], [len(ids), *counts.values()])

    def test_standard_contracts(self):
        from agokit.library import DEFINITIONS
        from agokit.service_runtime import CONTRACTS
        from agokit.workflow_parts import PURPOSES

        text = (DOCS / "reference/標準ワークフロー一覧.md").read_text(encoding="utf8")
        self.assertEqual(set(CONTRACTS), set(DEFINITIONS) | {"review-organization"})
        self.assertEqual(
            [line for line in text.splitlines() if line.startswith("| `")],
            [
                f"| `{key}` | {PURPOSES[key]} | {args} | {ops} |"
                for key, (args, ops) in CONTRACTS.items()
            ],
        )

    def test_catalog_and_links(self):
        text = (
            (DOCS / "reference/機能カタログ.md")
            .read_text(encoding="utf8")
            .split("## CLIの全入口")[1]
        )
        actual = re.findall(r"^\| `([^\x60]+)` \| ([^|]+) \|$", text, re.MULTILINE)
        expected = [
            (key, "、".join(children(cmd)) or "直接実行") for key, cmd in children(parser()).items()
        ]
        self.assertEqual(actual, expected)
        pages = [ROOT / "README.md", DOCS / "README.md", DOCS / "RTM.md"]
        for folder in ("architecture", "design", "manual", "reference", "rtm", "verification"):
            pages.extend((DOCS / folder).rglob("*.md"))
        for path in pages:
            for ref in re.findall(r"\]\(([^)\n]+)\)", path.read_text(encoding="utf8")):
                if ref.startswith(("https:", "http:", "mailto:", "#")):
                    continue
                target = path.parent / ref.split("#")[0]
                self.assertTrue(target.is_file(), (path, ref))
