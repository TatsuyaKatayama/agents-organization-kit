from agokit.deployment import Deployment


async def run(ctx, task):
    reviewer = Deployment.load(ctx.org, ctx.team.members[ctx.role], resolve=False)
    if (
        "calculation.md" not in reviewer.skills["ofChecker"]
        or "checkMesh" not in reviewer.skills["openfoam-common-ops"]
    ):
        raise ValueError("検証担当の受け渡し手順または格子確認の手順が不足しています。")
    if task != "calculation.md":
        raise ValueError("報告書がありません。")
    report = (ctx.workspace / task).read_text(encoding="utf-8")
    actual = float((ctx.workspace / "case/inlet.txt").read_text(encoding="utf-8"))
    result = "OK" if actual == 10 and report == "inlet = 10" else "NG"
    (ctx.workspace / "verification.md").write_text(result, encoding="utf-8")
    ctx.note("流入速度と報告を照合", artifact="verification.md")
    return result
