"""Start the approved development parent in the coordinator's local terminal."""

import argparse
import asyncio
from pathlib import Path

import yaml

from agokit.execution import Access
from agokit.organization import Organization
from agokit.workflows import run_workflow


def main():
    args = argparse.ArgumentParser()
    args.add_argument("brief", type=Path)
    args.add_argument("--organization", type=Path, default=Path("../agokit-development"))
    args.add_argument("--resume", type=int)
    args.add_argument("--release", default="")
    options = args.parse_args()
    org = Organization.load(options.organization)
    if not org.home or org.name != "agokit-development":
        raise ValueError("適用済みの開発組織を指定してください")
    spec = Path(__file__).resolve().parents[2] / "docs/開発組織案.yaml"
    roles = yaml.safe_load(spec.read_text(encoding="utf8"))["roles"]

    def policy(who, op, scope):
        if scope[0] != "agokit":
            return Access.DENY
        if op in {"qualified", "execute"}:
            role = roles.get(scope[-1], {})
            if who == role.get("agent") and scope[-2] in role["tasks"]:
                return Access.ALLOW
        if op == "deployment":
            agent = roles.get(scope[2], {}).get("agent")
            if agent == who and scope[3] == (
                "codex-win" if agent == "secretary" else "kas-" + agent
            ):
                return Access.ALLOW
        return Access.DENY

    task = options.brief.read_text(encoding="utf-8-sig").strip()
    if not task:
        raise ValueError("共有可能な指示書が必要です")
    result = asyncio.run(
        run_workflow(
            org,
            "dev-cycle",
            "agokit",
            "development",
            task,
            role="coordinator",
            task_id="scope",
            check=policy,
            resume=options.resume,
            release=options.release,
        )
    )
    print(result)


if __name__ == "__main__":
    main()
