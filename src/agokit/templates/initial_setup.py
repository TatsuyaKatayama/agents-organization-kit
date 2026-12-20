"""Default user-layer policy for initial placement, recovery and workspace checks."""

import json
from datetime import datetime
from hashlib import sha256

import yaml

from agokit.bootstrap import Bootstrap, Requirement, ScriptDriver, require
from agokit.configuration import files, generate, hashes
from agokit.deployment import Deployment
from agokit.ledger import read_only
from agokit.planning import fingerprint
from agokit.setup import _plan


def build(org, settings):
    draft = files(org.base)
    generate(draft)
    with read_only(org) as db:
        require(
            _plan(db, settings["candidate"])["config"] == fingerprint(hashes(draft)),
            "構成候補と草案が一致しません",
        )
    roles = yaml.safe_load((org.root / "workflows/initial_roles.yaml").read_text(encoding="utf8"))
    require(set(roles) == {"secretary", "designer", "reviewer"}, "初期役割が不足しています")
    require(
        isinstance(settings["workspace_roles"], dict) and bool(settings["workspace_roles"]),
        "配置別の共有権限が必要です",
    )
    require(set(settings["machines"]) == set(roles.values()), "初期配置だけを指定してください")
    targets = {role: Deployment.load(org, name, resolve=False) for role, name in roles.items()}
    require(targets["secretary"].agent == org.secretary, "秘書の配置不一致")
    require(len({d.agent for d in targets.values()}) == len(roles), "初期担当を分離してください")
    for target in targets.values():
        raw = (org.root / "agents" / (target.agent + ".md")).read_bytes()
        expected = settings["definitions"][target.name]
        require(
            expected
            == {
                "agent": target.agent,
                "version": target.summary()["revision"],
                "sha256": sha256(raw).hexdigest(),
            },
            "初期許可と定義が不一致",
        )
    scripts = {
        k: (v["check"].encode(), v.get("install", "").encode())
        for k, v in settings["procedures"].items()
    }
    require(all(ScriptDriver.pin(*v) == k for k, v in scripts.items()), "未承認の手順")
    requirements = [Requirement(**r) for r in settings["requirements"]]
    require(all(r.phase in ("base", "common") for r in requirements), "個別導入は組織承認後です")

    def checkpoint(owner, target, item):
        return bool(settings.get("checkpoint_evidence", {}).get(target.name))

    driver = ScriptDriver(
        scripts,
        isolated=lambda t, r: t.name in settings.get("isolated", []),
        environment=lambda t, info: info in settings.get("environments", {}).get(t.name, []),
        checkpoint=checkpoint,
        sharing=lambda targets: False,
        restored=lambda: False,
        rollback=lambda owner: False,
    )
    return Bootstrap(
        org,
        settings["candidate"],
        settings["project"],
        settings["contract"],
        settings["machines"],
        requirements,
        driver,
        datetime.fromisoformat(settings["expires"]),
        workspace_roles=settings["workspace_roles"],
        policy_id=fingerprint(settings),
        recovery_policy=recovery_policy(settings.get("recovery", {})),
    )


def recovery_policy(grants):
    def authorize(target, item):
        return grants.get(item.name)

    return authorize


async def run(ctx, task):
    """Draft a plan for review. Only the owner CLI can execute the approved plan."""
    plan = build(ctx.org, json.loads(task))
    return json.dumps(
        {
            "plan": plan.digest,
            "project": plan.project,
            "machines": plan.machines,
            "through": "common",
            "applied": False,
        },
        ensure_ascii=False,
    )
