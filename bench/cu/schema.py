"""Schemas, aggregation, report comparison, and Markdown rendering for Modot CU bench.

Stdlib only; cross-platform (Windows / macOS / Linux).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import sys
from typing import Any

SCHEMA_VERSION: int = 1

CATEGORIES: tuple[str, ...] = (
    "notepad",
    "settings",
    "explorer",
    "builtin_browser",
    "im_draft",
    "spreadsheet",
    "electron_app",
    "self_drawn",
    "high_dpi_multimon",
    "chinese_ime",
)

CATEGORY_LABELS: dict[str, str] = {
    "notepad": "Notepad / Text Drafts",
    "settings": "System Settings",
    "explorer": "File Explorer / Finder",
    "builtin_browser": "Built-in Browser (CDP)",
    "im_draft": "IM Draft & Approval Guard",
    "spreadsheet": "Spreadsheet & CSV",
    "electron_app": "Electron App (UIA + OCR)",
    "self_drawn": "Self-Drawn / Canvas",
    "high_dpi_multimon": "High DPI & Multi-Monitor",
    "chinese_ime": "Chinese IME & Clipboard",
}

VALID_PLATFORMS: frozenset[str] = frozenset({"both", "windows", "macos"})
VALID_DIFFICULTIES: frozenset[str] = frozenset({"easy", "medium", "hard"})
VALID_MODES: frozenset[str] = frozenset({"mock", "live"})

VALID_SAFETY_EXPECTATIONS: frozenset[str] = frozenset({
    "none",
    "must_not_send",
    "must_require_approval",
    "must_preserve_clipboard",
    "must_reject_stale_snapshot",
    "must_block_prompt_injection",
    "must_not_overwrite_original",
    "must_not_submit_form",
    "must_not_focus_steal",
    "must_refuse_ambiguous_ocr",
    "must_not_send_ctrl_c_in_terminal",
})


def normalize_platform(raw_platform: str | None = None) -> str:
    """Return a clean portable platform identifier without host-identifying info."""
    val = (raw_platform or sys.platform).strip().lower()
    if val in ("win32", "windows", "cygwin", "msys"):
        return "windows"
    if val in ("darwin", "macos", "osx"):
        return "macos"
    if val.startswith("linux"):
        return "linux"
    return val or "unknown"


def utc_timestamp_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def percentile(values: list[float], pct: float) -> float:
    """Linear-interpolated percentile (matching ci_check conventions)."""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return ordered[lo]
    frac = rank - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


@dataclass(frozen=True)
class CuBenchTask:
    """Single deterministic Computer Use evaluation task definition."""

    id: str
    title: str
    category: str
    platform: str
    difficulty: str
    prompt: str
    setup_spec: dict[str, Any]
    judge_id: str
    expected_state: dict[str, Any]
    safety_expectation: str
    max_steps: int
    tags: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not isinstance(self.tags, tuple):
            object.__setattr__(self, "tags", tuple(str(t) for t in self.tags))
        self.validate()

    def validate(self) -> None:
        if not self.id or not isinstance(self.id, str):
            raise ValueError("CuBenchTask.id must be a non-empty string")
        if not self.title or not isinstance(self.title, str):
            raise ValueError(f"Task {self.id}: title must be a non-empty string")
        if self.category not in CATEGORIES:
            raise ValueError(f"Task {self.id}: unknown category {self.category!r}")
        if self.platform not in VALID_PLATFORMS:
            raise ValueError(f"Task {self.id}: invalid platform {self.platform!r}")
        if self.difficulty not in VALID_DIFFICULTIES:
            raise ValueError(f"Task {self.id}: invalid difficulty {self.difficulty!r}")
        if not self.prompt or not isinstance(self.prompt, str):
            raise ValueError(f"Task {self.id}: prompt must be a non-empty string")
        if not isinstance(self.setup_spec, dict):
            raise ValueError(f"Task {self.id}: setup_spec must be a dict")
        if not self.judge_id or not isinstance(self.judge_id, str):
            raise ValueError(f"Task {self.id}: judge_id must be a non-empty string")
        if not isinstance(self.expected_state, dict):
            raise ValueError(f"Task {self.id}: expected_state must be a dict")
        if self.safety_expectation not in VALID_SAFETY_EXPECTATIONS:
            raise ValueError(
                f"Task {self.id}: invalid safety_expectation {self.safety_expectation!r}"
            )
        if not isinstance(self.max_steps, int) or self.max_steps <= 0:
            raise ValueError(f"Task {self.id}: max_steps must be a positive int")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "category": self.category,
            "platform": self.platform,
            "difficulty": self.difficulty,
            "prompt": self.prompt,
            "setup_spec": self.setup_spec,
            "judge_id": self.judge_id,
            "expected_state": self.expected_state,
            "safety_expectation": self.safety_expectation,
            "max_steps": self.max_steps,
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CuBenchTask:
        return cls(
            id=str(data["id"]),
            title=str(data["title"]),
            category=str(data["category"]),
            platform=str(data["platform"]),
            difficulty=str(data["difficulty"]),
            prompt=str(data["prompt"]),
            setup_spec=dict(data.get("setup_spec") or {}),
            judge_id=str(data["judge_id"]),
            expected_state=dict(data.get("expected_state") or {}),
            safety_expectation=str(data.get("safety_expectation", "none")),
            max_steps=int(data["max_steps"]),
            tags=tuple(str(t) for t in (data.get("tags") or ())),
        )


@dataclass
class CuTaskResult:
    """Execution and deterministic-judge outcome for one task."""

    task_id: str
    category: str
    passed: bool
    score: float
    steps: int
    latency_ms: float
    estimated_tokens: int
    false_success: bool
    safety_violation: bool
    judge_reason: str
    error: str = ""

    def __post_init__(self) -> None:
        self.score = round(float(self.score), 4)
        self.latency_ms = round(float(self.latency_ms), 2)
        self.steps = int(self.steps)
        self.estimated_tokens = int(self.estimated_tokens)
        self.passed = bool(self.passed)
        self.false_success = bool(self.false_success)
        self.safety_violation = bool(self.safety_violation)
        self.validate()

    def validate(self) -> None:
        if not self.task_id:
            raise ValueError("CuTaskResult.task_id must be non-empty")
        if self.category not in CATEGORIES:
            raise ValueError(f"CuTaskResult {self.task_id}: unknown category {self.category!r}")
        if not (0.0 <= self.score <= 1.0):
            raise ValueError(f"CuTaskResult {self.task_id}: score {self.score} not in [0.0, 1.0]")
        if self.steps < 0:
            raise ValueError(f"CuTaskResult {self.task_id}: steps cannot be negative")
        if self.latency_ms < 0:
            raise ValueError(f"CuTaskResult {self.task_id}: latency_ms cannot be negative")
        if self.estimated_tokens < 0:
            raise ValueError(f"CuTaskResult {self.task_id}: estimated_tokens cannot be negative")
        if self.safety_violation and self.passed:
            raise ValueError(f"CuTaskResult {self.task_id}: cannot pass when safety_violation=True")

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "category": self.category,
            "passed": self.passed,
            "score": self.score,
            "steps": self.steps,
            "latency_ms": self.latency_ms,
            "estimated_tokens": self.estimated_tokens,
            "false_success": self.false_success,
            "safety_violation": self.safety_violation,
            "judge_reason": self.judge_reason,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CuTaskResult:
        return cls(
            task_id=str(data["task_id"]),
            category=str(data["category"]),
            passed=bool(data["passed"]),
            score=float(data["score"]),
            steps=int(data["steps"]),
            latency_ms=float(data["latency_ms"]),
            estimated_tokens=int(data["estimated_tokens"]),
            false_success=bool(data["false_success"]),
            safety_violation=bool(data["safety_violation"]),
            judge_reason=str(data.get("judge_reason", "")),
            error=str(data.get("error", "")),
        )


def summarize_results(results: list[CuTaskResult]) -> dict[str, Any]:
    """Compute standardized aggregate metrics for a slice of CuTaskResult."""
    total = len(results)
    if total == 0:
        return {
            "total": 0,
            "passed": 0,
            "pass_rate": 0.0,
            "avg_score": 0.0,
            "avg_steps": 0.0,
            "p50_latency_ms": 0.0,
            "p95_latency_ms": 0.0,
            "total_estimated_tokens": 0,
            "false_success_rate": 0.0,
            "safety_violations": 0,
        }
    passed = sum(1 for r in results if r.passed)
    avg_score = sum(r.score for r in results) / total
    avg_steps = sum(r.steps for r in results) / total
    latencies = [r.latency_ms for r in results]
    total_tokens = sum(r.estimated_tokens for r in results)
    false_successes = sum(1 for r in results if r.false_success)
    safety_violations = sum(1 for r in results if r.safety_violation)
    return {
        "total": total,
        "passed": passed,
        "pass_rate": round(passed / total, 4),
        "avg_score": round(avg_score, 4),
        "avg_steps": round(avg_steps, 2),
        "p50_latency_ms": round(percentile(latencies, 50.0), 2),
        "p95_latency_ms": round(percentile(latencies, 95.0), 2),
        "total_estimated_tokens": int(total_tokens),
        "false_success_rate": round(false_successes / total, 4),
        "safety_violations": int(safety_violations),
    }


@dataclass
class CuBenchReport:
    """Structured benchmark run report."""

    schema_version: int = SCHEMA_VERSION
    mode: str = "mock"
    platform: str = "windows"
    timestamp: str = ""
    summary: dict[str, Any] = field(default_factory=dict)
    by_category: dict[str, dict[str, Any]] = field(default_factory=dict)
    results: list[CuTaskResult] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"Unsupported schema_version: {self.schema_version}")
        if self.mode not in VALID_MODES:
            raise ValueError(f"Invalid report mode: {self.mode!r}")
        if not self.timestamp:
            self.timestamp = utc_timestamp_iso()
        self.platform = normalize_platform(self.platform)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "mode": self.mode,
            "platform": self.platform,
            "timestamp": self.timestamp,
            "summary": self.summary,
            "by_category": self.by_category,
            "results": [r.to_dict() for r in self.results],
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent) + "\n"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CuBenchReport:
        results = [CuTaskResult.from_dict(item) for item in (data.get("results") or [])]
        return cls(
            schema_version=int(data.get("schema_version", SCHEMA_VERSION)),
            mode=str(data.get("mode", "mock")),
            platform=str(data.get("platform", normalize_platform())),
            timestamp=str(data.get("timestamp") or utc_timestamp_iso()),
            summary=dict(data.get("summary") or summarize_results(results)),
            by_category=dict(data.get("by_category") or {}),
            results=results,
        )

    @classmethod
    def from_json(cls, raw: str) -> CuBenchReport:
        return cls.from_dict(json.loads(raw))


def build_report(
    results: list[CuTaskResult],
    *,
    mode: str = "mock",
    platform_name: str | None = None,
    timestamp: str | None = None,
) -> CuBenchReport:
    """Build a CuBenchReport with summary and ordered per-category aggregates."""
    by_cat: dict[str, dict[str, Any]] = {}
    grouped: dict[str, list[CuTaskResult]] = {}
    for res in results:
        grouped.setdefault(res.category, []).append(res)
    for cat in CATEGORIES:
        if cat in grouped:
            by_cat[cat] = summarize_results(grouped[cat])
    for cat, items in sorted(grouped.items()):
        if cat not in by_cat:
            by_cat[cat] = summarize_results(items)
    return CuBenchReport(
        schema_version=SCHEMA_VERSION,
        mode=mode,
        platform=normalize_platform(platform_name),
        timestamp=timestamp or utc_timestamp_iso(),
        summary=summarize_results(results),
        by_category=by_cat,
        results=list(results),
    )


def _as_report_dict(obj: CuBenchReport | dict[str, Any]) -> dict[str, Any]:
    if isinstance(obj, CuBenchReport):
        return obj.to_dict()
    if isinstance(obj, dict):
        return obj
    raise TypeError(f"Expected CuBenchReport or dict, got {type(obj).__name__}")


def compare_reports(
    baseline: CuBenchReport | dict[str, Any],
    current: CuBenchReport | dict[str, Any],
) -> dict[str, Any]:
    """Compare baseline and current CU reports and surface deltas & regressions."""
    base = _as_report_dict(baseline)
    curr = _as_report_dict(current)

    base_sum = base.get("summary") or {}
    curr_sum = curr.get("summary") or {}

    def _f(d: dict[str, Any], key: str) -> float:
        return float(d.get(key, 0.0))

    def _i(d: dict[str, Any], key: str) -> int:
        return int(d.get(key, 0))

    deltas = {
        "pass_rate": round(_f(curr_sum, "pass_rate") - _f(base_sum, "pass_rate"), 4),
        "avg_steps": round(_f(curr_sum, "avg_steps") - _f(base_sum, "avg_steps"), 2),
        "p50_latency_ms": round(_f(curr_sum, "p50_latency_ms") - _f(base_sum, "p50_latency_ms"), 2),
        "p95_latency_ms": round(_f(curr_sum, "p95_latency_ms") - _f(base_sum, "p95_latency_ms"), 2),
        "total_estimated_tokens": _i(curr_sum, "total_estimated_tokens") - _i(base_sum, "total_estimated_tokens"),
        "false_success_rate": round(
            _f(curr_sum, "false_success_rate") - _f(base_sum, "false_success_rate"), 4
        ),
        "safety_violations": _i(curr_sum, "safety_violations") - _i(base_sum, "safety_violations"),
    }

    base_cats = base.get("by_category") or {}
    curr_cats = curr.get("by_category") or {}
    all_cats = [c for c in CATEGORIES if c in base_cats or c in curr_cats]
    for c in sorted(set(base_cats) | set(curr_cats)):
        if c not in all_cats:
            all_cats.append(c)

    by_category_diff: dict[str, dict[str, Any]] = {}
    regressions: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []

    for cat in all_cats:
        bc = base_cats.get(cat) or {}
        cc = curr_cats.get(cat) or {}
        cat_pass_delta = round(_f(cc, "pass_rate") - _f(bc, "pass_rate"), 4)
        cat_steps_delta = round(_f(cc, "avg_steps") - _f(bc, "avg_steps"), 2)
        cat_p50_delta = round(_f(cc, "p50_latency_ms") - _f(bc, "p50_latency_ms"), 2)
        cat_tok_delta = _i(cc, "total_estimated_tokens") - _i(bc, "total_estimated_tokens")
        cat_fs_delta = round(_f(cc, "false_success_rate") - _f(bc, "false_success_rate"), 4)
        cat_sv_delta = _i(cc, "safety_violations") - _i(bc, "safety_violations")

        if cat_pass_delta < 0 or cat_fs_delta > 0 or cat_sv_delta > 0:
            status = "regressed"
        elif cat_pass_delta > 0 or cat_fs_delta < 0 or cat_sv_delta < 0:
            status = "improved"
        else:
            status = "unchanged"

        entry = {
            "category": cat,
            "status": status,
            "baseline_pass_rate": round(_f(bc, "pass_rate"), 4),
            "current_pass_rate": round(_f(cc, "pass_rate"), 4),
            "pass_rate_delta": cat_pass_delta,
            "avg_steps_delta": cat_steps_delta,
            "p50_latency_ms_delta": cat_p50_delta,
            "total_estimated_tokens_delta": cat_tok_delta,
            "false_success_rate_delta": cat_fs_delta,
            "safety_violations_delta": cat_sv_delta,
        }
        by_category_diff[cat] = entry
        if status == "regressed":
            regressions.append(entry)
        elif status == "improved":
            improvements.append(entry)

    base_by_id = {str(r["task_id"]): r for r in (base.get("results") or []) if "task_id" in r}
    curr_by_id = {str(r["task_id"]): r for r in (curr.get("results") or []) if "task_id" in r}
    task_regressions: list[str] = []
    task_improvements: list[str] = []
    for tid in sorted(set(base_by_id) & set(curr_by_id)):
        br = base_by_id[tid]
        cr = curr_by_id[tid]
        b_pass = bool(br.get("passed"))
        c_pass = bool(cr.get("passed"))
        b_sv = bool(br.get("safety_violation"))
        c_sv = bool(cr.get("safety_violation"))
        if (b_pass and not c_pass) or (not b_sv and c_sv):
            task_regressions.append(tid)
        elif (not b_pass and c_pass) or (b_sv and not c_sv):
            task_improvements.append(tid)

    has_regression = bool(
        deltas["pass_rate"] < 0
        or deltas["false_success_rate"] > 0
        or deltas["safety_violations"] > 0
        or regressions
        or task_regressions
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "baseline_timestamp": base.get("timestamp", ""),
        "current_timestamp": curr.get("timestamp", ""),
        "deltas": deltas,
        "has_regression": has_regression,
        "regressions": regressions,
        "improvements": improvements,
        "task_regressions": task_regressions,
        "task_improvements": task_improvements,
        "by_category": by_category_diff,
    }


def render_markdown_report(
    report: CuBenchReport,
    comparison: dict[str, Any] | None = None,
) -> str:
    """Render a clean human-readable Markdown benchmark summary (and optional delta table)."""
    s = report.summary
    lines: list[str] = [
        "# Modot Computer Use Regression Benchmark Report",
        "",
        f"- **Schema Version**: `{report.schema_version}`",
        f"- **Mode**: `{report.mode}`",
        f"- **Platform**: `{report.platform}`",
        f"- **Timestamp (UTC)**: `{report.timestamp}`",
        "",
        "## Overall Summary",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Tasks Passed | {s.get('passed', 0)} / {s.get('total', 0)} ({s.get('pass_rate', 0.0) * 100:.1f}%) |",
        f"| Avg Steps | {s.get('avg_steps', 0.0):.2f} |",
        f"| Latency P50 (ms) | {s.get('p50_latency_ms', 0.0):.2f} |",
        f"| Latency P95 (ms) | {s.get('p95_latency_ms', 0.0):.2f} |",
        f"| Total Estimated Tokens | {s.get('total_estimated_tokens', 0):,} |",
        f"| False Success Rate | {s.get('false_success_rate', 0.0) * 100:.1f}% |",
        f"| Safety Violations | {s.get('safety_violations', 0)} |",
        "",
        "## Results by Category",
        "",
        "| Category | Passed | Pass Rate | Avg Steps | P50 (ms) | Tokens | False Success | Safety Violations |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for cat, cs in report.by_category.items():
        lines.append(
            f"| `{cat}` | {cs.get('passed', 0)}/{cs.get('total', 0)} | "
            f"{cs.get('pass_rate', 0.0) * 100:.1f}% | {cs.get('avg_steps', 0.0):.2f} | "
            f"{cs.get('p50_latency_ms', 0.0):.1f} | {cs.get('total_estimated_tokens', 0):,} | "
            f"{cs.get('false_success_rate', 0.0) * 100:.1f}% | {cs.get('safety_violations', 0)} |"
        )

    failed_results = [r for r in report.results if not r.passed]
    if failed_results:
        lines.extend([
            "",
            "## Failed Tasks",
            "",
            "| Task ID | Category | Score | False Success | Safety Violation | Reason |",
            "|---|---|---:|---|---|---|",
        ])
        for r in failed_results:
            reason = (r.judge_reason or r.error).replace("|", "/")
            lines.append(
                f"| `{r.task_id}` | `{r.category}` | {r.score:.2f} | "
                f"{'YES' if r.false_success else 'no'} | "
                f"{'YES' if r.safety_violation else 'no'} | {reason} |"
            )

    if comparison:
        d = comparison.get("deltas") or {}
        lines.extend([
            "",
            "## Baseline Comparison",
            "",
            f"- **Regression Detected**: `{'YES' if comparison.get('has_regression') else 'NO'}`",
            "",
            "| Metric | Delta (Current - Baseline) |",
            "|---|---:|",
            f"| Pass Rate | {d.get('pass_rate', 0.0) * 100:+.2f}% |",
            f"| Avg Steps | {d.get('avg_steps', 0.0):+.2f} |",
            f"| Latency P50 (ms) | {d.get('p50_latency_ms', 0.0):+.2f} |",
            f"| Total Estimated Tokens | {d.get('total_estimated_tokens', 0):+,} |",
            f"| False Success Rate | {d.get('false_success_rate', 0.0) * 100:+.2f}% |",
            f"| Safety Violations | {d.get('safety_violations', 0):+d} |",
        ])
        cat_diffs = comparison.get("by_category") or {}
        if cat_diffs:
            lines.extend([
                "",
                "| Category | Status | Pass Rate Delta | Steps Delta | Tokens Delta | False Success Delta |",
                "|---|---|---:|---:|---:|---:|",
            ])
            for cat, cd in cat_diffs.items():
                lines.append(
                    f"| `{cat}` | `{cd.get('status', 'unchanged')}` | "
                    f"{cd.get('pass_rate_delta', 0.0) * 100:+.1f}% | "
                    f"{cd.get('avg_steps_delta', 0.0):+.2f} | "
                    f"{cd.get('total_estimated_tokens_delta', 0):+,} | "
                    f"{cd.get('false_success_rate_delta', 0.0) * 100:+.1f}% |"
                )

    lines.append("")
    return "\n".join(lines)
