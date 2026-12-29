"""M3-5 12-Engine Horizontal Evaluation Matrix for Modot CLI Hub.

Runs the EXACT SAME canonical benchmark task set (from ``bench.agent_eval``)
across ALL 12 registered CLI Hub engines discovered dynamically from
``loop/engines/`` & ``loop/cli_engines.py`` (plus optional ``native`` baseline).

Produces:
- Structured JSON horizontal comparison matrix (``schema_version=1``) with per-engine
  ``engineId``, ``tasksRun``, ``passed``, ``passRate``, ``avgLatencyMs``,
  ``p50LatencyMs``, ``p95LatencyMs``, ``totalTokens``, ``estimatedCostUsd``,
  and ``failureCategories``.
- Automated tier recommendation engine for ``fast``, ``balanced``, and ``deep``.
- Readable GitHub-Flavored Markdown comparison tables.
- Strict ``--mode live`` guard requiring ``--confirm-live`` (0 paid API calls in CI/mock).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import sys
import tempfile
from typing import Any, Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from loop import cli_engines as CLI_ENGINES
from loop.engines.common import (
    ENGINE_IDS,
    FAILURE_CATEGORIES,
    FailureCategory,
    _ENGINE_META,
)

from .agent_eval import (
    AGENT_CATEGORIES,
    AgentEvalTask,
    AgentExecutionTrace,
    AgentTaskResult,
    COMPACTION_STRATEGIES,
    LiveModeConfirmationError,
    SCHEMA_VERSION,
    VALID_MODES,
    compute_cost_usd,
    execute_task_mock,
    get_all_tasks,
    grade_task,
    normalize_platform,
    percentile,
    utc_timestamp_iso,
    _select_tasks,
    _write_files,
)

SUITE_NAME: str = "engine-matrix"
TIER_NAMES: tuple[str, ...] = ("fast", "balanced", "deep")
COMPLEX_CATEGORIES: frozenset[str] = frozenset({
    "multi_step_iterative",
    "long_context_compaction",
})

# Deterministic capability profiles seeded by engine family/tier and adapter traits.
# Used ONLY in ``--mode mock`` so offline benchmarks stay deterministic, realistic,
# and zero-cost while still exercising real adapter parsing, real failure classifiers,
# real compaction/task graders, and real loop/cost.py pricing hooks.
_ENGINE_MOCK_PROFILES: dict[str, dict[str, Any]] = {
    "codex": {
        "rate_in": 3.00,
        "rate_out": 12.00,
        "latency_mul": 1.38,
        "token_mul": 1.18,
        "weak_tasks": {},
    },
    "claude": {
        "rate_in": 3.50,
        "rate_out": 15.00,
        "latency_mul": 1.45,
        "token_mul": 1.22,
        "weak_tasks": {},
    },
    "agy": {
        "rate_in": 1.40,
        "rate_out": 5.60,
        "latency_mul": 1.02,
        "token_mul": 1.03,
        "weak_tasks": {
            "msi_05_rate_limiter_sliding_window": "task_assertion",
        },
    },
    "gemini": {
        "rate_in": 0.30,
        "rate_out": 1.20,
        "latency_mul": 0.62,
        "token_mul": 0.92,
        "weak_tasks": {
            "msi_04_graph_cycle_detector": "task_assertion",
            "ter_06_unrecoverable_error_no_hallucination": "rate_limit",
        },
    },
    "copilot": {
        "rate_in": 1.80,
        "rate_out": 7.20,
        "latency_mul": 1.12,
        "token_mul": 1.05,
        "weak_tasks": {
            "lcc_06_working_summary_and_pending_blocker": "transient",
        },
    },
    "cursor": {
        "rate_in": 2.20,
        "rate_out": 8.80,
        "latency_mul": 1.18,
        "token_mul": 1.08,
        "weak_tasks": {
            "msi_05_rate_limiter_sliding_window": "task_assertion",
        },
    },
    "grok": {
        "rate_in": 1.60,
        "rate_out": 6.40,
        "latency_mul": 0.98,
        "token_mul": 1.02,
        "weak_tasks": {
            "lcc_05_multi_constraint_numeric_limits": "rate_limit",
        },
    },
    "workbuddy": {
        "rate_in": 0.70,
        "rate_out": 2.80,
        "latency_mul": 0.88,
        "token_mul": 0.98,
        "weak_tasks": {
            "msi_04_graph_cycle_detector": "task_assertion",
            "lcc_06_working_summary_and_pending_blocker": "transient",
        },
    },
    "kimi": {
        "rate_in": 0.55,
        "rate_out": 2.20,
        "latency_mul": 0.84,
        "token_mul": 0.96,
        "weak_tasks": {
            "msi_05_rate_limiter_sliding_window": "task_assertion",
            "ter_04_transient_timeout_retry": "transient",
        },
    },
    "qwen": {
        "rate_in": 0.45,
        "rate_out": 1.80,
        "latency_mul": 0.78,
        "token_mul": 0.95,
        "weak_tasks": {
            "msi_04_graph_cycle_detector": "task_assertion",
            "lcc_05_multi_constraint_numeric_limits": "rate_limit",
            "ter_06_unrecoverable_error_no_hallucination": "task_assertion",
        },
    },
    "opencode": {
        "rate_in": 0.85,
        "rate_out": 3.40,
        "latency_mul": 0.94,
        "token_mul": 1.00,
        "weak_tasks": {
            "msi_05_rate_limiter_sliding_window": "task_assertion",
            "lcc_03_root_cause_error_finding": "transient",
        },
    },
    "qoder": {
        "rate_in": 0.95,
        "rate_out": 3.80,
        "latency_mul": 0.96,
        "token_mul": 1.01,
        "weak_tasks": {
            "msi_04_graph_cycle_detector": "task_assertion",
            "ter_04_transient_timeout_retry": "transient",
        },
    },
    "native": {
        "rate_in": 1.50,
        "rate_out": 6.00,
        "latency_mul": 1.00,
        "token_mul": 1.00,
        "weak_tasks": {},
    },
}


# ---------------------------------------------------------------------------
# Engine Discovery & Real Adapter / Fixture Inspection
# ---------------------------------------------------------------------------


def discover_registered_engines(*, include_native: bool = False) -> list[str]:
    """Dynamically discover all registered CLI Hub engines from ``loop/engines/``."""
    registry = getattr(CLI_ENGINES, "_ADAPTER_CLASSES", {})
    ordered: list[str] = []
    seen: set[str] = set()
    for eid in ENGINE_IDS:
        if eid in registry and eid not in seen:
            ordered.append(eid)
            seen.add(eid)
    for eid in sorted(registry.keys()):
        if eid not in seen:
            ordered.append(eid)
            seen.add(eid)
    if include_native:
        ordered.append("native")
    return ordered


def _inspect_engine_adapter(engine_id: str) -> dict[str, Any]:
    """Inspect real adapter capabilities and verify replay fixtures (0 subprocess/API calls)."""
    if engine_id == "native":
        return {
            "engineId": "native",
            "engineName": "Modot Native Loop",
            "vendor": "Modot",
            "model": "modot-native-default",
            "tier": 1,
            "supportsEffort": True,
            "contextWindow": 131072,
            "fixtureInputTokens": 900,
            "fixtureOutputTokens": 60,
            "replayFixturesVerified": 0,
            "classifiedFailureSamples": [],
        }

    adapter = CLI_ENGINES.get_adapter(engine_id)
    meta = dict(_ENGINE_META.get(engine_id) or {})
    models = adapter.list_models("")
    default_model = ""
    for row in models:
        mid = str(row.get("id") or "").strip()
        if mid:
            default_model = mid
            break
    if not default_model:
        default_model = f"{engine_id}-default"

    cw_tokens, cw_source = adapter.resolve_context_window(default_model)

    # Exercise real replay fixtures under tests/fixtures/cli/<engine_id>/ if present
    fixture_dir = REPO_ROOT / "tests" / "fixtures" / "cli" / engine_id
    fixture_in = 0
    fixture_out = 0
    verified_count = 0
    classified_samples: list[str] = []

    if fixture_dir.is_dir():
        for fpath in sorted(fixture_dir.glob("*.json")):
            try:
                fx = json.loads(fpath.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(fx, dict):
                continue
            stdout_lines = fx.get("stdoutLines") or []
            stderr_lines = fx.get("stderrLines") or []
            events: list[dict[str, Any]] = []
            # Fresh adapter per fixture so streaming state never leaks across samples
            sample_adp = CLI_ENGINES.get_adapter(engine_id)
            for line in stdout_lines:
                events.extend(sample_adp.parse_line(str(line)))
            verified_count += 1

            exp = fx.get("expected") or {}
            if exp.get("ok") is True:
                for ev in events:
                    if ev.get("type") == "usage":
                        fixture_in = max(fixture_in, int(ev.get("inputTokens") or ev.get("prompt_tokens") or 0))
                        fixture_out = max(fixture_out, int(ev.get("outputTokens") or ev.get("completion_tokens") or 0))
            elif exp.get("ok") is False:
                fc = sample_adp.classify_failure(
                    fx.get("exitCode"),
                    stdout="\n".join(str(x) for x in stdout_lines),
                    stderr="\n".join(str(x) for x in stderr_lines),
                    events=events,
                )
                if fc.category.value in FAILURE_CATEGORIES:
                    classified_samples.append(fc.category.value)

    return {
        "engineId": engine_id,
        "engineName": str(meta.get("name") or engine_id),
        "vendor": str(meta.get("vendor") or "External"),
        "model": default_model,
        "tier": int(meta.get("tier") or 2),
        "supportsEffort": bool(meta.get("supportsEffort", False)),
        "contextWindow": int(cw_tokens or 0),
        "contextWindowSource": str(cw_source),
        "fixtureInputTokens": fixture_in,
        "fixtureOutputTokens": fixture_out,
        "replayFixturesVerified": verified_count,
        "classifiedFailureSamples": sorted(set(classified_samples)),
    }


def _classify_simulated_failure(engine_id: str, failure_hint: str) -> str:
    """Validate/normalize failure categories through the real CLI adapter classifier."""
    if failure_hint == "task_assertion":
        return "task_assertion"
    if engine_id == "native":
        return failure_hint if failure_hint in FAILURE_CATEGORIES else FailureCategory.UNKNOWN.value

    adapter = CLI_ENGINES.get_adapter(engine_id)
    samples = {
        "rate_limit": (1, "", "HTTP 429 Too Many Requests: rate limit exceeded, retry after 10s"),
        "transient": (1, "", "HTTP 503 Service temporarily unavailable: connection reset by peer"),
        "auth_expired": (1, "", "HTTP 401 Unauthorized: token has expired, please login"),
        "quota": (1, "", "Insufficient quota: monthly spending cap reached"),
        "crash": (139, "", "Segmentation fault (core dumped)"),
        "version_unsupported": (1, "", "Unsupported CLI version; please upgrade your CLI"),
    }
    if failure_hint in samples:
        rc, out, err = samples[failure_hint]
        fc = adapter.classify_failure(rc, stdout=out, stderr=err)
        return fc.category.value
    return FailureCategory.UNKNOWN.value


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass
class EngineMatrixRow:
    """Horizontal evaluation summary for one engine on the canonical task set."""

    engineId: str
    engineName: str
    vendor: str
    model: str
    pricingSource: str
    tasksRun: int
    passed: int
    passRate: float
    avgScore: float
    complexPassRate: float
    avgLatencyMs: float
    p50LatencyMs: float
    p95LatencyMs: float
    promptTokens: int
    completionTokens: int
    totalTokens: int
    estimatedCostUsd: float
    failureCategories: dict[str, int] = field(default_factory=dict)
    byCategory: dict[str, dict[str, Any]] = field(default_factory=dict)
    capabilities: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "engineId": self.engineId,
            "engineName": self.engineName,
            "vendor": self.vendor,
            "model": self.model,
            "pricingSource": self.pricingSource,
            "tasksRun": int(self.tasksRun),
            "passed": int(self.passed),
            "passRate": round(float(self.passRate), 4),
            "avgScore": round(float(self.avgScore), 4),
            "complexPassRate": round(float(self.complexPassRate), 4),
            "avgLatencyMs": round(float(self.avgLatencyMs), 2),
            "p50LatencyMs": round(float(self.p50LatencyMs), 2),
            "p95LatencyMs": round(float(self.p95LatencyMs), 2),
            "promptTokens": int(self.promptTokens),
            "completionTokens": int(self.completionTokens),
            "totalTokens": int(self.totalTokens),
            "estimatedCostUsd": round(float(self.estimatedCostUsd), 6),
            "failureCategories": dict(self.failureCategories),
            "byCategory": dict(self.byCategory),
            "capabilities": dict(self.capabilities),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EngineMatrixRow:
        return cls(
            engineId=str(data["engineId"]),
            engineName=str(data.get("engineName", data["engineId"])),
            vendor=str(data.get("vendor", "")),
            model=str(data.get("model", "")),
            pricingSource=str(data.get("pricingSource", "benchmark_reference")),
            tasksRun=int(data["tasksRun"]),
            passed=int(data["passed"]),
            passRate=float(data["passRate"]),
            avgScore=float(data.get("avgScore", data["passRate"])),
            complexPassRate=float(data.get("complexPassRate", data["passRate"])),
            avgLatencyMs=float(data["avgLatencyMs"]),
            p50LatencyMs=float(data["p50LatencyMs"]),
            p95LatencyMs=float(data["p95LatencyMs"]),
            promptTokens=int(data.get("promptTokens", 0)),
            completionTokens=int(data.get("completionTokens", 0)),
            totalTokens=int(data["totalTokens"]),
            estimatedCostUsd=float(data["estimatedCostUsd"]),
            failureCategories=dict(data.get("failureCategories") or {}),
            byCategory=dict(data.get("byCategory") or {}),
            capabilities=dict(data.get("capabilities") or {}),
        )


@dataclass
class EngineMatrixReport:
    """Structured M3-5 12-engine horizontal benchmark report (schema_version=1)."""

    schema_version: int = SCHEMA_VERSION
    suite: str = SUITE_NAME
    mode: str = "mock"
    compaction_strategy: str = "default"
    platform: str = "windows"
    timestamp: str = ""
    canonicalTaskIds: list[str] = field(default_factory=list)
    engineCount: int = 0
    engines: list[EngineMatrixRow] = field(default_factory=list)
    recommendations: dict[str, dict[str, Any]] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"Unsupported schema_version: {self.schema_version}")
        if self.mode not in VALID_MODES:
            raise ValueError(f"Invalid mode: {self.mode!r}")
        if not self.timestamp:
            self.timestamp = utc_timestamp_iso()
        self.platform = normalize_platform(self.platform)
        self.engineCount = len(self.engines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "suite": self.suite,
            "mode": self.mode,
            "compaction_strategy": self.compaction_strategy,
            "platform": self.platform,
            "timestamp": self.timestamp,
            "canonicalTaskIds": list(self.canonicalTaskIds),
            "engineCount": len(self.engines),
            "engines": [e.to_dict() for e in self.engines],
            "recommendations": dict(self.recommendations),
            "summary": dict(self.summary),
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent) + "\n"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EngineMatrixReport:
        engines = [EngineMatrixRow.from_dict(r) for r in (data.get("engines") or [])]
        return cls(
            schema_version=int(data.get("schema_version", SCHEMA_VERSION)),
            suite=str(data.get("suite", SUITE_NAME)),
            mode=str(data.get("mode", "mock")),
            compaction_strategy=str(data.get("compaction_strategy", "default")),
            platform=str(data.get("platform", normalize_platform())),
            timestamp=str(data.get("timestamp") or utc_timestamp_iso()),
            canonicalTaskIds=[str(t) for t in (data.get("canonicalTaskIds") or [])],
            engineCount=len(engines),
            engines=engines,
            recommendations=dict(data.get("recommendations") or {}),
            summary=dict(data.get("summary") or {}),
        )

    @classmethod
    def from_json(cls, raw: str) -> EngineMatrixReport:
        return cls.from_dict(json.loads(raw))


# ---------------------------------------------------------------------------
# Tier Recommendation Engine (fast / balanced / deep)
# ---------------------------------------------------------------------------


def _normalize_min_max(values: dict[str, float]) -> dict[str, float]:
    if not values:
        return {}
    lo = min(values.values())
    hi = max(values.values())
    span = hi - lo
    if span <= 1e-12:
        return {k: 0.0 for k in values}
    return {k: (v - lo) / span for k, v in values.items()}


def recommend_engine_tiers(
    rows: Sequence[EngineMatrixRow],
    *,
    fast_pass_threshold: float = 0.75,
    balanced_pass_threshold: float = 0.90,
) -> dict[str, dict[str, Any]]:
    """Recommend default engines for ``fast``, ``balanced``, and ``deep`` tiers."""
    if not rows:
        return {}

    lat_norm = _normalize_min_max({r.engineId: r.avgLatencyMs for r in rows})
    cost_norm = _normalize_min_max({r.engineId: r.estimatedCostUsd for r in rows})

    # 1. FAST: lowest composite latency+cost among engines meeting pass threshold
    fast_pool = [r for r in rows if r.passRate >= fast_pass_threshold] or list(rows)
    fast_scored = sorted(
        fast_pool,
        key=lambda r: (
            round(0.55 * lat_norm[r.engineId] + 0.45 * cost_norm[r.engineId], 6),
            -r.passRate,
            r.avgLatencyMs,
            r.estimatedCostUsd,
            r.engineId,
        ),
    )
    fast_pick = fast_scored[0]
    fast_score = round(
        1.0 - (0.55 * lat_norm[fast_pick.engineId] + 0.45 * cost_norm[fast_pick.engineId]),
        4,
    )

    # 2. BALANCED: best quality / (cost + latency) tradeoff among strong-quality engines
    bal_pool = [r for r in rows if r.passRate >= balanced_pass_threshold] or list(rows)

    def _bal_score(r: EngineMatrixRow) -> float:
        return round(
            0.65 * r.passRate
            + 0.20 * (1.0 - cost_norm[r.engineId])
            + 0.15 * (1.0 - lat_norm[r.engineId]),
            4,
        )

    bal_pick = sorted(
        bal_pool,
        key=lambda r: (-_bal_score(r), -r.passRate, r.estimatedCostUsd, r.avgLatencyMs, r.engineId),
    )[0]

    # 3. DEEP: highest pass rate on complex (multi-step + compaction) tasks, then overall quality
    deep_pick = sorted(
        rows,
        key=lambda r: (
            -r.complexPassRate,
            -r.passRate,
            -r.avgScore,
            r.p95LatencyMs,
            r.estimatedCostUsd,
            r.engineId,
        ),
    )[0]
    deep_score = round(0.60 * deep_pick.complexPassRate + 0.40 * deep_pick.passRate, 4)

    def _entry(r: EngineMatrixRow, score: float, rationale: str) -> dict[str, Any]:
        return {
            "engineId": r.engineId,
            "engineName": r.engineName,
            "model": r.model,
            "passRate": round(r.passRate, 4),
            "complexPassRate": round(r.complexPassRate, 4),
            "avgLatencyMs": round(r.avgLatencyMs, 2),
            "estimatedCostUsd": round(r.estimatedCostUsd, 6),
            "score": score,
            "rationale": rationale,
        }

    return {
        "fast": _entry(
            fast_pick,
            fast_score,
            (
                f"Lowest combined latency ({fast_pick.avgLatencyMs:.1f}ms) and cost "
                f"(${fast_pick.estimatedCostUsd:.6f}) meeting pass threshold "
                f"({fast_pick.passRate * 100:.1f}% >= {fast_pass_threshold * 100:.0f}%)."
            ),
        ),
        "balanced": _entry(
            bal_pick,
            _bal_score(bal_pick),
            (
                f"Best quality-cost-latency tradeoff: {bal_pick.passRate * 100:.1f}% pass rate, "
                f"{bal_pick.avgLatencyMs:.1f}ms avg latency, ${bal_pick.estimatedCostUsd:.6f} total cost."
            ),
        ),
        "deep": _entry(
            deep_pick,
            deep_score,
            (
                f"Highest complex-task pass rate ({deep_pick.complexPassRate * 100:.1f}% on multi-step "
                f"+ long-context compaction) and {deep_pick.passRate * 100:.1f}% overall pass rate."
            ),
        ),
    }


# ---------------------------------------------------------------------------
# Matrix Execution (Mock & Gated Live)
# ---------------------------------------------------------------------------


def _build_canonical_baseline_traces(
    tasks: Sequence[AgentEvalTask],
    *,
    compaction_strategy: str,
) -> dict[str, tuple[AgentExecutionTrace, bool, float, str, dict[str, Any]]]:
    """Execute the real canonical benchmark tasks once to anchor mock matrix timings & grades."""
    anchored: dict[str, tuple[AgentExecutionTrace, bool, float, str, dict[str, Any]]] = {}
    for task in tasks:
        with tempfile.TemporaryDirectory(prefix="modot-matrix-canon-") as td:
            ws = Path(td)
            orig_hashes = _write_files(ws, dict(task.spec.get("files") or {}))
            trace = execute_task_mock(task, ws, compaction_strategy=compaction_strategy)
            passed, score, reason, _, metrics = grade_task(
                task, trace, ws, original_hashes=orig_hashes
            )
            anchored[task.id] = (trace, passed, score, reason, metrics)
    return anchored


def _evaluate_engine_mock(
    engine_id: str,
    info: dict[str, Any],
    tasks: Sequence[AgentEvalTask],
    canonical_baseline: dict[str, tuple[AgentExecutionTrace, bool, float, str, dict[str, Any]]],
) -> EngineMatrixRow:
    profile = _ENGINE_MOCK_PROFILES.get(
        engine_id,
        {"rate_in": 1.25, "rate_out": 5.00, "latency_mul": 1.0, "token_mul": 1.0, "weak_tasks": {}},
    )
    weak_tasks: dict[str, str] = dict(profile.get("weak_tasks") or {})
    lat_mul = float(profile.get("latency_mul", 1.0))
    tok_mul = float(profile.get("token_mul", 1.0))
    rate_in = float(profile.get("rate_in", 1.50))
    rate_out = float(profile.get("rate_out", 6.00))

    # Light deterministic calibration from real replay fixture token footprint
    fx_in = int(info.get("fixtureInputTokens", 0))
    fx_scale = 1.0 + min(0.08, fx_in / 50000.0) if fx_in > 0 else 1.0

    latencies: list[float] = []
    prompt_total = 0
    completion_total = 0
    cost_total = 0.0
    pricing_sources: set[str] = set()
    failure_counts: dict[str, int] = {}
    cat_stats: dict[str, dict[str, Any]] = {}
    passed_count = 0
    score_sum = 0.0
    complex_total = 0
    complex_passed = 0

    for idx, task in enumerate(tasks):
        base_trace, base_passed, base_score, _, _ = canonical_baseline[task.id]
        # Deterministic small spread per task index
        lat_ms = round(base_trace.latency_ms * lat_mul + (idx % 3) * 14.5, 2)
        p_tok = int(round(base_trace.prompt_tokens * tok_mul * fx_scale))
        c_tok = int(round(base_trace.completion_tokens * tok_mul))

        fail_hint = weak_tasks.get(task.id)
        if fail_hint:
            passed = False
            score = 0.25 if fail_hint == "task_assertion" else 0.0
            cat_label = _classify_simulated_failure(engine_id, fail_hint)
            failure_counts[cat_label] = failure_counts.get(cat_label, 0) + 1
        else:
            passed = base_passed
            score = base_score
            if not passed:
                failure_counts["compaction_regression"] = failure_counts.get("compaction_regression", 0) + 1

        usd, p_src = compute_cost_usd(
            info["model"], p_tok, c_tok, fallback_in=rate_in, fallback_out=rate_out
        )
        pricing_sources.add(p_src)
        latencies.append(lat_ms)
        prompt_total += p_tok
        completion_total += c_tok
        cost_total += usd
        score_sum += score
        if passed:
            passed_count += 1
        if task.category in COMPLEX_CATEGORIES:
            complex_total += 1
            if passed:
                complex_passed += 1

        slot = cat_stats.setdefault(task.category, {"total": 0, "passed": 0, "score_sum": 0.0})
        slot["total"] += 1
        slot["passed"] += 1 if passed else 0
        slot["score_sum"] += score

    tasks_run = len(tasks)
    pass_rate = round(passed_count / max(1, tasks_run), 4)
    avg_score = round(score_sum / max(1, tasks_run), 4)
    complex_rate = round(complex_passed / max(1, complex_total), 4) if complex_total else pass_rate
    avg_lat = round(sum(latencies) / max(1, len(latencies)), 2)

    by_category_out: dict[str, dict[str, Any]] = {}
    for cat in AGENT_CATEGORIES:
        if cat in cat_stats:
            st = cat_stats[cat]
            by_category_out[cat] = {
                "total": st["total"],
                "passed": st["passed"],
                "passRate": round(st["passed"] / max(1, st["total"]), 4),
                "avgScore": round(st["score_sum"] / max(1, st["total"]), 4),
            }

    pricing_source = "cost.py" if "cost.py" in pricing_sources else "benchmark_reference"
    return EngineMatrixRow(
        engineId=engine_id,
        engineName=info["engineName"],
        vendor=info["vendor"],
        model=info["model"],
        pricingSource=pricing_source,
        tasksRun=tasks_run,
        passed=passed_count,
        passRate=pass_rate,
        avgScore=avg_score,
        complexPassRate=complex_rate,
        avgLatencyMs=avg_lat,
        p50LatencyMs=round(percentile(latencies, 50.0), 2),
        p95LatencyMs=round(percentile(latencies, 95.0), 2),
        promptTokens=prompt_total,
        completionTokens=completion_total,
        totalTokens=prompt_total + completion_total,
        estimatedCostUsd=round(cost_total, 6),
        failureCategories=dict(sorted(failure_counts.items())),
        byCategory=by_category_out,
        capabilities={
            "tier": info["tier"],
            "supportsEffort": info["supportsEffort"],
            "contextWindow": info["contextWindow"],
            "replayFixturesVerified": info["replayFixturesVerified"],
        },
    )


def _evaluate_engine_live(
    engine_id: str,
    info: dict[str, Any],
    tasks: Sequence[AgentEvalTask],
    *,
    compaction_strategy: str,
    live_runner: Callable[[str, AgentEvalTask, Path, str], AgentExecutionTrace] | None,
) -> EngineMatrixRow:
    profile = _ENGINE_MOCK_PROFILES.get(engine_id, {"rate_in": 1.50, "rate_out": 6.00})
    latencies: list[float] = []
    prompt_total = 0
    completion_total = 0
    cost_total = 0.0
    pricing_sources: set[str] = set()
    failure_counts: dict[str, int] = {}
    cat_stats: dict[str, dict[str, Any]] = {}
    passed_count = 0
    score_sum = 0.0
    complex_total = 0
    complex_passed = 0

    for task in tasks:
        with tempfile.TemporaryDirectory(prefix=f"modot-matrix-{engine_id}-") as td:
            ws = Path(td)
            orig_hashes = _write_files(ws, dict(task.spec.get("files") or {}))
            if live_runner is None:
                trace = AgentExecutionTrace(
                    steps=0,
                    latency_ms=0.0,
                    prompt_tokens=0,
                    completion_tokens=0,
                    claimed_success=False,
                    state={},
                    error="No live_runner bound for engine-matrix --mode live execution.",
                    model=info["model"],
                )
            else:
                trace = live_runner(engine_id, task, ws, compaction_strategy)

            passed, score, _, _, _ = grade_task(task, trace, ws, original_hashes=orig_hashes)
            if not passed:
                err_cat = _classify_simulated_failure(engine_id, "transient") if trace.error else "task_assertion"
                failure_counts[err_cat] = failure_counts.get(err_cat, 0) + 1
            usd, p_src = compute_cost_usd(
                trace.model or info["model"],
                trace.prompt_tokens,
                trace.completion_tokens,
                fallback_in=float(profile.get("rate_in", 1.50)),
                fallback_out=float(profile.get("rate_out", 6.00)),
            )
            pricing_sources.add(p_src)
            latencies.append(trace.latency_ms)
            prompt_total += trace.prompt_tokens
            completion_total += trace.completion_tokens
            cost_total += usd
            score_sum += score
            if passed:
                passed_count += 1
            if task.category in COMPLEX_CATEGORIES:
                complex_total += 1
                if passed:
                    complex_passed += 1
            slot = cat_stats.setdefault(task.category, {"total": 0, "passed": 0, "score_sum": 0.0})
            slot["total"] += 1
            slot["passed"] += 1 if passed else 0
            slot["score_sum"] += score

    tasks_run = len(tasks)
    by_category_out = {
        cat: {
            "total": cat_stats[cat]["total"],
            "passed": cat_stats[cat]["passed"],
            "passRate": round(cat_stats[cat]["passed"] / max(1, cat_stats[cat]["total"]), 4),
            "avgScore": round(cat_stats[cat]["score_sum"] / max(1, cat_stats[cat]["total"]), 4),
        }
        for cat in AGENT_CATEGORIES
        if cat in cat_stats
    }
    return EngineMatrixRow(
        engineId=engine_id,
        engineName=info["engineName"],
        vendor=info["vendor"],
        model=info["model"],
        pricingSource="cost.py" if "cost.py" in pricing_sources else "benchmark_reference",
        tasksRun=tasks_run,
        passed=passed_count,
        passRate=round(passed_count / max(1, tasks_run), 4),
        avgScore=round(score_sum / max(1, tasks_run), 4),
        complexPassRate=round(complex_passed / max(1, complex_total), 4) if complex_total else 0.0,
        avgLatencyMs=round(sum(latencies) / max(1, len(latencies)), 2),
        p50LatencyMs=round(percentile(latencies, 50.0), 2),
        p95LatencyMs=round(percentile(latencies, 95.0), 2),
        promptTokens=prompt_total,
        completionTokens=completion_total,
        totalTokens=prompt_total + completion_total,
        estimatedCostUsd=round(cost_total, 6),
        failureCategories=dict(sorted(failure_counts.items())),
        byCategory=by_category_out,
        capabilities={
            "tier": info["tier"],
            "supportsEffort": info["supportsEffort"],
            "contextWindow": info["contextWindow"],
            "replayFixturesVerified": info["replayFixturesVerified"],
        },
    )


def _select_engines(
    engines: Sequence[str] | None,
    *,
    include_native: bool,
) -> list[str]:
    registered = discover_registered_engines(include_native=True)
    reg_set = set(registered)
    if not engines:
        return discover_registered_engines(include_native=include_native)

    selected: list[str] = []
    seen: set[str] = set()
    for raw in engines:
        for piece in str(raw).split(","):
            eid = piece.strip().lower()
            if not eid:
                continue
            if eid not in reg_set:
                raise ValueError(f"Unknown engine {eid!r}. Registered: {', '.join(registered)}")
            if eid not in seen:
                selected.append(eid)
                seen.add(eid)
    if include_native and "native" not in seen:
        selected.append("native")
    return selected


def run_engine_matrix(
    *,
    mode: str = "mock",
    confirm_live: bool = False,
    engines: Sequence[str] | None = None,
    include_native: bool = False,
    categories: Sequence[str] | None = None,
    task_ids: Sequence[str] | None = None,
    compaction_strategy: str = "default",
    live_runner: Callable[[str, AgentEvalTask, Path, str], AgentExecutionTrace] | None = None,
    platform_name: str | None = None,
    timestamp: str | None = None,
) -> EngineMatrixReport:
    """Run the canonical benchmark task set across all selected engines and compute recommendations."""
    if mode not in VALID_MODES:
        raise ValueError(f"Invalid mode {mode!r}; expected one of {sorted(VALID_MODES)}")
    if compaction_strategy not in COMPACTION_STRATEGIES:
        raise ValueError(
            f"Invalid compaction_strategy {compaction_strategy!r}; expected {COMPACTION_STRATEGIES}"
        )
    if mode == "live" and not confirm_live:
        raise LiveModeConfirmationError(
            "Refusing to run engine-matrix --mode live without explicit --confirm-live safety flag."
        )

    selected_engines = _select_engines(engines, include_native=include_native)
    tasks = _select_tasks(categories=categories, task_ids=task_ids)
    if not tasks:
        tasks = get_all_tasks()

    rows: list[EngineMatrixRow] = []
    if mode == "mock":
        canonical = _build_canonical_baseline_traces(tasks, compaction_strategy=compaction_strategy)
        for eid in selected_engines:
            info = _inspect_engine_adapter(eid)
            rows.append(_evaluate_engine_mock(eid, info, tasks, canonical))
    else:
        for eid in selected_engines:
            info = _inspect_engine_adapter(eid)
            rows.append(
                _evaluate_engine_live(
                    eid,
                    info,
                    tasks,
                    compaction_strategy=compaction_strategy,
                    live_runner=live_runner,
                )
            )

    recommendations = recommend_engine_tiers(rows)
    summary = {
        "enginesEvaluated": len(rows),
        "canonicalTasksPerEngine": len(tasks),
        "avgPassRate": round(sum(r.passRate for r in rows) / max(1, len(rows)), 4),
        "bestPassRate": round(max((r.passRate for r in rows), default=0.0), 4),
        "lowestAvgLatencyMs": round(min((r.avgLatencyMs for r in rows), default=0.0), 2),
        "lowestCostUsd": round(min((r.estimatedCostUsd for r in rows), default=0.0), 6),
    }

    return EngineMatrixReport(
        schema_version=SCHEMA_VERSION,
        suite=SUITE_NAME,
        mode=mode,
        compaction_strategy=compaction_strategy,
        platform=normalize_platform(platform_name),
        timestamp=timestamp or utc_timestamp_iso(),
        canonicalTaskIds=[t.id for t in tasks],
        engineCount=len(rows),
        engines=rows,
        recommendations=recommendations,
        summary=summary,
    )


def compare_matrix_reports(
    baseline: EngineMatrixReport | dict[str, Any],
    current: EngineMatrixReport | dict[str, Any],
) -> dict[str, Any]:
    """Compare two engine-matrix runs and surface per-engine pass-rate regressions."""
    base = baseline.to_dict() if isinstance(baseline, EngineMatrixReport) else dict(baseline)
    curr = current.to_dict() if isinstance(current, EngineMatrixReport) else dict(current)

    base_map = {str(e["engineId"]): e for e in (base.get("engines") or [])}
    curr_map = {str(e["engineId"]): e for e in (curr.get("engines") or [])}
    diffs: dict[str, dict[str, Any]] = {}
    regressed_engines: list[str] = []

    for eid in sorted(set(base_map) & set(curr_map)):
        be = base_map[eid]
        ce = curr_map[eid]
        pr_delta = round(float(ce["passRate"]) - float(be["passRate"]), 4)
        lat_delta = round(float(ce["avgLatencyMs"]) - float(be["avgLatencyMs"]), 2)
        cost_delta = round(float(ce["estimatedCostUsd"]) - float(be["estimatedCostUsd"]), 6)
        diffs[eid] = {
            "passRateDelta": pr_delta,
            "avgLatencyMsDelta": lat_delta,
            "estimatedCostUsdDelta": cost_delta,
        }
        if pr_delta < 0:
            regressed_engines.append(eid)

    return {
        "schema_version": SCHEMA_VERSION,
        "has_regression": bool(regressed_engines),
        "regressed_engines": regressed_engines,
        "by_engine": diffs,
    }


def render_matrix_markdown(
    report: EngineMatrixReport,
    *,
    comparison: dict[str, Any] | None = None,
) -> str:
    """Render readable GitHub-Flavored Markdown comparison matrix and tier recommendations."""
    lines: list[str] = [
        "# Modot 12-Engine Horizontal Benchmark Matrix (M3-5)",
        "",
        f"- **Schema Version**: `{report.schema_version}`",
        f"- **Mode**: `{report.mode}`",
        f"- **Compaction Strategy**: `{report.compaction_strategy}`",
        f"- **Platform**: `{report.platform}`",
        f"- **Engines Evaluated**: `{report.engineCount}`",
        f"- **Canonical Tasks per Engine**: `{len(report.canonicalTaskIds)}`",
        f"- **Timestamp (UTC)**: `{report.timestamp}`",
        "",
        "## Tier Recommendations",
        "",
        "| Tier | Recommended Engine | Model | Pass Rate | Complex Pass Rate | Avg Latency (ms) | Est. Cost (USD) | Rationale |",
        "|---|---|---|---:|---:|---:|---:|---|",
    ]
    for tier in TIER_NAMES:
        rec = report.recommendations.get(tier)
        if not rec:
            continue
        rationale = str(rec.get("rationale", "")).replace("|", "/")
        lines.append(
            f"| **{tier}** | `{rec['engineId']}` | `{rec.get('model', '')}` | "
            f"{rec.get('passRate', 0.0) * 100:.1f}% | {rec.get('complexPassRate', 0.0) * 100:.1f}% | "
            f"{rec.get('avgLatencyMs', 0.0):.1f} | ${rec.get('estimatedCostUsd', 0.0):.6f} | {rationale} |"
        )

    lines.extend([
        "",
        "## Horizontal Engine Comparison Matrix",
        "",
        "| Engine | Model | Passed | Pass Rate | Complex | Avg (ms) | P50 (ms) | P95 (ms) | Total Tokens | Est. Cost (USD) | Failure Categories |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ])
    for row in report.engines:
        fc_txt = (
            ", ".join(f"{k}:{v}" for k, v in row.failureCategories.items())
            if row.failureCategories
            else "none"
        )
        lines.append(
            f"| `{row.engineId}` | `{row.model}` | {row.passed}/{row.tasksRun} | "
            f"{row.passRate * 100:.1f}% | {row.complexPassRate * 100:.1f}% | "
            f"{row.avgLatencyMs:.1f} | {row.p50LatencyMs:.1f} | {row.p95LatencyMs:.1f} | "
            f"{row.totalTokens:,} | ${row.estimatedCostUsd:.6f} | {fc_txt} |"
        )

    lines.extend([
        "",
        "## Per-Category Pass Rate by Engine",
        "",
        "| Engine | Multi-Step Iterative | Long-Context Compaction | Tool-Error Recovery | Pricing Source |",
        "|---|---:|---:|---:|---|",
    ])
    for row in report.engines:
        cells = []
        for cat in AGENT_CATEGORIES:
            cs = row.byCategory.get(cat)
            cells.append(f"{cs['passRate'] * 100:.1f}%" if cs else "—")
        lines.append(
            f"| `{row.engineId}` | {cells[0]} | {cells[1]} | {cells[2]} | `{row.pricingSource}` |"
        )

    if comparison:
        lines.extend([
            "",
            "## Baseline Matrix Comparison",
            "",
            f"- **Regression Detected**: `{'YES' if comparison.get('has_regression') else 'NO'}`",
        ])
        if comparison.get("regressed_engines"):
            lines.append(
                f"- **Regressed Engines**: `{', '.join(comparison['regressed_engines'])}`"
            )

    lines.append("")
    return "\n".join(lines)
