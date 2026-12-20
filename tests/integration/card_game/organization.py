"""Build a fresh user extension. No existing runtime, credentials or model are used."""

import json
import shutil
import sys
from pathlib import Path

import yaml

from agokit.ledger import connect
from agokit.organization import Organization, initialize

HERE = Path(__file__).resolve().parent
PLAYERS = ["A", "B", "C", "D"]
POLICIES = yaml.safe_load((HERE / "policies.yaml").read_text(encoding="utf-8"))


def setup(root: Path):
    root = root.resolve()
    initialize(root)

    def config(name, data):
        (root / name).write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    for skill, body in [
        ("card-protocol", "Reply only to addressed operations in JSON."),
        ("comparison", "Rank by descending value. Break ties by player ID.\ntie-break: ascending"),
    ]:
        folder = root / "skills" / skill
        folder.mkdir()
        (folder / "SKILL.md").write_text(f"---\nname: {skill}\n---\n{body}\n", encoding="utf-8")

    # The same peer binary serves every position; only its own ID is supplied.
    for name in [*PLAYERS, "clerk"]:
        (root / "agents" / f"{name}.md").write_text(
            f"---\nid: {name}\nskills: [card-protocol, comparison]\n---\n"
            f"Your ID is {name}. Use only your own hand and received reports.\n",
            encoding="utf-8",
        )
        config(
            f"runtimes/{name}.yaml",
            {
                "protocol": "acp",
                "transport": "stdio",
                "command": [sys.executable, "-I", "-S", str(HERE / "mock_acp.py"), name],
            },
        )
        deploy = {"agent": name, "host": "local", "runtime": name}
        if name == "clerk":
            deploy["environment"] = "sorting"
        config(f"deployments/{name}.yaml", deploy)
    config(
        "tools/sort-two.yaml", {"command": [sys.executable, "-I", "-S", str(HERE / "sort_two.py")]}
    )
    config("environments/sorting.yaml", {"tools": ["sort-two"]})
    for script in ("select.py", "unit.py"):
        shutil.copyfile(HERE / "workflows" / script, root / "workflows" / script)
    config(
        "workflows/select.dependencies.yaml",
        {
            "children": [
                {"name": "unit", "role": p, "teams": ["peer", "bottomup", "hierarchy"]}
                for p in PLAYERS
            ]
            + [{"name": "unit", "role": "clerk", "teams": ["procedure"]}]
        },
    )
    for name, policy in POLICIES.items():
        rules = {"delegate": {}, **policy}
        roles = list(PLAYERS)
        if "clerk" in rules["consult"].get("secretary", []) or "clerk" in rules["delegate"].get(
            "secretary", []
        ):
            roles.append("clerk")
        config(
            f"teams/{name}.yaml",
            {
                "members": {r: r for r in roles},
                "proposers": rules.pop("proposers", ["secretary"]),
                "approver": "secretary",
                "coordination": rules,
            },
        )
        config(
            f"packages/{name}.yaml",
            {
                "include": [
                    "workflows/select.dependencies.yaml",
                    "workflows/select.py",
                    "workflows/unit.py",
                ]
            },
        )
    org = Organization.load(root)
    with connect(org):
        return org


def deal(org, project, cards, fault=None):
    if len(cards) != len(PLAYERS) or any(type(v) is not int for v in cards):
        raise ValueError("4枚の整数カードを指定してください。")
    with connect(org) as db:
        db.create_project(project)
    for name, value in [*zip(PLAYERS, cards, strict=True), ("clerk", None)]:
        private = org.workspace(project) / ".hands" / name
        private.mkdir(parents=True)
        hand = {"value": value, "fault": (fault or {}).get(name)}
        (private / "card.json").write_text(json.dumps(hand), encoding="utf-8")
