"""集中登记新排课流程的提示词、允许输入。旧预览切换前仍用自己的输出约定。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class PlanStep:
    """每次只读指定文件和资料主题。所有步骤共享计划输入上限。"""

    files: tuple[str, ...]
    fields: tuple[str, ...]
    topics: tuple[str, ...] = ()
    review: bool = False


# 不给整体评估原始课表，也不给局部评估整份历史。调用方先按当前周裁剪输入。
PLAN_STEPS = {
    "weekly_plan": PlanStep(("weekly_plan.md",),
        ("athlete", "readiness", "history_12w", "running_reference", "windows", "previous_goals"), ("periodization", "training-load", "recovery")),
    "cycle_check": PlanStep(("cycle_check.md",), ("cycle", "history_12w", "readiness")),
    "daily_plan": PlanStep(("daily_plan.md",),
        ("athlete", "recent_training", "phase", "week_goal", "batch", "neighbors"), ("recovery",)),
    "fix_fields": PlanStep(("fix_fields.md",),
        ("repair", "affected_rows", "constraints", "personal_basis")),
    "review_overview": PlanStep(("evaluation.md", "review_overview.md"),
        ("athlete", "history_12w", "outline", "week_summaries", "checks"), review=True),
    "review_sessions": PlanStep(("evaluation.md", "review_sessions.md"),
        ("personal_basis", "phase", "week_goals", "sessions", "neighbors", "checks"), review=True),
    "amend": PlanStep(("amend.md",),
        ("draft", "issues", "editable_ids", "neighbors", "previous_changes", "personal_basis")),
}
