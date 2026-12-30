#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Modular acceptance check registry and runner for bin/accept.py."""
from __future__ import annotations

import re
import sys
from typing import Any, Callable, NamedTuple

from bin.accept_checks import (
    benni_sandbox_and_jobs,
    common,
    contract_and_tester_loop,
    core_loop_and_review,
    interview_ui_and_desktop,
    l4_planning_and_verdicts,
    memory_security_and_sandbox,
    realdata_and_release_gaps,
    session_runtime_and_compact,
    snapshots_slash_and_subagents,
    staging_tools_and_bench,
    workbench_models_and_switching,
)

CHECK_MODULES: tuple[Any, ...] = (
    core_loop_and_review,
    staging_tools_and_bench,
    session_runtime_and_compact,
    interview_ui_and_desktop,
    contract_and_tester_loop,
    snapshots_slash_and_subagents,
    memory_security_and_sandbox,
    workbench_models_and_switching,
    benni_sandbox_and_jobs,
    l4_planning_and_verdicts,
    realdata_and_release_gaps,
)

CHECK_MODULE_MAP: dict[str, Any] = {
    mod.MODULE_NAME: mod for mod in CHECK_MODULES
}


class CheckEntry(NamedTuple):
    index: int
    id: str
    title: str
    module: str
    runner: Callable[[dict[str, Any] | None], None]


def _extract_group_id(title: str) -> str:
    match = re.match(r"^=+\s*(d\d+[a-zA-Z]*)\b", title.strip())
    return match.group(1) if match else title.strip()


def _build_check_registry() -> tuple[CheckEntry, ...]:
    entries: list[CheckEntry] = []
    idx = 0
    for mod in CHECK_MODULES:
        for title in mod.GROUPS:
            idx += 1
            entries.append(
                CheckEntry(
                    index=idx,
                    id=_extract_group_id(title),
                    title=title,
                    module=mod.MODULE_NAME,
                    runner=mod.run_checks,
                )
            )
    return tuple(entries)


CHECKS: tuple[CheckEntry, ...] = _build_check_registry()
CHECK_GROUPS: tuple[str, ...] = tuple(entry.title for entry in CHECKS)


def list_checks() -> tuple[CheckEntry, ...]:
    """Return the exact ordered tuple of all registered acceptance check groups."""
    return CHECKS


def run_all(
    *,
    slow: bool = False,
    modules: list[str] | tuple[str, ...] | None = None,
) -> int:
    """Execute acceptance check modules in canonical order and return exit code."""
    common.ensure_repo_on_syspath()
    common.install_safe_delete()
    common.reset_state()

    if modules is not None:
        unknown = [name for name in modules if name not in CHECK_MODULE_MAP]
        if unknown:
            raise ValueError(
                "Unknown acceptance module(s): %s (available: %s)"
                % (", ".join(unknown), ", ".join(CHECK_MODULE_MAP))
            )
        selected_set = set(modules)
        selected = tuple(m for m in CHECK_MODULES if m.MODULE_NAME in selected_set)
    else:
        selected = CHECK_MODULES

    ctx: dict[str, Any] = {"slow": bool(slow)}
    for mod in selected:
        mod.run_checks(ctx)

    if slow and "--slow" not in sys.argv:
        common.print_slow_report()

    return common.print_summary()


__all__ = [
    "CHECK_MODULES",
    "CHECK_MODULE_MAP",
    "CHECK_GROUPS",
    "CHECKS",
    "CheckEntry",
    "common",
    "list_checks",
    "run_all",
]
