"""Generate a trusted development-only Python workflow from the team plan."""

from pathlib import Path

import yaml

from agokit.compiler import digest, release, verified
from agokit.ledger import read_only

HERE = Path(__file__).resolve().parent


def build(org):
    plan = yaml.safe_load((HERE / "dev-cycle.yaml").read_text(encoding="utf8"))
    if (
        plan["name"] != "dev-cycle"
        or plan["team"] != "development"
        or plan["task"] != "scope"
        or plan["proposer"] != "coordinator"
        or plan["owner"]
        != {"task": "owner-gate", "actor": "owner", "require": ["sha256", "evidence"]}
        or plan["artifacts"]
        != {"register": "author", "verify": "coordinator", "forward": "reviewer"}
        or plan["handoff"] != ["implement", "test", "acceptance", "spec", "trace"]
        or plan["finish"] != {"actor": "coordinator", "require": ["integrate", "push", "learn"]}
        or type(plan["max_rounds"]) is not int
        or not 1 <= plan["max_rounds"] <= 5
    ):
        raise ValueError("開発組織の承認・引渡し条件を確認してください")
    pins = {}
    children = [*plan["outline"], *plan["detail"], plan["split"], plan["audit"]]
    if children != [
        "dev-outline",
        "dev-outline-review",
        "dev-detail",
        "dev-detail-review",
        "dev-split",
        "dev-audit",
    ]:
        raise ValueError("開発工程が不足または不一致です")
    with read_only(org) as db:
        for child in children:
            m = release(db, child)
            if (
                not m
                or m["team"] != plan["team"]
                or m["yaml"] != digest((HERE / (child + ".yaml")).read_bytes())
            ):
                raise ValueError(f"公開版の照合失敗 {child}")
            verified(org, m)
            pins[child] = m["candidate"]
    template = (HERE / "cycle_template.py").read_text(encoding="utf8")
    result = template.replace("PLAN = None", f"PLAN = {plan!r}").replace(
        "PINS = None", f"PINS = {pins!r}"
    )
    compile(result, "dev-cycle.py", "exec")
    return result
