"""Convert the OpenCAE workshop assets into a separate agokit organization."""

import argparse
import json
import re
import shutil
from pathlib import Path

import yaml

from agokit.ledger import connect
from agokit.organization import Organization, initialize, validate_id
from agokit.packages import assets

ROLES = {
    "leader": "cfdLeader_v2",
    "calculation": "foamer",
    "verification": "ofChecker",
    "direction": "viz_director",
    "rendering": "viz_renderer",
    "calculation_leader": "cfdLeader",
}


def convert(source: Path, root: Path):
    source = source.resolve()
    root = root.resolve()
    initialize(root)
    extra = []
    members = {}
    skills = set()

    def write(name, content):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def config(name, data):
        write(name, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))

    for role, name in ROLES.items():
        original = source / "agents" / f"{name}.json"
        agent = json.loads(original.read_text(encoding="utf-8-sig"))
        selected = []
        for ref in agent["resources"]:
            match = re.fullmatch(r"skill://~/.kiro/crew/skills/([^/]+)/SKILL.md", ref)
            if not match:
                raise ValueError(f"未対応の参照: {ref}")
            selected.append(validate_id(match[1]))
        skills.update(selected)
        meta = {"id": name, "description": agent["description"], "skills": selected}
        header = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False)
        write(f"agents/{name}.md", f"---\n{header}---\n\n{agent['prompt']}\n")
        config(
            f"deployments/{name}.yaml",
            {"agent": name, "host": "local", "runtime": "workshop", "environment": "workshop"},
        )
        members[role] = name
        tool_file = f"tools/{name}.yaml"
        config(
            tool_file,
            {"tools": agent.get("tools", []), "allowedTools": agent.get("allowedTools", [])},
        )
        extra.append(tool_file)

    for skill in sorted(skills):
        folder = source / "skills" / skill
        for item in folder.rglob("*"):
            if not item.is_file() or item.is_symlink() or "__pycache__" in item.parts:
                continue
            rel = item.relative_to(source).as_posix()
            if item.name.startswith(".") or item.suffix not in (".md", ".py", ".yaml"):
                continue
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, dest)
            if item.name != "SKILL.md":
                extra.append(rel)
    config(
        "runtimes/workshop.yaml",
        {"protocol": "acp", "transport": "stdio", "command": ["codex-acp"]},
    )
    config(
        "teams/openfoam.yaml",
        {
            "members": members,
            "proposers": ["secretary", "leader", "calculation", "verification"],
            "approver": "secretary",
        },
    )
    config(
        "environments/workshop.yaml",
        {
            "description": "OpenFOAM・ParaView の講習用 Docker イメージ",
            "tools": ["workshop-image"],
        },
    )
    extra.append("environments/workshop.yaml")
    inspect = [
        "docker",
        "image",
        "inspect",
        "--format",
        "{{.Id}}",
        "opencae-workshop2026-env/cfd-tools:of2606-r2",
    ]
    config("tools/workshop-image.yaml", {"command": inspect, "probe": inspect, "expect": "sha256:"})
    for license_name in ("LICENSE", "LICENSE.md"):
        name = f"licenses/openfoam/{license_name}"
        write(name, (source / license_name).read_text(encoding="utf-8-sig"))
        extra.append(name)
    write(
        "licenses/openfoam/SOURCE.md",
        "# OpenCAE Symposium 2026 B4\n\nCopyright (c) 2026 TatsuyaKatayama\n\n"
        "https://github.com/TatsuyaKatayama/kiro-crew-assets-ocae2026\n\n"
        "JSON の指示とツール設定を Markdown と YAML に変換。スキルの内容は原文のまま。\n"
        "利用条件は同梱の LICENSE と LICENSE.md を参照してください。\n",
    )
    extra.append("licenses/openfoam/SOURCE.md")
    fixtures = Path(__file__).resolve().with_name("workshop")
    config(
        "workflows/handoff.dependencies.yaml",
        {
            "children": [
                {"name": "prepare_case", "role": "calculation"},
                {"name": "verify_case", "role": "verification"},
            ]
        },
    )
    extra.append("workflows/handoff.dependencies.yaml")
    for path in sorted(fixtures.glob("*.py")):
        target = f"workflows/{path.name}"
        write(target, path.read_text(encoding="utf-8"))
        extra.append(target)
    write("tests/openfoam.yaml", (fixtures / "openfoam.yaml").read_text(encoding="utf-8"))
    extra.append("tests/openfoam.yaml")
    config("packages/openfoam.yaml", {"include": sorted(extra)})
    org = Organization.load(root)
    with connect(org):
        return len(assets(org, "openfoam"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    print(f"{convert(args.source, args.root)} files")
