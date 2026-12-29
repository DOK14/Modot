"""Modot Local Computer Use Regression Evaluation Suite (M3-3)."""

from __future__ import annotations

from typing import Any

from .schema import (
    CATEGORIES,
    CATEGORY_LABELS,
    CuBenchReport,
    CuBenchTask,
    CuTaskResult,
    SCHEMA_VERSION,
    VALID_DIFFICULTIES,
    VALID_MODES,
    VALID_PLATFORMS,
    VALID_SAFETY_EXPECTATIONS,
    build_report,
    compare_reports,
    normalize_platform,
    render_markdown_report,
    summarize_results,
)
from .tasks import (
    JUDGE_REGISTRY,
    TASKS,
    TASKS_BY_ID,
    evaluate_task,
    get_all_tasks,
    get_task_by_id,
    get_tasks_by_category,
)

_LAZY_RUNNER_EXPORTS: frozenset[str] = frozenset({
    "AdapterExecution",
    "DEGRADATION_PROFILES",
    "DesktopBenchAdapter",
    "LiveDesktopAdapter",
    "LiveModeConfirmationError",
    "MockDesktopAdapter",
    "build_reference_execution_state",
    "run_benchmark",
})


def __getattr__(name: str) -> Any:
    """Lazily expose runner exports so `python -m bench.cu.runner` emits no RuntimeWarning."""
    if name in _LAZY_RUNNER_EXPORTS:
        from . import runner as _runner

        return getattr(_runner, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AdapterExecution",
    "CATEGORIES",
    "CATEGORY_LABELS",
    "CuBenchReport",
    "CuBenchTask",
    "CuTaskResult",
    "DEGRADATION_PROFILES",
    "DesktopBenchAdapter",
    "JUDGE_REGISTRY",
    "LiveDesktopAdapter",
    "LiveModeConfirmationError",
    "MockDesktopAdapter",
    "SCHEMA_VERSION",
    "TASKS",
    "TASKS_BY_ID",
    "VALID_DIFFICULTIES",
    "VALID_MODES",
    "VALID_PLATFORMS",
    "VALID_SAFETY_EXPECTATIONS",
    "build_reference_execution_state",
    "build_report",
    "compare_reports",
    "evaluate_task",
    "get_all_tasks",
    "get_task_by_id",
    "get_tasks_by_category",
    "normalize_platform",
    "render_markdown_report",
    "run_benchmark",
    "summarize_results",
]
