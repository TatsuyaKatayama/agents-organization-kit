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
            args = (Organization.load(self.root), name, DOCS / filename, team)
            candidate = generate(*args)
            publish(*args, "secretary", candidate["candidate"], "isolated fixture", "syntax")
            self.assertTrue(self.run_cli("workflow", "check", name)["ok"])
            self.assertNotIn(name, [r["name"] for r in self.run_cli("workflow", "list")])

    def test_catalog_and_links(self):
        text = (DOCS / "機能カタログ.md").read_text(encoding="utf8").split("## CLIの全入口")[1]
        actual = re.findall(r"^\| `([^\x60]+)` \| ([^|]+) \|$", text, re.MULTILINE)
        expected = [
            (key, "、".join(children(cmd)) or "直接実行") for key, cmd in children(parser()).items()
        ]
        self.assertEqual(actual, expected)
        for name in [
            "機能カタログ",
            "ワークフロー構築ガイド",
            "資料整合性記録",
            "YAMLワークフロー運用",
            "rtm/機能発見と再利用",
        ]:
            path = DOCS / (name + ".md")
            for ref in re.findall(r"\]\(([^)]+)\)", path.read_text(encoding="utf8")):
                self.assertTrue((path.parent / ref.split("#")[0]).is_file(), ref)
