import json

from agokit.deployment import Deployment


async def run(ctx, task):
    worker = Deployment.load(ctx.org, ctx.team.members[ctx.role], resolve=False)
    if (
        "calculation.md" not in worker.instructions
        or "checkMesh" not in worker.skills["openfoam-common-ops"]
    ):
        raise ValueError("計算担当の報告手順または格子確認の手順が不足しています。")
    data = json.loads(task)
    case = ctx.workspace / "case"
    case.mkdir()
    (case / "inlet.txt").write_text(str(data["proposed"]), encoding="utf-8")
    (ctx.workspace / "calculation.md").write_text(f"inlet = {data['reported']}", encoding="utf-8")
    ctx.note("試験用の流入速度と報告値を記録", artifact="calculation.md")
    return "calculation.md"
