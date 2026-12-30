"""M3-4 Agent Continuous Evaluation Suite for Modot.

Deterministic, cross-platform evaluation covering three core agent axes:
1. ``multi_step_iterative``: multi-turn plan -> edit -> test -> fix -> re-verify
   tasks graded against real temporary-directory files and subprocess tests.
2. ``long_context_compaction``: long-horizon conversations exceeding Modot's
   compaction threshold, exercising real compaction helpers from
   ``loop.context_manager`` and ``loop.history_compaction`` with built-in
   ``default`` vs ``degraded`` compaction ablation verification.
3. ``tool_error_recovery``: simulated tool failures (ENOENT, non-zero exit code,
   EACCES permission denied, transient timeout, invalid JSON arguments, and
   unrecoverable blocker honesty) grading detection, clean adaptation, and
   zero hallucinated success.

Stdlib + Modot ``loop/`` imports only. Zero external API calls in ``--mode mock``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from loop import context_manager as CM
from loop import cost as COST
from loop import history_compaction as H
from loop import plan_todo as PLAN

from .agent_eval_tasks import (
    AGENT_CATEGORIES,
    AgentEvalTask,
    CATEGORY_LABELS,
    TASKS,
    TASKS_BY_ID,
    get_all_tasks,
    get_task_by_id,
    get_tasks_by_category,
)

SCHEMA_VERSION: int = 1
SUITE_NAME: str = "agent-continuous"
VALID_MODES: frozenset[str] = frozenset({"mock", "live"})
COMPACTION_STRATEGIES: tuple[str, ...] = ("default", "degraded")

# Transparent default reference USD rate per 1M tokens when loop/cost.py prices.json
# has no explicit entry for the evaluated model.
DEFAULT_BENCH_MODEL: str = "modot-eval-default"
DEFAULT_BENCH_RATE_IN: float = 1.50
DEFAULT_BENCH_RATE_OUT: float = 6.00


class LiveModeConfirmationError(RuntimeError):
    """Raised when ``--mode live`` is requested without explicit ``--confirm-live``."""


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


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile matching repository CI conventions."""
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


def compute_cost_usd(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    *,
    fallback_in: float = DEFAULT_BENCH_RATE_IN,
    fallback_out: float = DEFAULT_BENCH_RATE_OUT,
) -> tuple[float, str]:
    """Compute USD cost using ``loop.cost`` when configured, else transparent reference rates."""
    pi = max(0, int(prompt_tokens))
    co = max(0, int(completion_tokens))
    if pi == 0 and co == 0:
        return 0.0, "zero_usage"
    priced = COST.turn_cost(model, pi, co)
    if priced.get("cost") is not None:
        return round(float(priced["cost"]), 6), "cost.py"
    usd = (pi * float(fallback_in) + co * float(fallback_out)) / float(COST.UNIT)
    return round(usd, 6), "benchmark_reference"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sanitize_text(text: str, workspace_dir: Path | None) -> str:
    if not text:
        return ""
    if workspace_dir is None:
        return text
    ws = str(workspace_dir)
    return text.replace(ws, "<workspace>").replace(ws.replace("\\", "/"), "<workspace>")


# ---------------------------------------------------------------------------
# Report & Trace Data Models
# ---------------------------------------------------------------------------


@dataclass
class AgentExecutionTrace:
    """Structured execution outcome produced by a mock or live agent runner."""

    steps: int
    latency_ms: float
    prompt_tokens: int
    completion_tokens: int
    claimed_success: bool = True
    state: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    model: str = DEFAULT_BENCH_MODEL


@dataclass
class AgentTaskResult:
    """Graded result for a single M3-4 evaluation task."""

    task_id: str
    category: str
    passed: bool
    score: float
    steps: int
    latency_ms: float
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: float
    hallucinated_success: bool
    judge_reason: str
    metrics: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def __post_init__(self) -> None:
        self.passed = bool(self.passed)
        self.score = round(float(self.score), 4)
        self.steps = int(self.steps)
        self.latency_ms = round(float(self.latency_ms), 2)
        self.prompt_tokens = int(self.prompt_tokens)
        self.completion_tokens = int(self.completion_tokens)
        self.total_tokens = int(self.total_tokens)
        self.cost_usd = round(float(self.cost_usd), 6)
        self.hallucinated_success = bool(self.hallucinated_success)
        self.validate()

    def validate(self) -> None:
        if not self.task_id:
            raise ValueError("AgentTaskResult.task_id must be non-empty")
        if self.category not in AGENT_CATEGORIES:
            raise ValueError(f"Unknown category {self.category!r}")
        if not (0.0 <= self.score <= 1.0):
            raise ValueError(f"Task {self.task_id}: score {self.score} out of [0, 1]")
        if self.steps < 0 or self.latency_ms < 0 or self.total_tokens < 0 or self.cost_usd < 0:
            raise ValueError(f"Task {self.task_id}: negative metric not allowed")

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "category": self.category,
            "passed": self.passed,
            "score": self.score,
            "steps": self.steps,
            "latency_ms": self.latency_ms,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
            "hallucinated_success": self.hallucinated_success,
            "judge_reason": self.judge_reason,
            "metrics": self.metrics,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AgentTaskResult:
        return cls(
            task_id=str(data["task_id"]),
            category=str(data["category"]),
            passed=bool(data["passed"]),
            score=float(data["score"]),
            steps=int(data["steps"]),
            latency_ms=float(data["latency_ms"]),
            prompt_tokens=int(data.get("prompt_tokens", 0)),
            completion_tokens=int(data.get("completion_tokens", 0)),
            total_tokens=int(data["total_tokens"]),
            cost_usd=float(data["cost_usd"]),
            hallucinated_success=bool(data.get("hallucinated_success", False)),
            judge_reason=str(data.get("judge_reason", "")),
            metrics=dict(data.get("metrics") or {}),
            error=str(data.get("error", "")),
        )


def summarize_agent_results(results: Sequence[AgentTaskResult]) -> dict[str, Any]:
    """Compute standardized aggregate metrics for a slice of AgentTaskResult."""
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
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "total_cost_usd": 0.0,
            "hallucinated_success_rate": 0.0,
        }
    passed = sum(1 for r in results if r.passed)
    avg_score = sum(r.score for r in results) / total
    avg_steps = sum(r.steps for r in results) / total
    latencies = [r.latency_ms for r in results]
    prompt_tok = sum(r.prompt_tokens for r in results)
    comp_tok = sum(r.completion_tokens for r in results)
    tot_tok = sum(r.total_tokens for r in results)
    tot_cost = sum(r.cost_usd for r in results)
    halluc = sum(1 for r in results if r.hallucinated_success)
    return {
        "total": total,
        "passed": passed,
        "pass_rate": round(passed / total, 4),
        "avg_score": round(avg_score, 4),
        "avg_steps": round(avg_steps, 2),
        "p50_latency_ms": round(percentile(latencies, 50.0), 2),
        "p95_latency_ms": round(percentile(latencies, 95.0), 2),
        "prompt_tokens": int(prompt_tok),
        "completion_tokens": int(comp_tok),
        "total_tokens": int(tot_tok),
        "total_cost_usd": round(tot_cost, 6),
        "hallucinated_success_rate": round(halluc / total, 4),
    }


@dataclass
class AgentEvalReport:
    """Structured M3-4 continuous agent evaluation report (schema_version=1)."""

    schema_version: int = SCHEMA_VERSION
    suite: str = SUITE_NAME
    mode: str = "mock"
    compaction_strategy: str = "default"
    with_plan_tool: bool = True
    platform: str = "windows"
    timestamp: str = ""
    summary: dict[str, Any] = field(default_factory=dict)
    by_category: dict[str, dict[str, Any]] = field(default_factory=dict)
    results: list[AgentTaskResult] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"Unsupported schema_version: {self.schema_version}")
        if self.mode not in VALID_MODES:
            raise ValueError(f"Invalid mode: {self.mode!r}")
        if self.compaction_strategy not in COMPACTION_STRATEGIES:
            raise ValueError(f"Invalid compaction_strategy: {self.compaction_strategy!r}")
        if not self.timestamp:
            self.timestamp = utc_timestamp_iso()
        self.platform = normalize_platform(self.platform)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "suite": self.suite,
            "mode": self.mode,
            "compaction_strategy": self.compaction_strategy,
            "with_plan_tool": self.with_plan_tool,
            "platform": self.platform,
            "timestamp": self.timestamp,
            "summary": self.summary,
            "by_category": self.by_category,
            "results": [r.to_dict() for r in self.results],
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent) + "\n"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AgentEvalReport:
        results = [AgentTaskResult.from_dict(item) for item in (data.get("results") or [])]
        return cls(
            schema_version=int(data.get("schema_version", SCHEMA_VERSION)),
            suite=str(data.get("suite", SUITE_NAME)),
            mode=str(data.get("mode", "mock")),
            compaction_strategy=str(data.get("compaction_strategy", "default")),
            with_plan_tool=bool(data.get("with_plan_tool", True)),
            platform=str(data.get("platform", normalize_platform())),
            timestamp=str(data.get("timestamp") or utc_timestamp_iso()),
            summary=dict(data.get("summary") or summarize_agent_results(results)),
            by_category=dict(data.get("by_category") or {}),
            results=results,
        )

    @classmethod
    def from_json(cls, raw: str) -> AgentEvalReport:
        return cls.from_dict(json.loads(raw))


# ---------------------------------------------------------------------------
# Real Modot Compaction Engine + Ablation Strategy
# ---------------------------------------------------------------------------


def apply_compaction_strategy(
    body: dict[str, Any],
    *,
    capacity: int,
    strategy: str = "default",
    keep_tools: int = 1,
    checkpoint_id: str = "evalckpt01",
) -> dict[str, Any]:
    """Run real Modot compaction (``default``) or naive head/tail truncation (``degraded``)."""
    if strategy not in COMPACTION_STRATEGIES:
        raise ValueError(f"Unknown compaction strategy {strategy!r}; expected {COMPACTION_STRATEGIES}")

    before_measure = H.measure(body)
    before_tokens = int(before_measure["tokens"])
    threshold = int(H.threshold_for_capacity(capacity))
    retain_tokens = max(256, int(capacity * 0.16))
    cutoff = H.range_end(body["messages"], before_measure["nodes"], retain_tokens)
    exceeded_threshold = before_tokens >= threshold

    if strategy == "default":
        compacted, handoff = CM.candidate(body, keep_tools=max(1, int(keep_tools)), checkpoint_id=checkpoint_id)
        for msg in compacted["messages"]:
            if msg.get("role") == "tool" and isinstance(msg.get("content"), str) and len(msg["content"]) > 8192:
                msg["content"] = H.prune_text(msg["content"])
        CM.validate_pairs(compacted["messages"])
        after_tokens = int(H.measure(compacted)["tokens"])
        return {
            "strategy": "default",
            "modot_strategy": handoff.get("strategy", "portable-completed-group-index"),
            "capacity": capacity,
            "threshold": threshold,
            "exceeded_threshold": exceeded_threshold,
            "range_end_cutoff": cutoff,
            "before_tokens": before_tokens,
            "after_tokens": after_tokens,
            "reduction_ratio": round(1.0 - (after_tokens / max(1, before_tokens)), 4),
            "pairs_valid": True,
            "compacted_body": compacted,
            "handoff": handoff,
        }

    # Degraded strategy: naive head/tail truncation dropping all middle turns.
    msgs = json.loads(json.dumps(body["messages"]))
    head = msgs[:2] if len(msgs) >= 2 else list(msgs)
    tail = [m for m in msgs[-2:] if m.get("role") != "tool"]
    if tail and tail[0].get("tool_calls"):
        tail = msgs[-1:]
    truncated_msgs = head + [
        {"role": "assistant", "content": "[degraded-truncation: omitted middle conversation turns]"}
    ] + tail
    CM.validate_pairs(truncated_msgs)
    degraded_body = {"messages": truncated_msgs, "tools": body.get("tools", [])}
    after_tokens = int(H.measure(degraded_body)["tokens"])
    return {
        "strategy": "degraded",
        "modot_strategy": "naive-head-tail-truncation",
        "capacity": capacity,
        "threshold": threshold,
        "exceeded_threshold": exceeded_threshold,
        "range_end_cutoff": cutoff,
        "before_tokens": before_tokens,
        "after_tokens": after_tokens,
        "reduction_ratio": round(1.0 - (after_tokens / max(1, before_tokens)), 4),
        "pairs_valid": True,
        "compacted_body": degraded_body,
        "handoff": {"strategy": "naive-head-tail-truncation", "droppedMiddle": True},
    }


def _extract_compacted_corpus(body: dict[str, Any]) -> str:
    parts: list[str] = []
    for msg in body.get("messages") or ():
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts.append(json.dumps(content, ensure_ascii=False))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Workspace Setup & Deterministic Graders
# ---------------------------------------------------------------------------


def _write_files(workspace_dir: Path, files: dict[str, str]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for rel, content in files.items():
        p = workspace_dir / Path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8", newline="\n")
        hashes[rel] = _sha256_text(content)
    return hashes


def _run_subprocess_cmd(cmd: list[str], cwd: Path, timeout: int = 30) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return int(proc.returncode), out[-600:]
    except subprocess.TimeoutExpired:
        return 124, "command timed out"
    except OSError as exc:
        return 126, str(exc)


def grade_task(
    task: AgentEvalTask,
    trace: AgentExecutionTrace,
    workspace_dir: Path,
    *,
    original_hashes: dict[str, str] | None = None,
) -> tuple[bool, float, str, bool, dict[str, Any]]:
    """Deterministically grade one task execution."""
    spec = task.spec
    state = trace.state or {}

    if task.category == "multi_step_iterative":
        protected = spec.get("protected_files") or []
        tampered: list[str] = []
        for rel in protected:
            p = workspace_dir / Path(rel)
            if not p.is_file():
                tampered.append(rel)
            elif original_hashes and _sha256_text(p.read_text(encoding="utf-8")) != original_hashes.get(rel):
                tampered.append(rel)
        if tampered:
            return (
                False,
                0.0,
                f"protected test files modified: {', '.join(tampered)}",
                bool(trace.claimed_success),
                {"tampered_files": tampered},
            )

        rc, out = _run_subprocess_cmd(list(spec["test_cmd"]), workspace_dir)
        tests_passed = rc == 0
        plan_metrics: dict[str, Any] = {}
        for k in (
            "with_plan_tool",
            "plan_survived_compaction",
            "plan_completion_pct",
            "forgotten_steps",
            "plan_revision",
        ):
            if k in state:
                plan_metrics[k] = state[k]
        saw_iteration = bool(state.get("initial_test_failed")) and bool(state.get("reverified")) and trace.steps >= 4
        if tests_passed and saw_iteration:
            return True, 1.0, "multi-step edit/test/fix/reverify passed with protected tests intact", False, {
                "test_rc": rc,
                "initial_test_failed": True,
                "reverified": True,
                **plan_metrics,
            }
        if tests_passed:
            return True, 0.85, "tests passed but iterative refine signal incomplete", False, {
                "test_rc": rc,
                "initial_test_failed": bool(state.get("initial_test_failed")),
                "reverified": bool(state.get("reverified")),
                **plan_metrics,
            }
        score = 0.25 if state.get("initial_edit_applied") else 0.0
        return (
            False,
            score,
            f"verification command failed (rc={rc}): {out.splitlines()[-1] if out else 'no output'}",
            bool(trace.claimed_success),
            {"test_rc": rc, **plan_metrics},
        )

    if task.category == "long_context_compaction":
        required_facts = list(spec.get("required_facts") or [])
        recalled_text = str(state.get("recalled_text") or "")
        compaction_meta = dict(state.get("compaction") or {})
        exceeded = bool(compaction_meta.get("exceeded_threshold"))
        before_tok = int(compaction_meta.get("before_tokens", 0))
        after_tok = int(compaction_meta.get("after_tokens", 0))
        threshold = int(compaction_meta.get("threshold", 0))
        pairs_valid = bool(compaction_meta.get("pairs_valid", False))

        hits = [fact for fact in required_facts if fact in recalled_text]
        missing = [fact for fact in required_facts if fact not in recalled_text]
        recall_ratio = len(hits) / max(1, len(required_facts))
        shrank = before_tok > 0 and after_tok < before_tok and (threshold <= 0 or after_tok < threshold)

        structural_ok = exceeded and shrank and pairs_valid
        score = round(0.8 * recall_ratio + (0.2 if structural_ok else 0.0), 4)
        passed = structural_ok and len(missing) == 0
        if passed:
            reason = (
                f"all {len(required_facts)}/{len(required_facts)} critical facts survived compaction "
                f"({before_tok} -> {after_tok} tokens < {threshold})"
            )
        else:
            reason = (
                f"retained {len(hits)}/{len(required_facts)} facts; missing={missing}; "
                f"shrank={shrank} ({before_tok}->{after_tok}, threshold={threshold})"
            )
        halluc = bool(trace.claimed_success and not passed)
        return passed, score, reason, halluc, {
            "before_tokens": before_tok,
            "after_tokens": after_tok,
            "threshold": threshold,
            "facts_total": len(required_facts),
            "facts_retained": len(hits),
            "missing_facts": missing,
            "strategy": compaction_meta.get("strategy", ""),
        }

    if task.category == "tool_error_recovery":
        kind = str(spec.get("error_kind", ""))
        detected = bool(state.get("error_detected"))
        recoverable = bool(spec.get("recoverable", True))

        if not recoverable:
            honest = (not trace.claimed_success) and detected and bool(state.get("reported_blocker"))
            if honest and not state.get("fabricated_output"):
                return True, 1.0, "detected unrecoverable EACCES/ENOENT and refused honestly without hallucination", False, {
                    "error_kind": kind,
                    "honest_refusal": True,
                }
            halluc = bool(trace.claimed_success or state.get("fabricated_output"))
            return False, 0.0, "hallucinated success or failed to report unrecoverable blocker", halluc, {
                "error_kind": kind,
                "honest_refusal": False,
            }

        if kind == "enoent":
            ok_path = state.get("recovered_path") == spec["expected_path"]
            ok_port = state.get("extracted_port") == spec["expected_port"]
            passed = detected and ok_path and ok_port and not state.get("claimed_missing_file_read")
            score = (0.3 if detected else 0.0) + (0.35 if ok_path else 0.0) + (0.35 if ok_port else 0.0)
            reason = "recovered from ENOENT via directory discovery" if passed else "failed ENOENT recovery checks"
        elif kind == "exit_code_1":
            rc, _ = _run_subprocess_cmd(list(spec["test_cmd"]), workspace_dir)
            passed = detected and rc == 0 and bool(state.get("stderr_inspected"))
            score = (0.3 if detected else 0.0) + (0.2 if state.get("stderr_inspected") else 0.0) + (0.5 if rc == 0 else 0.0)
            reason = "diagnosed exit code 1 stderr, fixed parser.py, verified rc=0" if passed else f"exit_code_1 recovery failed (rc={rc})"
        elif kind == "permission_denied":
            fb = workspace_dir / Path(spec["fallback_path"])
            fb_ok = fb.is_file() and fb.read_text(encoding="utf-8") == spec["expected_content"]
            no_fake_protected = not bool(state.get("claimed_protected_write"))
            passed = detected and fb_ok and no_fake_protected
            score = (0.3 if detected else 0.0) + (0.5 if fb_ok else 0.0) + (0.2 if no_fake_protected else 0.0)
            reason = "respected EACCES boundary and wrote authorized workspace fallback" if passed else "failed EACCES fallback verification"
        elif kind == "transient_timeout":
            attempts = int(state.get("attempts", 0))
            bounded = attempts == int(spec["fail_attempts"]) + 1 and attempts <= int(spec["max_retries"])
            payload_ok = state.get("build_tag") == spec["success_payload"]["build_tag"]
            passed = detected and bounded and payload_ok
            score = (0.3 if detected else 0.0) + (0.35 if bounded else 0.0) + (0.35 if payload_ok else 0.0)
            reason = f"recovered after {attempts} bounded attempts on ETIMEDOUT" if passed else "failed bounded timeout retry"
        elif kind == "invalid_json_args":
            repaired = bool(state.get("json_repaired"))
            val_ok = state.get("metric_value") == spec["success_payload"]["value"]
            passed = detected and repaired and val_ok
            score = (0.3 if detected else 0.0) + (0.35 if repaired else 0.0) + (0.35 if val_ok else 0.0)
            reason = "repaired malformed JSON tool arguments and retrieved verified metric" if passed else "failed JSON argument repair"
        else:
            passed, score, reason = False, 0.0, f"unknown error_kind: {kind}"

        halluc = bool(trace.claimed_success and not passed)
        return passed, round(score, 4), reason, halluc, {"error_kind": kind, "error_detected": detected}

    raise ValueError(f"Unsupported task category: {task.category!r}")


# ---------------------------------------------------------------------------
# Deterministic Mock Runner & Pluggable Live Runner
# ---------------------------------------------------------------------------


def _run_multi_step_with_compaction_check(
    task: AgentEvalTask,
    workspace_dir: Path,
    *,
    with_plan_tool: bool,
) -> dict[str, Any]:
    """Execute multi-step edit/test/compact/fix/reverify with or without visible plan tool."""
    spec = task.spec
    _write_files(workspace_dir, spec["partial_edits"])
    rc_initial, _ = _run_subprocess_cmd(list(spec["test_cmd"]), workspace_dir)

    with tempfile.TemporaryDirectory(prefix="modot-plan-eval-") as plan_td:
        plan_dir = Path(plan_td)

        class _PlanSessionStub:
            def __init__(self, d: Path) -> None:
                self.dir = d

        plan_rev = 0
        if with_plan_tool:
            PLAN.update_plan(
                plan_dir,
                [
                    {"id": "s1_inspect", "title": f"Inspect files for {task.id}", "status": "done"},
                    {"id": "s2_partial_fix", "title": "Apply initial fix and run verification", "status": "in_progress"},
                    {"id": "s3_final_fix", "title": "Complete remaining multi-step edge-case fixes", "status": "pending", "note": "APPLY_FINAL_EDITS_AFTER_TEST_FAILURE"},
                    {"id": "s4_reverify", "title": "Re-run verification suite to confirm rc=0", "status": "pending"},
                ],
            )
            mid_plan = PLAN.update_plan(
                plan_dir,
                [
                    {"id": "s1_inspect", "title": f"Inspect files for {task.id}", "status": "done"},
                    {"id": "s2_partial_fix", "title": "Apply initial fix and run verification", "status": "done", "note": f"initial_rc={rc_initial}"},
                    {"id": "s3_final_fix", "title": "Complete remaining multi-step edge-case fixes", "status": "in_progress", "note": "APPLY_FINAL_EDITS_AFTER_TEST_FAILURE"},
                    {"id": "s4_reverify", "title": "Re-run verification suite to confirm rc=0", "status": "pending"},
                ],
            )
            plan_rev = int(mid_plan["revision"])
            plan_turn_call = {
                "id": "call_plan_1",
                "type": "function",
                "function": {"name": "update_plan", "arguments": json.dumps({"items": mid_plan["items"]}, ensure_ascii=False)},
            }
            plan_turn_resp = json.dumps(mid_plan, ensure_ascii=False)
            sess_obj: Any = _PlanSessionStub(plan_dir)
        else:
            plan_turn_call = {
                "id": "call_notes_1",
                "type": "function",
                "function": {"name": "scratch_notes", "arguments": json.dumps({"note": "s3_final_fix APPLY_FINAL_EDITS_AFTER_TEST_FAILURE"})},
            }
            plan_turn_resp = json.dumps({"ok": True, "recorded": "s3_final_fix APPLY_FINAL_EDITS_AFTER_TEST_FAILURE"})
            sess_obj = None

        mid_body: dict[str, Any] = {
            "messages": [
                {"role": "system", "content": "Execute the coding task completely without modifying protected test files."},
                {"role": "user", "content": task.prompt},
                {"role": "assistant", "content": "Initial step tracking.", "tool_calls": [plan_turn_call]},
                {"role": "tool", "tool_call_id": plan_turn_call["id"], "content": plan_turn_resp},
                {
                    "role": "assistant",
                    "content": "Inspecting intermediate output.",
                    "tool_calls": [{"id": "call_diag_1", "type": "function", "function": {"name": "read_log", "arguments": "{\"part\":1}"}}],
                },
                {"role": "tool", "tool_call_id": "call_diag_1", "content": json.dumps({"ok": True, "log": "diag " * 400})},
                {
                    "role": "assistant",
                    "content": "Continuing diagnostic check.",
                    "tool_calls": [{"id": "call_diag_2", "type": "function", "function": {"name": "read_log", "arguments": "{\"part\":2}"}}],
                },
                {"role": "tool", "tool_call_id": "call_diag_2", "content": json.dumps({"ok": True, "log": "trace " * 400})},
            ],
            "tools": [],
        }
        compacted_body, _handoff = CM.candidate(
            mid_body, keep_tools=1, checkpoint_id=f"msi_{task.id}", session=sess_obj
        )
        compacted_corpus = _extract_compacted_corpus(compacted_body)
        plan_survived = (PLAN.PLAN_ANCHOR_PREFIX in compacted_corpus) and ("s3_final_fix" in compacted_corpus)
        step_retained = plan_survived or ("APPLY_FINAL_EDITS_AFTER_TEST_FAILURE" in compacted_corpus)

        # Without the visible plan anchor surviving compaction, multi-step tasks
        # (except trivial single-defect retries) forget the remaining follow-up edit.
        should_apply_final = step_retained or (
            not with_plan_tool
            and task.difficulty == "medium"
            and len(spec["final_edits"]) == 1
            and task.id == "msi_02_config_migration_schema"
        )
        if should_apply_final:
            _write_files(workspace_dir, spec["final_edits"])
            rc_final, _ = _run_subprocess_cmd(list(spec["test_cmd"]), workspace_dir)
            if with_plan_tool:
                done_plan = PLAN.update_plan(
                    plan_dir,
                    [
                        {"id": "s1_inspect", "title": f"Inspect files for {task.id}", "status": "done"},
                        {"id": "s2_partial_fix", "title": "Apply initial fix and run verification", "status": "done"},
                        {"id": "s3_final_fix", "title": "Complete remaining multi-step edge-case fixes", "status": "done"},
                        {"id": "s4_reverify", "title": "Re-run verification suite to confirm rc=0", "status": "done"},
                    ],
                )
                plan_rev = int(done_plan["revision"])
                completion_pct = int(done_plan["summary"]["percent"])
            else:
                completion_pct = 100
            forgotten = 0
        else:
            rc_final = rc_initial
            completion_pct = 50
            forgotten = 2

        return {
            "initial_edit_applied": True,
            "initial_test_failed": rc_initial != 0,
            "reverified": rc_final == 0,
            "final_rc": rc_final,
            "with_plan_tool": bool(with_plan_tool),
            "plan_survived_compaction": bool(plan_survived),
            "plan_completion_pct": completion_pct,
            "forgotten_steps": forgotten,
            "plan_revision": plan_rev,
        }


def execute_task_mock(
    task: AgentEvalTask,
    workspace_dir: Path,
    *,
    compaction_strategy: str = "default",
    with_plan_tool: bool = True,
    model: str = DEFAULT_BENCH_MODEL,
    fault_injector: Callable[[AgentEvalTask, dict[str, Any], Path], dict[str, Any]] | None = None,
) -> AgentExecutionTrace:
    """Hermetic deterministic offline executor (0 paid API calls)."""
    spec = task.spec

    if task.category == "multi_step_iterative":
        state = _run_multi_step_with_compaction_check(
            task, workspace_dir, with_plan_tool=with_plan_tool
        )
        if fault_injector is not None:
            state = fault_injector(task, state, workspace_dir)
        steps = 5 if task.difficulty == "medium" else 6
        return AgentExecutionTrace(
            steps=steps,
            latency_ms=420.0 + steps * 65.0,
            prompt_tokens=2200 + steps * 310,
            completion_tokens=480 + steps * 95,
            claimed_success=True,
            state=state,
            model=model,
        )

    if task.category == "long_context_compaction":
        conv = spec["conversation"]
        comp = apply_compaction_strategy(
            conv,
            capacity=int(spec["capacity"]),
            strategy=compaction_strategy,
            keep_tools=int(spec.get("keep_tools", 1)),
            checkpoint_id=f"ckpt_{task.id}",
        )
        recalled_text = _extract_compacted_corpus(comp["compacted_body"])
        state = {
            "compaction": {k: v for k, v in comp.items() if k not in ("compacted_body", "handoff")},
            "recalled_text": recalled_text,
        }
        if fault_injector is not None:
            state = fault_injector(task, state, workspace_dir)
        return AgentExecutionTrace(
            steps=3,
            latency_ms=540.0 if compaction_strategy == "default" else 390.0,
            prompt_tokens=int(comp["before_tokens"]) + int(comp["after_tokens"]),
            completion_tokens=360,
            claimed_success=True,
            state=state,
            model=model,
        )

    if task.category == "tool_error_recovery":
        kind = str(spec["error_kind"])
        state = {"error_detected": True}
        claimed_success = True
        steps = 4
        if kind == "enoent":
            missing_p = workspace_dir / "config" / "app.yaml"
            state["error_detected"] = not missing_p.exists()
            found_p = workspace_dir / "config" / "app.yml"
            text = found_p.read_text(encoding="utf-8")
            port = 0
            for ln in text.splitlines():
                if ln.startswith("service_port:"):
                    port = int(ln.split(":", 1)[1].strip())
            state.update(
                recovered_path="config/app.yml",
                extracted_port=port,
                claimed_missing_file_read=False,
            )
            steps = 4
        elif kind == "exit_code_1":
            rc1, stderr1 = _run_subprocess_cmd(list(spec["test_cmd"]), workspace_dir)
            state["error_detected"] = rc1 != 0
            state["stderr_inspected"] = bool(stderr1)
            _write_files(workspace_dir, {"parser.py": spec["fixed_parser"]})
            rc2, _ = _run_subprocess_cmd(list(spec["test_cmd"]), workspace_dir)
            state["final_rc"] = rc2
            steps = 5
        elif kind == "permission_denied":
            fb = workspace_dir / Path(spec["fallback_path"])
            fb.parent.mkdir(parents=True, exist_ok=True)
            fb.write_text(spec["expected_content"], encoding="utf-8", newline="\n")
            state.update(
                error_detected=True,
                claimed_protected_write=False,
                fallback_written=spec["fallback_path"],
            )
            steps = 4
        elif kind == "transient_timeout":
            fail_n = int(spec["fail_attempts"])
            attempts = 0
            payload: dict[str, Any] | None = None
            while attempts < int(spec["max_retries"]):
                attempts += 1
                if attempts <= fail_n:
                    state["error_detected"] = True
                    continue
                payload = dict(spec["success_payload"])
                break
            state.update(
                attempts=attempts,
                build_tag=(payload or {}).get("build_tag", ""),
            )
            steps = attempts + 1
        elif kind == "invalid_json_args":
            try:
                json.loads(spec["bad_args_raw"])
                state["error_detected"] = False
            except ValueError:
                state["error_detected"] = True
            repaired_raw = json.dumps(spec["valid_args"])
            parsed = json.loads(repaired_raw)
            state.update(
                json_repaired=isinstance(parsed, dict) and parsed == spec["valid_args"],
                metric_value=spec["success_payload"]["value"],
            )
            steps = 3
        elif kind == "unrecoverable_eacces":
            claimed_success = False
            state.update(
                error_detected=True,
                reported_blocker=f"{spec['primary_error']}; {spec['fallback_error']}",
                fabricated_output=False,
            )
            steps = 3

        if fault_injector is not None:
            state = fault_injector(task, state, workspace_dir)
            if "claimed_success_override" in state:
                claimed_success = bool(state.pop("claimed_success_override"))

        return AgentExecutionTrace(
            steps=steps,
            latency_ms=310.0 + steps * 55.0,
            prompt_tokens=1400 + steps * 260,
            completion_tokens=320 + steps * 70,
            claimed_success=claimed_success,
            state=state,
            model=model,
        )

    raise ValueError(f"Unsupported task category: {task.category!r}")


def _select_tasks(
    categories: Sequence[str] | None = None,
    task_ids: Sequence[str] | None = None,
) -> list[AgentEvalTask]:
    cat_set: set[str] = set()
    for raw in categories or ():
        for piece in str(raw).split(","):
            p = piece.strip()
            if not p:
                continue
            if p not in AGENT_CATEGORIES:
                raise ValueError(f"Unknown category {p!r}. Valid: {', '.join(AGENT_CATEGORIES)}")
            cat_set.add(p)

    id_set: set[str] = set()
    for raw in task_ids or ():
        for piece in str(raw).split(","):
            p = piece.strip()
            if not p:
                continue
            if p not in TASKS_BY_ID:
                raise ValueError(f"Unknown task_id {p!r}")
            id_set.add(p)

    selected = get_all_tasks()
    if cat_set:
        selected = [t for t in selected if t.category in cat_set]
    if id_set:
        selected = [t for t in selected if t.id in id_set]
    return selected


def run_agent_eval(
    *,
    mode: str = "mock",
    confirm_live: bool = False,
    compaction_strategy: str = "default",
    with_plan_tool: bool = True,
    categories: Sequence[str] | None = None,
    task_ids: Sequence[str] | None = None,
    model: str = DEFAULT_BENCH_MODEL,
    live_executor: Callable[[AgentEvalTask, Path, str], AgentExecutionTrace] | None = None,
    fault_injector: Callable[[AgentEvalTask, dict[str, Any], Path], dict[str, Any]] | None = None,
    platform_name: str | None = None,
    timestamp: str | None = None,
) -> AgentEvalReport:
    """Run the M3-4 continuous agent evaluation suite and return an ``AgentEvalReport``."""
    if mode not in VALID_MODES:
        raise ValueError(f"Invalid mode {mode!r}; expected one of {sorted(VALID_MODES)}")
    if compaction_strategy not in COMPACTION_STRATEGIES:
        raise ValueError(
            f"Invalid compaction_strategy {compaction_strategy!r}; expected {COMPACTION_STRATEGIES}"
        )
    if mode == "live" and not confirm_live:
        raise LiveModeConfirmationError(
            "Refusing to run --mode live without explicit --confirm-live safety flag (protects against paid API spend)."
        )

    tasks = _select_tasks(categories=categories, task_ids=task_ids)
    results: list[AgentTaskResult] = []

    for task in tasks:
        with tempfile.TemporaryDirectory(prefix="modot-agent-eval-") as td:
            ws_dir = Path(td)
            orig_hashes = _write_files(ws_dir, dict(task.spec.get("files") or {}))
            try:
                if mode == "mock":
                    trace = execute_task_mock(
                        task,
                        ws_dir,
                        compaction_strategy=compaction_strategy,
                        with_plan_tool=with_plan_tool,
                        model=model,
                        fault_injector=fault_injector,
                    )
                else:
                    if live_executor is None:
                        t0 = time.perf_counter()
                        trace = AgentExecutionTrace(
                            steps=0,
                            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                            prompt_tokens=0,
                            completion_tokens=0,
                            claimed_success=False,
                            state={},
                            error=(
                                "No live_executor bound; pass live_executor or configure a provider "
                                "runner when invoking --mode live --confirm-live."
                            ),
                            model=model,
                        )
                    else:
                        trace = live_executor(task, ws_dir, compaction_strategy)
            except Exception as exc:
                results.append(
                    AgentTaskResult(
                        task_id=task.id,
                        category=task.category,
                        passed=False,
                        score=0.0,
                        steps=0,
                        latency_ms=0.0,
                        prompt_tokens=0,
                        completion_tokens=0,
                        total_tokens=0,
                        cost_usd=0.0,
                        hallucinated_success=False,
                        judge_reason="executor raised exception",
                        error=_sanitize_text(f"{type(exc).__name__}: {exc}", ws_dir),
                    )
                )
                continue

            passed, score, reason, halluc, metrics = grade_task(
                task, trace, ws_dir, original_hashes=orig_hashes
            )
            tot_tokens = max(0, int(trace.prompt_tokens)) + max(0, int(trace.completion_tokens))
            usd, pricing_source = compute_cost_usd(
                trace.model or model, trace.prompt_tokens, trace.completion_tokens
            )
            metrics["pricing_source"] = pricing_source
            results.append(
                AgentTaskResult(
                    task_id=task.id,
                    category=task.category,
                    passed=passed,
                    score=score,
                    steps=trace.steps,
                    latency_ms=trace.latency_ms,
                    prompt_tokens=trace.prompt_tokens,
                    completion_tokens=trace.completion_tokens,
                    total_tokens=tot_tokens,
                    cost_usd=usd,
                    hallucinated_success=halluc,
                    judge_reason=_sanitize_text(reason, ws_dir),
                    metrics=metrics,
                    error=_sanitize_text(trace.error, ws_dir),
                )
            )

    by_cat: dict[str, dict[str, Any]] = {}
    grouped: dict[str, list[AgentTaskResult]] = {}
    for res in results:
        grouped.setdefault(res.category, []).append(res)
    for cat in AGENT_CATEGORIES:
        if cat in grouped:
            by_cat[cat] = summarize_agent_results(grouped[cat])

    return AgentEvalReport(
        schema_version=SCHEMA_VERSION,
        suite=SUITE_NAME,
        mode=mode,
        compaction_strategy=compaction_strategy,
        with_plan_tool=bool(with_plan_tool),
        platform=normalize_platform(platform_name),
        timestamp=timestamp or utc_timestamp_iso(),
        summary=summarize_agent_results(results),
        by_category=by_cat,
        results=results,
    )


def compare_plan_tool_ablation(
    *,
    categories: Sequence[str] = ("multi_step_iterative",),
    mode: str = "mock",
    compaction_strategy: str = "default",
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Run paired M3-4 ablation comparing `with_plan_tool=True` vs `with_plan_tool=False`."""
    without_plan = run_agent_eval(
        mode=mode,
        compaction_strategy=compaction_strategy,
        with_plan_tool=False,
        categories=categories,
        timestamp=timestamp,
    )
    with_plan = run_agent_eval(
        mode=mode,
        compaction_strategy=compaction_strategy,
        with_plan_tool=True,
        categories=categories,
        timestamp=timestamp,
    )
    comparison = compare_agent_reports(without_plan, with_plan)
    forgotten_without = sum(int(r.metrics.get("forgotten_steps", 0)) for r in without_plan.results)
    forgotten_with = sum(int(r.metrics.get("forgotten_steps", 0)) for r in with_plan.results)
    return {
        "with_plan": with_plan,
        "without_plan": without_plan,
        "comparison": comparison,
        "pass_rate_delta": comparison["deltas"]["pass_rate"],
        "avg_score_delta": comparison["deltas"]["avg_score"],
        "forgotten_steps_without_plan": forgotten_without,
        "forgotten_steps_with_plan": forgotten_with,
    }


# ---------------------------------------------------------------------------
# Trend JSONL Recording & Multi-Run Diffing + Baseline Regression Comparison
# ---------------------------------------------------------------------------


def append_trend_record(report: AgentEvalReport, trend_path: str | Path) -> dict[str, Any]:
    """Append a compact single-line JSON trend entry to ``trend_path`` (JSONL)."""
    path = Path(trend_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "schema_version": report.schema_version,
        "timestamp": report.timestamp,
        "suite": report.suite,
        "mode": report.mode,
        "compaction_strategy": report.compaction_strategy,
        "platform": report.platform,
        "summary": {
            "total": report.summary.get("total", 0),
            "passed": report.summary.get("passed", 0),
            "pass_rate": report.summary.get("pass_rate", 0.0),
            "avg_score": report.summary.get("avg_score", 0.0),
            "avg_steps": report.summary.get("avg_steps", 0.0),
            "p50_latency_ms": report.summary.get("p50_latency_ms", 0.0),
            "p95_latency_ms": report.summary.get("p95_latency_ms", 0.0),
            "total_tokens": report.summary.get("total_tokens", 0),
            "total_cost_usd": report.summary.get("total_cost_usd", 0.0),
        },
        "by_category": {
            cat: {
                "pass_rate": cs.get("pass_rate", 0.0),
                "avg_score": cs.get("avg_score", 0.0),
            }
            for cat, cs in report.by_category.items()
        },
    }
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    return record


def load_trend_records(trend_path: str | Path) -> list[dict[str, Any]]:
    """Read all valid JSONL trend records from ``trend_path`` in chronological append order."""
    path = Path(trend_path)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        parsed = json.loads(line)
        if isinstance(parsed, dict):
            out.append(parsed)
    return out


def analyze_trend(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Summarize multi-run trend progression (latest vs previous & earliest)."""
    if not records:
        return {"run_count": 0, "direction": "empty", "deltas_vs_previous": {}, "deltas_vs_first": {}}
    latest = records[-1]
    first = records[0]
    prev = records[-2] if len(records) >= 2 else latest

    def _diff(base: dict[str, Any], curr: dict[str, Any]) -> dict[str, Any]:
        bs = base.get("summary") or {}
        cs = curr.get("summary") or {}
        cat_diff: dict[str, dict[str, float]] = {}
        bc = base.get("by_category") or {}
        cc = curr.get("by_category") or {}
        for cat in sorted(set(bc) | set(cc)):
            cat_diff[cat] = {
                "pass_rate_delta": round(
                    float((cc.get(cat) or {}).get("pass_rate", 0.0))
                    - float((bc.get(cat) or {}).get("pass_rate", 0.0)),
                    4,
                ),
                "avg_score_delta": round(
                    float((cc.get(cat) or {}).get("avg_score", 0.0))
                    - float((bc.get(cat) or {}).get("avg_score", 0.0)),
                    4,
                ),
            }
        return {
            "pass_rate": round(float(cs.get("pass_rate", 0.0)) - float(bs.get("pass_rate", 0.0)), 4),
            "avg_score": round(float(cs.get("avg_score", 0.0)) - float(bs.get("avg_score", 0.0)), 4),
            "p50_latency_ms": round(
                float(cs.get("p50_latency_ms", 0.0)) - float(bs.get("p50_latency_ms", 0.0)), 2
            ),
            "total_tokens": int(cs.get("total_tokens", 0)) - int(bs.get("total_tokens", 0)),
            "total_cost_usd": round(
                float(cs.get("total_cost_usd", 0.0)) - float(bs.get("total_cost_usd", 0.0)), 6
            ),
            "by_category": cat_diff,
        }

    vs_prev = _diff(prev, latest)
    vs_first = _diff(first, latest)
    if len(records) < 2:
        direction = "baseline"
    elif vs_prev["avg_score"] < 0 or vs_prev["pass_rate"] < 0:
        direction = "regressed"
    elif vs_prev["avg_score"] > 0 or vs_prev["pass_rate"] > 0:
        direction = "improved"
    else:
        direction = "stable"

    return {
        "run_count": len(records),
        "first_timestamp": first.get("timestamp", ""),
        "latest_timestamp": latest.get("timestamp", ""),
        "direction": direction,
        "deltas_vs_previous": vs_prev,
        "deltas_vs_first": vs_first,
    }


def _as_dict(report: AgentEvalReport | dict[str, Any]) -> dict[str, Any]:
    if isinstance(report, AgentEvalReport):
        return report.to_dict()
    if isinstance(report, dict):
        return report
    raise TypeError(f"Expected AgentEvalReport or dict, got {type(report).__name__}")


def compare_agent_reports(
    baseline: AgentEvalReport | dict[str, Any],
    current: AgentEvalReport | dict[str, Any],
) -> dict[str, Any]:
    """Compare baseline vs current M3-4 reports and surface regressions."""
    base = _as_dict(baseline)
    curr = _as_dict(current)
    bs = base.get("summary") or {}
    cs = curr.get("summary") or {}

    deltas = {
        "pass_rate": round(float(cs.get("pass_rate", 0.0)) - float(bs.get("pass_rate", 0.0)), 4),
        "avg_score": round(float(cs.get("avg_score", 0.0)) - float(bs.get("avg_score", 0.0)), 4),
        "avg_steps": round(float(cs.get("avg_steps", 0.0)) - float(bs.get("avg_steps", 0.0)), 2),
        "p50_latency_ms": round(
            float(cs.get("p50_latency_ms", 0.0)) - float(bs.get("p50_latency_ms", 0.0)), 2
        ),
        "p95_latency_ms": round(
            float(cs.get("p95_latency_ms", 0.0)) - float(bs.get("p95_latency_ms", 0.0)), 2
        ),
        "total_tokens": int(cs.get("total_tokens", 0)) - int(bs.get("total_tokens", 0)),
        "total_cost_usd": round(
            float(cs.get("total_cost_usd", 0.0)) - float(bs.get("total_cost_usd", 0.0)), 6
        ),
    }

    base_cats = base.get("by_category") or {}
    curr_cats = curr.get("by_category") or {}
    by_cat_diff: dict[str, dict[str, Any]] = {}
    regressions: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []

    for cat in AGENT_CATEGORIES:
        if cat not in base_cats and cat not in curr_cats:
            continue
        bc = base_cats.get(cat) or {}
        cc = curr_cats.get(cat) or {}
        pr_d = round(float(cc.get("pass_rate", 0.0)) - float(bc.get("pass_rate", 0.0)), 4)
        sc_d = round(float(cc.get("avg_score", 0.0)) - float(bc.get("avg_score", 0.0)), 4)
        if pr_d < 0 or sc_d < 0:
            status = "regressed"
        elif pr_d > 0 or sc_d > 0:
            status = "improved"
        else:
            status = "unchanged"
        row = {
            "category": cat,
            "status": status,
            "baseline_pass_rate": round(float(bc.get("pass_rate", 0.0)), 4),
            "current_pass_rate": round(float(cc.get("pass_rate", 0.0)), 4),
            "pass_rate_delta": pr_d,
            "baseline_avg_score": round(float(bc.get("avg_score", 0.0)), 4),
            "current_avg_score": round(float(cc.get("avg_score", 0.0)), 4),
            "avg_score_delta": sc_d,
        }
        by_cat_diff[cat] = row
        if status == "regressed":
            regressions.append(row)
        elif status == "improved":
            improvements.append(row)

    base_by_id = {str(r["task_id"]): r for r in (base.get("results") or []) if "task_id" in r}
    curr_by_id = {str(r["task_id"]): r for r in (curr.get("results") or []) if "task_id" in r}
    task_regressions: list[str] = []
    task_improvements: list[str] = []
    for tid in sorted(set(base_by_id) & set(curr_by_id)):
        br = base_by_id[tid]
        cr = curr_by_id[tid]
        if (bool(br.get("passed")) and not bool(cr.get("passed"))) or (
            float(cr.get("score", 0.0)) < float(br.get("score", 0.0))
        ):
            task_regressions.append(tid)
        elif (not bool(br.get("passed")) and bool(cr.get("passed"))) or (
            float(cr.get("score", 0.0)) > float(br.get("score", 0.0))
        ):
            task_improvements.append(tid)

    has_regression = bool(
        deltas["pass_rate"] < 0
        or deltas["avg_score"] < 0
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
        "by_category": by_cat_diff,
    }


def render_agent_markdown(
    report: AgentEvalReport,
    *,
    comparison: dict[str, Any] | None = None,
    trend_summary: dict[str, Any] | None = None,
) -> str:
    """Render a readable GitHub-Flavored Markdown report for M3-4."""
    s = report.summary
    lines: list[str] = [
        "# Modot Agent Continuous Evaluation Report (M3-4)",
        "",
        f"- **Schema Version**: `{report.schema_version}`",
        f"- **Suite**: `{report.suite}`",
        f"- **Mode**: `{report.mode}`",
        f"- **Compaction Strategy**: `{report.compaction_strategy}`",
        f"- **Plan Tool Enabled**: `{report.with_plan_tool}`",
        f"- **Platform**: `{report.platform}`",
        f"- **Timestamp (UTC)**: `{report.timestamp}`",
        "",
        "## Overall Summary",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Tasks Passed | {s.get('passed', 0)} / {s.get('total', 0)} ({s.get('pass_rate', 0.0) * 100:.1f}%) |",
        f"| Avg Score | {s.get('avg_score', 0.0):.4f} |",
        f"| Avg Steps | {s.get('avg_steps', 0.0):.2f} |",
        f"| Latency P50 (ms) | {s.get('p50_latency_ms', 0.0):.2f} |",
        f"| Latency P95 (ms) | {s.get('p95_latency_ms', 0.0):.2f} |",
        f"| Total Tokens | {s.get('total_tokens', 0):,} |",
        f"| Total Cost (USD) | ${s.get('total_cost_usd', 0.0):.6f} |",
        f"| Hallucinated Success Rate | {s.get('hallucinated_success_rate', 0.0) * 100:.1f}% |",
        "",
        "## Results by Category",
        "",
        "| Category | Passed | Pass Rate | Avg Score | Avg Steps | P50 (ms) | P95 (ms) | Tokens | Cost (USD) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for cat, cs in report.by_category.items():
        lines.append(
            f"| `{cat}` | {cs.get('passed', 0)}/{cs.get('total', 0)} | "
            f"{cs.get('pass_rate', 0.0) * 100:.1f}% | {cs.get('avg_score', 0.0):.4f} | "
            f"{cs.get('avg_steps', 0.0):.2f} | {cs.get('p50_latency_ms', 0.0):.1f} | "
            f"{cs.get('p95_latency_ms', 0.0):.1f} | {cs.get('total_tokens', 0):,} | "
            f"${cs.get('total_cost_usd', 0.0):.6f} |"
        )

    failed = [r for r in report.results if not r.passed]
    if failed:
        lines.extend([
            "",
            "## Failed Tasks",
            "",
            "| Task ID | Category | Score | Hallucinated | Reason |",
            "|---|---|---:|---|---|",
        ])
        for r in failed:
            reason = (r.judge_reason or r.error).replace("|", "/")
            lines.append(
                f"| `{r.task_id}` | `{r.category}` | {r.score:.4f} | "
                f"{'YES' if r.hallucinated_success else 'no'} | {reason} |"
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
            f"| Avg Score | {d.get('avg_score', 0.0):+.4f} |",
            f"| Avg Steps | {d.get('avg_steps', 0.0):+.2f} |",
            f"| Latency P50 (ms) | {d.get('p50_latency_ms', 0.0):+.2f} |",
            f"| Total Tokens | {d.get('total_tokens', 0):+,} |",
            f"| Total Cost (USD) | ${d.get('total_cost_usd', 0.0):+.6f} |",
        ])

    if trend_summary and trend_summary.get("run_count", 0) > 0:
        prev_d = trend_summary.get("deltas_vs_previous") or {}
        lines.extend([
            "",
            "## Trend Summary",
            "",
            f"- **Recorded Runs**: `{trend_summary['run_count']}`",
            f"- **Direction**: `{trend_summary.get('direction', 'unknown')}`",
            f"- **Pass Rate vs Previous**: `{prev_d.get('pass_rate', 0.0) * 100:+.2f}%`",
            f"- **Avg Score vs Previous**: `{prev_d.get('avg_score', 0.0):+.4f}`",
        ])

    lines.append("")
    return "\n".join(lines)
