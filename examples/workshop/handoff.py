"""Exercise the calculation/review boundary with synthetic inputs, without a CFD solver."""


async def run(ctx, task):
    made = await ctx.run("prepare_case", task, role="calculation")
    ctx.review(made["job"], True, "試験用ケースと計算報告を作成")
    checked = await ctx.run("verify_case", made["response"], role="verification")
    ctx.review(checked["job"], True, "検証担当が適合性の判定を提出")
    return checked["response"]
