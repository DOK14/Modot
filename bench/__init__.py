"""Modot benchmark suites (M3-3 CU bench, M3-4 agent continuous eval, M3-5 engine matrix)."""

from __future__ import annotations

from .agent_eval import (
    AGENT_CATEGORIES,
    AgentEvalReport,
    AgentEvalTask,
    AgentTaskResult,
    COMPACTION_STRATEGIES,
    LiveModeConfirmationError,
    SCHEMA_VERSION,
    analyze_trend,
    append_trend_record,
    compare_agent_reports,
    get_all_tasks,
    get_task_by_id,
    get_tasks_by_category,
    load_trend_records,
    render_agent_markdown,
    run_agent_eval,
)
from .engine_matrix import (
    EngineMatrixReport,
    EngineMatrixRow,
    TIER_NAMES,
    compare_matrix_reports,
    discover_registered_engines,
    recommend_engine_tiers,
    render_matrix_markdown,
    run_engine_matrix,
)

__all__ = [
    "AGENT_CATEGORIES",
    "AgentEvalReport",
    "AgentEvalTask",
    "AgentTaskResult",
    "COMPACTION_STRATEGIES",
    "EngineMatrixReport",
    "EngineMatrixRow",
    "LiveModeConfirmationError",
    "SCHEMA_VERSION",
    "TIER_NAMES",
    "analyze_trend",
    "append_trend_record",
    "compare_agent_reports",
    "compare_matrix_reports",
    "discover_registered_engines",
    "get_all_tasks",
    "get_task_by_id",
    "get_tasks_by_category",
    "load_trend_records",
    "recommend_engine_tiers",
    "render_agent_markdown",
    "render_matrix_markdown",
    "run_agent_eval",
    "run_engine_matrix",
]
