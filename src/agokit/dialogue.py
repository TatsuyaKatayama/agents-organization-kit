"""Standard single-turn workflows for the CLI and delegated service requests."""

from . import conversation

PURPOSES = {
    "sequence": "順次実行",
    "distribute": "並列分担",
    "approval": "決裁 承認",
    "acceptance": "検収",
    "handoff": "引き渡し",
    "consult": "相談 質問",
    "meeting": "会議 意見集約 議事録",
    "instruction": "指示 作業依頼",
    "report": "報告",
    "review": "監査 審査 レビュー",
    "quality": "作成と審査を一巡",
    "wait": "進捗 待機",
    "recover": "照合 復旧",
    "budget": "予算見通し",
    "adjustment": "配分変更",
    "funded": "予約と精算",
    "machine": "マシン構築",
    "deploy": "並列配置 配布",
    "bootstrap": "初期セットアップ",
    "retrospective": "振り返り",
    "change": "変更適用",
    "improve": "改善",
    "external_job": "長時間ジョブ",
    "prepare_monitor": "監視準備",
    "user_workflow": "子ワークフロー",
    "review-organization": "組織設計レビュー",
}

STAGES = {
    "opinion": "意見収集",
    "opinions": "意見収集",
    "proposal": "統合案収集",
    "proposals": "統合案収集",
    "chair": "議長判断",
    "chair_decision": "議長判断",
    "minutes": "議事録作成",
    "select": "主催者判断",
    "decision": "決裁",
    "review": "審査",
    "issue": "指示",
    "consult": "相談",
}


def work_result(text):
    """Extract one standalone final marker. Never infer success from ordinary text."""
    import re

    body, _, line = text.rstrip().rpartition("\n")
    match = re.fullmatch(r"\[RESULT: (completed|partial|blocked|waiting|unknown)\]", line.strip())
    if not match or re.search(r"(?m)^\s*\[RESULT:", body):
        return "unknown", text
    return match[1], body.rstrip("\r\n")


def stage(step, operation):
    return conversation.context(
        step=step,
        operation=operation,
        stage=STAGES.get(step.split(":")[0], STAGES.get(operation, operation)),
    )


async def ask(org, deployment, project, task, *, run=None, **options):
    from . import dispatch

    with conversation.context(
        workflow="ask", description="担当者への単発依頼", run=run, actor=org.secretary
    ):
        return await dispatch.ask(org, deployment, project, task, **options)


async def resume(org, source, task, **options):
    from . import dispatch

    with conversation.context(
        workflow="resume", description="担当者との会話を継続", actor=org.secretary
    ):
        return await dispatch.resume_session(org, source, task, **options)
