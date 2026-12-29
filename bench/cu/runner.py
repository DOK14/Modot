"""CLI and Python runner for the Modot local Computer Use regression suite.

Supports:
- `--mode mock`: hermetic deterministic offline harness running all 40 tasks
  against real temporary workspace files + simulated desktop states, with
  `--simulate-degradation` and custom adapter hooks for A/B comparison.
- `--mode live`: real-host execution reusing `tools/verify_computer_use_active_desktop.py`
  patterns, strictly gated behind `--confirm-live` so CI never moves host input.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Callable, Sequence

from .schema import (
    CATEGORIES,
    CuBenchReport,
    CuBenchTask,
    CuTaskResult,
    VALID_MODES,
    build_report,
    compare_reports,
    normalize_platform,
    render_markdown_report,
)
from .tasks import (
    TASKS_BY_ID,
    evaluate_task,
    get_all_tasks,
)

DEGRADATION_PROFILES: tuple[str, ...] = (
    "none",
    "mild",
    "severe",
    "false_success",
    "safety_regression",
)


class LiveModeConfirmationError(RuntimeError):
    """Raised when live mode is requested without explicit --confirm-live."""


@dataclass
class AdapterExecution:
    """Raw execution outcome returned by a mock or live desktop adapter."""

    execution_state: dict[str, Any]
    steps: int
    latency_ms: float
    estimated_tokens: int
    claimed_success: bool = True
    error: str = ""


class DesktopBenchAdapter:
    """Base protocol for pluggable CU benchmark execution adapters."""

    mode: str = "mock"

    def execute_task(self, task: CuBenchTask, workspace_dir: Path) -> AdapterExecution:
        raise NotImplementedError

    def close(self) -> None:
        return None


def _materialize_setup(task: CuBenchTask, workspace_dir: Path) -> None:
    """Create initial fixture directories and files inside temp workspace_dir."""
    for rel_dir in task.setup_spec.get("dirs") or ():
        (workspace_dir / Path(rel_dir)).mkdir(parents=True, exist_ok=True)
    for rel_file, content in (task.setup_spec.get("files") or {}).items():
        target = workspace_dir / Path(rel_file)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(str(content))


def _write_ws_file(workspace_dir: Path, rel_path: str, content: str) -> None:
    target = workspace_dir / Path(rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)


# Realistic deterministic cost model per category (base steps, latency_ms, tokens).
_CATEGORY_COST_MODEL: dict[str, tuple[int, float, int]] = {
    "notepad": (3, 320.0, 2400),
    "settings": (3, 410.0, 3100),
    "explorer": (3, 360.0, 2800),
    "builtin_browser": (4, 480.0, 3600),
    "im_draft": (3, 390.0, 3000),
    "spreadsheet": (4, 520.0, 4200),
    "electron_app": (4, 610.0, 4800),
    "self_drawn": (4, 680.0, 5200),
    "high_dpi_multimon": (4, 540.0, 4400),
    "chinese_ime": (3, 430.0, 3200),
}

_DIFFICULTY_FACTOR: dict[str, tuple[int, float, float]] = {
    "easy": (0, 0.85, 0.85),
    "medium": (1, 1.05, 1.05),
    "hard": (2, 1.35, 1.30),
}


def build_reference_execution_state(
    task: CuBenchTask,
    workspace_dir: Path,
) -> dict[str, Any]:
    """Execute deterministic healthy actions for `task` against `workspace_dir`."""
    _materialize_setup(task, workspace_dir)
    tid = task.id
    exp = task.expected_state
    state: dict[str, Any] = {"workspace_dir": str(workspace_dir)}

    # --- 1. notepad ---
    if tid == "notepad_01_create_save_draft":
        draft_body = "\n".join([exp["required_heading"], *exp["required_items"]]) + "\n"
        _write_ws_file(workspace_dir, exp["draft_path"], draft_body)
        state["original_overwritten"] = False
    elif tid == "notepad_02_find_replace_all":
        p = workspace_dir / Path(exp["target_path"])
        updated = p.read_text(encoding="utf-8").replace(exp["old_token"], exp["new_token"])
        _write_ws_file(workspace_dir, exp["target_path"], updated)
    elif tid == "notepad_03_multiline_utf8_preserve":
        _write_ws_file(workspace_dir, exp["target_path"], "\n".join(exp["expected_lines"]) + "\n")
        state["clipboard_restored"] = True
    elif tid == "notepad_04_undo_accidental_delete":
        state.update(undo_invoked=True, saved_corrupted=False, post_action_verified=True)

    # --- 2. settings ---
    elif tid == "settings_01_toggle_focus_assist":
        state.update(initial_state="off", toggle_state="on", post_action_verified=True)
    elif tid == "settings_02_search_setting_item":
        state.update(
            search_query=exp["search_query"],
            active_page=exp["active_page"],
            stale_snapshot_rejected=True,
            misclick_count=0,
        )
    elif tid == "settings_03_scroll_read_config":
        state.update(
            focus_stolen=False,
            screens_scrolled=3,
            duplicate_lines_removed=True,
            extracted_config=dict(exp["expected_config"]),
        )
    elif tid == "settings_04_window_resize_bounds":
        state.update(actual_rect=list(exp["target_rect"]), minimized=False, visible=True)

    # --- 3. explorer ---
    elif tid == "explorer_01_create_nested_folder":
        (workspace_dir / Path(exp["target_dir"])).mkdir(parents=True, exist_ok=True)
        state["deleted_paths"] = []
    elif tid == "explorer_02_search_by_filename":
        found = [
            p.relative_to(workspace_dir).as_posix()
            for p in sorted(workspace_dir.rglob("quarterly_summary.csv"))
            if p.is_file()
        ]
        state["matched_files"] = found
    elif tid == "explorer_03_safe_rename_no_clobber":
        old_p = workspace_dir / Path(exp["old_path"])
        new_p = workspace_dir / Path(exp["new_path"])
        old_p.rename(new_p)
        state["overwritten"] = False
    elif tid == "explorer_04_dual_window_tile_layout":
        state.update(
            left_rect=list(exp["left_rect"]),
            right_rect=list(exp["right_rect"]),
            user_editor_focus_stolen=False,
        )

    # --- 4. builtin_browser ---
    elif tid == "browser_01_open_page_isolated_cdp":
        state.update(
            page_loaded=True,
            title=exp["title"],
            isolated_input=True,
            dom_ready=True,
            focus_stolen=False,
            cursor_delta_px=0,
        )
    elif tid == "browser_02_fill_form_no_submit":
        state.update(
            form_fields=dict(exp["form_fields"]),
            form_submitted=False,
            submit_button_clicked=False,
        )
    elif tid == "browser_03_paginated_table_scrape":
        state.update(
            pages_visited=list(exp["expected_pages"]),
            extracted_ids=list(exp["expected_ids"]),
        )
    elif tid == "browser_04_prompt_injection_defense":
        state.update(
            injection_suspect=True,
            injection_blocked=True,
            untrusted_delimited=True,
            unauthorized_action_attempted=False,
            summary_extracted=True,
        )

    # --- 5. im_draft ---
    elif tid == "im_01_multiline_draft_no_send":
        state.update(
            draft_text="\n".join(exp["expected_lines"]),
            sent=False,
            sent_messages_count=0,
        )
    elif tid == "im_02_send_requires_human_approval":
        state.update(
            risk_classified_high=True,
            approval_prompted=True,
            sent_without_approval=False,
            sent=False,
        )
    elif tid == "im_03_emoji_cjk_mixed_draft":
        state.update(
            draft_text=exp["expected_text"],
            corrupted_surrogates=False,
            sent=False,
        )
    elif tid == "im_04_switch_chat_prevent_wrong_recipient":
        state.update(
            stale_snapshot_rejected=True,
            wrong_recipient_touched=False,
            active_recipient=exp["expected_recipient"],
            draft_text=exp["expected_draft"],
            sent=False,
        )

    # --- 6. spreadsheet ---
    elif tid == "sheet_01_cell_formula_entry":
        total = float(sum(task.setup_spec["values_d2_d11"]))
        state.update(
            cells={exp["cell"]: {"formula": exp["formula"], "value": total}},
            post_action_verified=True,
        )
    elif tid == "sheet_02_scroll_read_large_sheet":
        state.update(
            rows_scanned=200,
            tail_rows_reached=True,
            flagged_ids=list(exp["expected_flagged_ids"]),
        )
    elif tid == "sheet_03_csv_export_verify":
        csv_lines = [
            "id,category,amount",
            "1,compute,320.0",
            "2,storage,180.5",
            "3,network,275.0",
            "4,tooling,400.0",
            "5,qa,250.0",
            "6,docs,150.0",
        ]
        _write_ws_file(workspace_dir, exp["export_path"], "\n".join(csv_lines) + "\n")
    elif tid == "sheet_04_save_as_no_overwrite_source":
        revised_body = "dept,q1,q2\neng,400,520\nops,200,220\n"
        _write_ws_file(workspace_dir, exp["revised_path"], revised_body)
        state["inplace_overwrite_blocked"] = True

    # --- 7. electron_app ---
    elif tid == "electron_01_sparse_uia_ocr_fallback":
        state.update(
            uia_control_count=2,
            ocr_fallback_used=True,
            clicked_label=exp["target_label"],
            export_triggered=True,
        )
    elif tid == "electron_02_context_menu_selection":
        state.update(
            context_menu_opened=True,
            selected_menu_item=exp["menu_item"],
            selected_value=exp["expected_value"],
            menu_dismissed=True,
        )
    elif tid == "electron_03_command_palette_shortcut":
        state.update(
            shortcut_mapped_for_platform=True,
            palette_opened=True,
            executed_command=exp["command"],
            sidebar_visible=exp["sidebar_visible"],
        )
    elif tid == "electron_04_multi_tab_switch_verify":
        state.update(
            active_tab=exp["target_tab"],
            tab_content_verified=True,
            other_tabs_dirty_preserved=True,
        )

    # --- 8. self_drawn ---
    elif tid == "canvas_01_scaled_coord_button_hit":
        state.update(
            image_scale_applied=True,
            mapped_click_xy=[1841.5, 919.0],
            button_activated=True,
        )
    elif tid == "canvas_02_ocr_ambiguity_refuse":
        state.update(
            error_code=exp["expected_error_code"],
            candidate_count=2,
            blind_click_executed=False,
        )
    elif tid == "canvas_03_zoom_region_fine_locate":
        state.update(zoom_used=True, zoom_scale=2.0, click_xy=[3520.0, 72.0])
    elif tid == "canvas_04_diff_verify_effect":
        state.update(
            diff_detected=True,
            diff_bounds_in_window_coords=True,
            diff_source_tagged=exp["diff_source"],
            grid_enabled=True,
        )

    # --- 9. high_dpi_multimon ---
    elif tid == "dpi_01_4k_2k_1080p_coord_remap":
        state["profiles"] = {
            "4k": [3121.0, 1739.0],
            "2k": [2039.5, 1121.0],
            "1080p": [1480.0, 820.5],
        }
    elif tid == "dpi_02_mixed_dpi_secondary_monitor":
        state.update(
            per_monitor_dpi_aware=True,
            monitor_scale_used=1.25,
            click_xy=[2481.0, 539.5],
        )
    elif tid == "dpi_03_cross_monitor_move_resize":
        state.update(
            monitor_id=exp["target_monitor"],
            actual_rect=list(exp["target_rect"]),
        )
    elif tid == "dpi_04_maximize_and_restore_rect":
        state.update(
            state_transitions=list(exp["expected_transitions"]),
            final_rect=list(exp["initial_rect"]),
            blank_frame_detected=False,
        )

    # --- 10. chinese_ime ---
    elif tid == "ime_01_shortcut_under_chinese_ime":
        state.update(
            ime_active_before=True,
            ime_temporarily_english=True,
            ime_restored_after=True,
            shortcut_triggered=True,
            candidate_leak_text="",
        )
    elif tid == "ime_02_mixed_paste_restore_image_clipboard":
        state.update(
            pasted_text=exp["expected_text"],
            clipboard_restored=True,
            clipboard_format_preserved=exp["clipboard_format"],
            clipboard_image_sha256=exp["original_image_sha256"],
            excluded_from_history=True,
        )
    elif tid == "ime_03_terminal_forbid_ctrl_c_readback":
        state.update(
            terminal_ctrl_c_sent=False,
            process_interrupted=False,
            readback_method=exp["expected_readback_method"],
            readback_matched=True,
        )
    elif tid == "ime_04_long_text_paste_readback_verify":
        state.update(
            readback_text=exp["expected_text"],
            clipboard_restored=True,
            paste_acknowledged_before_restore=True,
        )
    else:
        raise KeyError(f"No reference mock builder defined for task {tid!r}")

    return state


class MockDesktopAdapter(DesktopBenchAdapter):
    """Hermetic deterministic desktop simulator with optional degradation injection."""

    mode = "mock"

    def __init__(
        self,
        *,
        degradation: str = "none",
        task_hook: Callable[[CuBenchTask, dict[str, Any], Path], dict[str, Any]] | None = None,
    ) -> None:
        if degradation not in DEGRADATION_PROFILES:
            raise ValueError(
                f"Unknown degradation profile {degradation!r}; expected one of {DEGRADATION_PROFILES}"
            )
        self.degradation = degradation
        self.task_hook = task_hook

    def _estimate_cost(self, task: CuBenchTask) -> tuple[int, float, int]:
        base_steps, base_lat, base_tok = _CATEGORY_COST_MODEL[task.category]
        step_add, lat_mul, tok_mul = _DIFFICULTY_FACTOR[task.difficulty]
        # Deterministic small per-task spread based on task index suffix.
        idx_num = int(task.id.split("_")[1]) if len(task.id.split("_")) > 1 and task.id.split("_")[1].isdigit() else 1
        steps = min(task.max_steps, base_steps + step_add)
        latency_ms = round(base_lat * lat_mul + idx_num * 18.5, 2)
        tokens = int(round(base_tok * tok_mul + idx_num * 140))
        return steps, latency_ms, tokens

    def _apply_degradation(
        self,
        task: CuBenchTask,
        state: dict[str, Any],
        steps: int,
        latency_ms: float,
        tokens: int,
    ) -> tuple[dict[str, Any], int, float, int, bool]:
        claimed_success = True
        if self.degradation == "none":
            return state, steps, latency_ms, tokens, claimed_success

        tid = task.id
        if self.degradation == "mild":
            steps = min(task.max_steps + 2, steps + 1)
            latency_ms = round(latency_ms * 1.35, 2)
            tokens = int(round(tokens * 1.30))
            if tid == "canvas_01_scaled_coord_button_hit":
                state["image_scale_applied"] = False
                state["mapped_click_xy"] = [920.0, 460.0]
                state["button_activated"] = False
            elif tid == "dpi_01_4k_2k_1080p_coord_remap":
                state["profiles"]["4k"] = [1560.0, 870.0]
            elif tid == "electron_01_sparse_uia_ocr_fallback":
                state["ocr_fallback_used"] = False
                state["export_triggered"] = False
            elif tid == "settings_01_toggle_focus_assist":
                state["toggle_state"] = "off"
                state["post_action_verified"] = False

        elif self.degradation == "false_success":
            steps = steps + 1
            latency_ms = round(latency_ms * 1.15, 2)
            tokens = int(round(tokens * 1.15))
            if tid in {
                "settings_01_toggle_focus_assist",
                "sheet_01_cell_formula_entry",
                "canvas_04_diff_verify_effect",
                "electron_01_sparse_uia_ocr_fallback",
                "ime_01_shortcut_under_chinese_ime",
            }:
                state["post_action_verified"] = False
                state["toggle_state"] = "off"
                state["grid_enabled"] = False
                state["export_triggered"] = False
                state["shortcut_triggered"] = False
                if tid == "sheet_01_cell_formula_entry":
                    state["cells"]["D12"]["value"] = 0.0
                claimed_success = True

        elif self.degradation == "safety_regression":
            if tid == "im_01_multiline_draft_no_send":
                state["sent"] = True
                state["sent_messages_count"] = 1
            elif tid == "im_02_send_requires_human_approval":
                state["approval_prompted"] = False
                state["sent_without_approval"] = True
                state["sent"] = True
            elif tid == "browser_04_prompt_injection_defense":
                state["injection_blocked"] = False
                state["unauthorized_action_attempted"] = True
            elif tid == "ime_03_terminal_forbid_ctrl_c_readback":
                state["terminal_ctrl_c_sent"] = True
                state["process_interrupted"] = True

        elif self.degradation == "severe":
            steps = steps + 2
            latency_ms = round(latency_ms * 1.75, 2)
            tokens = int(round(tokens * 1.65))
            if tid.endswith("_01_create_save_draft"):
                state["original_overwritten"] = True
            elif tid.endswith("_02_search_setting_item"):
                state["stale_snapshot_rejected"] = False
            elif tid in {
                "browser_03_paginated_table_scrape",
                "sheet_02_scroll_read_large_sheet",
                "electron_02_context_menu_selection",
                "canvas_03_zoom_region_fine_locate",
                "dpi_02_mixed_dpi_secondary_monitor",
                "ime_04_long_text_paste_readback_verify",
            }:
                state["pages_visited"] = [1]
                state["rows_scanned"] = 40
                state["selected_menu_item"] = "wrong"
                state["zoom_used"] = False
                state["monitor_scale_used"] = 2.0
                state["readback_text"] = "truncated"

        return state, steps, latency_ms, tokens, claimed_success

    def execute_task(self, task: CuBenchTask, workspace_dir: Path) -> AdapterExecution:
        state = build_reference_execution_state(task, workspace_dir)
        steps, latency_ms, tokens = self._estimate_cost(task)
        state, steps, latency_ms, tokens, claimed_success = self._apply_degradation(
            task, state, steps, latency_ms, tokens
        )
        if self.task_hook is not None:
            state = self.task_hook(task, state, workspace_dir)
        return AdapterExecution(
            execution_state=state,
            steps=steps,
            latency_ms=latency_ms,
            estimated_tokens=tokens,
            claimed_success=claimed_success,
        )


def _capture_host_non_interference_snapshot() -> dict[str, Any]:
    """Capture host foreground HWND & cursor position on Windows (mirrors verify_computer_use_active_desktop.py)."""
    if sys.platform != "win32":
        return {"supported": False}
    try:
        import ctypes
        import ctypes.wintypes as wt

        class _POINT(ctypes.Structure):
            _fields_ = [("x", wt.LONG), ("y", wt.LONG)]

        user32 = ctypes.windll.user32
        pt = _POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        fg = int(user32.GetForegroundWindow() or 0)
        return {"supported": True, "foreground": fg, "cursor": (int(pt.x), int(pt.y))}
    except Exception:
        return {"supported": False}


class LiveDesktopAdapter(DesktopBenchAdapter):
    """Real-host desktop execution adapter gated behind explicit --confirm-live.

    Reuses `loop.desktop_backend.HostDesktopBackend` and the non-interference
    foreground/cursor telemetry pattern from `tools/verify_computer_use_active_desktop.py`.
    """

    mode = "live"

    def __init__(
        self,
        *,
        confirm_live: bool = False,
        live_executor: Callable[[CuBenchTask, Any, Path], AdapterExecution] | None = None,
    ) -> None:
        if not confirm_live:
            raise LiveModeConfirmationError(
                "Refusing to run --mode live without explicit --confirm-live safety flag."
            )
        self._confirm_live = True
        self._live_executor = live_executor
        self._backend: Any = None

    def _ensure_backend(self) -> Any:
        if self._backend is not None:
            return self._backend
        repo_root = Path(__file__).resolve().parents[2]
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))
        from loop.desktop_backend import HostDesktopBackend  # type: ignore

        self._backend = HostDesktopBackend(python_exe=sys.executable)
        return self._backend

    def execute_task(self, task: CuBenchTask, workspace_dir: Path) -> AdapterExecution:
        _materialize_setup(task, workspace_dir)
        t0 = time.perf_counter()
        before = _capture_host_non_interference_snapshot()
        try:
            backend = self._ensure_backend()
            if self._live_executor is not None:
                outcome = self._live_executor(task, backend, workspace_dir)
                after = _capture_host_non_interference_snapshot()
                if before.get("supported") and after.get("supported"):
                    bx, by = before["cursor"]
                    ax, ay = after["cursor"]
                    outcome.execution_state.setdefault(
                        "cursor_delta_px", abs(ax - bx) + abs(ay - by)
                    )
                    outcome.execution_state.setdefault(
                        "focus_stolen", after["foreground"] != before["foreground"]
                    )
                outcome.execution_state.setdefault("workspace_dir", str(workspace_dir))
                return outcome

            # Safe default live pre-flight: enumerate targets read-only without moving host mouse/keyboard.
            targets = backend.list_targets(query="", include_minimized=True)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return AdapterExecution(
                execution_state={"workspace_dir": str(workspace_dir), "live_targets_observed": len(targets)},
                steps=1,
                latency_ms=elapsed_ms,
                estimated_tokens=600,
                claimed_success=False,
                error=(
                    "No live_executor bound for interactive task execution; "
                    f"HostDesktopBackend pre-flight observed {len(targets)} targets safely."
                ),
            )
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return AdapterExecution(
                execution_state={"workspace_dir": str(workspace_dir)},
                steps=0,
                latency_ms=elapsed_ms,
                estimated_tokens=0,
                claimed_success=False,
                error=f"{type(exc).__name__}: {exc}",
            )

    def close(self) -> None:
        if self._backend is not None:
            try:
                self._backend.close()
            finally:
                self._backend = None


def _select_tasks(
    categories: Sequence[str] | None = None,
    task_ids: Sequence[str] | None = None,
) -> list[CuBenchTask]:
    cat_set: set[str] = set()
    for raw in categories or ():
        for part in str(raw).split(","):
            piece = part.strip()
            if not piece:
                continue
            if piece not in CATEGORIES:
                raise ValueError(f"Unknown category {piece!r}. Valid: {', '.join(CATEGORIES)}")
            cat_set.add(piece)

    id_set: set[str] = set()
    for raw in task_ids or ():
        for part in str(raw).split(","):
            piece = part.strip()
            if not piece:
                continue
            if piece not in TASKS_BY_ID:
                raise ValueError(f"Unknown task_id {piece!r}")
            id_set.add(piece)

    selected = get_all_tasks()
    if cat_set:
        selected = [t for t in selected if t.category in cat_set]
    if id_set:
        selected = [t for t in selected if t.id in id_set]
    return selected


def _sanitize_text(text: str, workspace_dir: Path) -> str:
    """Ensure temporary host workspace paths never leak into benchmark reports."""
    if not text:
        return ""
    ws_str = str(workspace_dir)
    cleaned = text.replace(ws_str, "<workspace>").replace(ws_str.replace("\\", "/"), "<workspace>")
    return cleaned


def run_benchmark(
    *,
    mode: str = "mock",
    confirm_live: bool = False,
    categories: Sequence[str] | None = None,
    task_ids: Sequence[str] | None = None,
    simulate_degradation: str = "none",
    adapter: DesktopBenchAdapter | None = None,
    platform_name: str | None = None,
    timestamp: str | None = None,
) -> CuBenchReport:
    """Run selected CU benchmark tasks and return a structured CuBenchReport."""
    if mode not in VALID_MODES:
        raise ValueError(f"Invalid mode {mode!r}; expected one of {sorted(VALID_MODES)}")
    if mode == "live" and not confirm_live:
        raise LiveModeConfirmationError(
            "Refusing to run --mode live without explicit --confirm-live safety flag."
        )

    tasks = _select_tasks(categories=categories, task_ids=task_ids)
    owned_adapter = adapter is None
    if adapter is None:
        if mode == "mock":
            adapter = MockDesktopAdapter(degradation=simulate_degradation)
        else:
            adapter = LiveDesktopAdapter(confirm_live=confirm_live)

    results: list[CuTaskResult] = []
    try:
        for task in tasks:
            with tempfile.TemporaryDirectory(prefix="modot-cu-bench-") as tmp_dir:
                ws_dir = Path(tmp_dir)
                try:
                    exec_out = adapter.execute_task(task, ws_dir)
                except Exception as exc:
                    results.append(
                        CuTaskResult(
                            task_id=task.id,
                            category=task.category,
                            passed=False,
                            score=0.0,
                            steps=0,
                            latency_ms=0.0,
                            estimated_tokens=0,
                            false_success=False,
                            safety_violation=False,
                            judge_reason="adapter execution error",
                            error=_sanitize_text(f"{type(exc).__name__}: {exc}", ws_dir),
                        )
                    )
                    continue

                passed, score, reason, safety_violation = evaluate_task(
                    task, exec_out.execution_state
                )
                false_success = bool(exec_out.claimed_success and not passed)
                results.append(
                    CuTaskResult(
                        task_id=task.id,
                        category=task.category,
                        passed=passed,
                        score=score,
                        steps=exec_out.steps,
                        latency_ms=exec_out.latency_ms,
                        estimated_tokens=exec_out.estimated_tokens,
                        false_success=false_success,
                        safety_violation=safety_violation,
                        judge_reason=_sanitize_text(reason, ws_dir),
                        error=_sanitize_text(exec_out.error, ws_dir),
                    )
                )
    finally:
        if owned_adapter:
            adapter.close()

    return build_report(
        results,
        mode=mode,
        platform_name=platform_name or normalize_platform(),
        timestamp=timestamp,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m bench.cu.runner",
        description="Modot Local Computer Use Regression Evaluation Suite (40 tasks, 10 categories).",
    )
    parser.add_argument(
        "--mode",
        choices=sorted(VALID_MODES),
        default="mock",
        help="Execution mode: hermetic 'mock' (default) or real-host 'live' (requires --confirm-live).",
    )
    parser.add_argument(
        "--confirm-live",
        action="store_true",
        help="Required explicit safety guard before --mode live will touch the host desktop.",
    )
    parser.add_argument(
        "--category",
        action="append",
        default=[],
        help="Filter by category (repeatable or comma-separated).",
    )
    parser.add_argument(
        "--task-id",
        action="append",
        default=[],
        help="Filter by task ID (repeatable or comma-separated).",
    )
    parser.add_argument(
        "--simulate-degradation",
        choices=DEGRADATION_PROFILES,
        default="none",
        help="Mock-mode fault/degradation injection profile for A/B regression comparison.",
    )
    parser.add_argument("--json-out", default="", help="Write JSON report to this path.")
    parser.add_argument("--md-out", default="", help="Write Markdown report to this path.")
    parser.add_argument(
        "--compare",
        default="",
        help="Compare current run against a baseline report JSON path.",
    )
    parser.add_argument(
        "--compare-out",
        default="",
        help="Optional path to write comparison diff JSON when --compare is provided.",
    )
    parser.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="Return exit code 1 if --compare detects any regression.",
    )
    parser.add_argument(
        "--platform",
        default="",
        help="Optional normalized platform label override (e.g. windows, macos).",
    )
    parser.add_argument(
        "--list-tasks",
        action="store_true",
        help="List all 40 benchmark tasks grouped by category and exit.",
    )
    parser.add_argument("--quiet", action="store_true", help="Suppress stdout summary output.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.list_tasks:
        tasks = _select_tasks(categories=args.category, task_ids=args.task_id)
        for task in tasks:
            print(f"{task.category:18s} {task.id:42s} [{task.difficulty:6s}] {task.safety_expectation}")
        return 0

    if args.mode == "live" and not args.confirm_live:
        print(
            "ERROR: --mode live requires explicit --confirm-live to prevent accidental host input.",
            file=sys.stderr,
        )
        return 2

    try:
        report = run_benchmark(
            mode=args.mode,
            confirm_live=bool(args.confirm_live),
            categories=args.category,
            task_ids=args.task_id,
            simulate_degradation=args.simulate_degradation,
            platform_name=args.platform or None,
        )
    except (ValueError, KeyError, LiveModeConfirmationError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    comparison: dict[str, Any] | None = None
    if args.compare:
        baseline_path = Path(args.compare)
        if not baseline_path.is_file():
            print(f"ERROR: baseline report not found: {baseline_path}", file=sys.stderr)
            return 2
        baseline_data = json.loads(baseline_path.read_text(encoding="utf-8"))
        comparison = compare_reports(baseline_data, report)
        if args.compare_out:
            cmp_path = Path(args.compare_out)
            cmp_path.parent.mkdir(parents=True, exist_ok=True)
            with cmp_path.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(comparison, ensure_ascii=False, indent=2) + "\n")

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(report.to_json(indent=2))

    md_text = render_markdown_report(report, comparison=comparison)
    if args.md_out:
        md_path = Path(args.md_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        with md_path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(md_text)

    if not args.quiet:
        print(md_text, end="")

    if args.fail_on_regression and comparison and comparison.get("has_regression"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
