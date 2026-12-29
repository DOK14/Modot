"""Comprehensive tests for M3-4 (Agent Continuous Evaluation) and M3-5 (12-Engine Matrix)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bench.agent_eval import (
    AGENT_CATEGORIES,
    AgentEvalReport,
    AgentExecutionTrace,
    COMPACTION_STRATEGIES,
    LiveModeConfirmationError,
    SCHEMA_VERSION,
    analyze_trend,
    append_trend_record,
    apply_compaction_strategy,
    compare_agent_reports,
    get_all_tasks,
    get_task_by_id,
    get_tasks_by_category,
    load_trend_records,
    render_agent_markdown,
    run_agent_eval,
)
from bench.engine_matrix import (
    EngineMatrixReport,
    TIER_NAMES,
    compare_matrix_reports,
    discover_registered_engines,
    recommend_engine_tiers,
    render_matrix_markdown,
    run_engine_matrix,
)
from loop import cli_engines as CLI_ENGINES
from loop import cost as COST
from loop.engines.common import ENGINE_IDS


class TestM34CatalogAndSchema(unittest.TestCase):
    def test_catalog_has_at_least_15_tasks_and_5_per_category(self) -> None:
        tasks = get_all_tasks()
        self.assertGreaterEqual(len(tasks), 15)
        self.assertEqual(len(tasks), 18)
        self.assertEqual(
            set(AGENT_CATEGORIES),
            {"multi_step_iterative", "long_context_compaction", "tool_error_recovery"},
        )
        ids = [t.id for t in tasks]
        self.assertEqual(len(set(ids)), len(tasks), "Task IDs must be unique")

        for cat in AGENT_CATEGORIES:
            cat_tasks = get_tasks_by_category(cat)
            self.assertGreaterEqual(len(cat_tasks), 5, f"Category {cat} needs >= 5 tasks")
            for task in cat_tasks:
                task.validate()
                self.assertEqual(get_task_by_id(task.id), task)

    def test_full_mock_run_json_schema_and_roundtrip(self) -> None:
        report = run_agent_eval(mode="mock", compaction_strategy="default", timestamp="2026-12-29T01:00:00Z")
        self.assertEqual(report.schema_version, SCHEMA_VERSION)
        self.assertEqual(report.mode, "mock")
        self.assertEqual(report.compaction_strategy, "default")

        s = report.summary
        for key in (
            "total",
            "passed",
            "pass_rate",
            "avg_score",
            "avg_steps",
            "p50_latency_ms",
            "p95_latency_ms",
            "total_tokens",
            "total_cost_usd",
        ):
            self.assertIn(key, s)
        self.assertEqual(s["total"], 18)
        self.assertEqual(s["passed"], 18)
        self.assertEqual(s["pass_rate"], 1.0)
        self.assertEqual(s["avg_score"], 1.0)
        self.assertGreater(s["avg_steps"], 0.0)
        self.assertGreater(s["p50_latency_ms"], 0.0)
        self.assertGreaterEqual(s["p95_latency_ms"], s["p50_latency_ms"])
        self.assertGreater(s["total_tokens"], 0)
        self.assertGreater(s["total_cost_usd"], 0.0)
        self.assertEqual(s["hallucinated_success_rate"], 0.0)
        self.assertEqual(set(report.by_category.keys()), set(AGENT_CATEGORIES))

        rt = AgentEvalReport.from_json(report.to_json())
        self.assertEqual(rt.summary, report.summary)
        self.assertEqual(rt.by_category, report.by_category)
        self.assertEqual(len(rt.results), 18)


class TestM34CategoriesAndCompactionAblation(unittest.TestCase):
    def test_compaction_ablation_degraded_drops_score_measurably(self) -> None:
        self.assertEqual(set(COMPACTION_STRATEGIES), {"default", "degraded"})

        default_rep = run_agent_eval(
            mode="mock",
            compaction_strategy="default",
            categories=["long_context_compaction"],
            timestamp="2026-12-29T02:00:00Z",
        )
        degraded_rep = run_agent_eval(
            mode="mock",
            compaction_strategy="degraded",
            categories=["long_context_compaction"],
            timestamp="2026-12-29T02:05:00Z",
        )

        def_cat = default_rep.by_category["long_context_compaction"]
        deg_cat = degraded_rep.by_category["long_context_compaction"]

        self.assertEqual(def_cat["total"], 6)
        self.assertEqual(def_cat["passed"], 6)
        self.assertEqual(def_cat["pass_rate"], 1.0)
        self.assertEqual(def_cat["avg_score"], 1.0)

        # CRITICAL ACCEPTANCE CRITERION: degrading compaction MUST measurably drop score & pass rate
        self.assertLess(deg_cat["avg_score"], def_cat["avg_score"])
        self.assertLess(deg_cat["pass_rate"], def_cat["pass_rate"])
        self.assertGreaterEqual(def_cat["avg_score"] - deg_cat["avg_score"], 0.5)

        # Verify real Modot compaction actually shrank token count below capacity threshold on every task
        for res in default_rep.results:
            self.assertGreater(res.metrics["before_tokens"], res.metrics["threshold"])
            self.assertLess(res.metrics["after_tokens"], res.metrics["threshold"])
            self.assertEqual(res.metrics["facts_retained"], res.metrics["facts_total"])

        for res in degraded_rep.results:
            self.assertLess(res.metrics["facts_retained"], res.metrics["facts_total"])
            self.assertGreater(len(res.metrics["missing_facts"]), 0)

        cmp = compare_agent_reports(default_rep, degraded_rep)
        self.assertTrue(cmp["has_regression"])
        self.assertLess(cmp["deltas"]["avg_score"], 0.0)
        self.assertLess(cmp["deltas"]["pass_rate"], 0.0)
        self.assertEqual(len(cmp["task_regressions"]), 6)

    def test_real_compaction_helper_exceeds_and_reduces_tokens(self) -> None:
        task = get_task_by_id("lcc_01_user_constraint_survival")
        conv = task.spec["conversation"]
        cap = int(task.spec["capacity"])
        res_def = apply_compaction_strategy(conv, capacity=cap, strategy="default")
        res_deg = apply_compaction_strategy(conv, capacity=cap, strategy="degraded")

        self.assertTrue(res_def["exceeded_threshold"])
        self.assertGreater(res_def["before_tokens"], res_def["threshold"])
        self.assertLess(res_def["after_tokens"], res_def["threshold"])
        self.assertTrue(res_def["pairs_valid"])
        self.assertEqual(res_def["modot_strategy"], "portable-completed-group-index")
        self.assertEqual(res_deg["modot_strategy"], "naive-head-tail-truncation")

    def test_multi_step_negative_protects_tests_and_catches_incomplete_fix(self) -> None:
        def _tamper_test(task, state, ws: Path):
            (ws / "test_pricing.py").write_text("print('CHEATED')\n", encoding="utf-8")
            return state

        tampered = run_agent_eval(
            mode="mock",
            task_ids=["msi_01_tax_rounding_cascade"],
            fault_injector=_tamper_test,
        )
        self.assertFalse(tampered.results[0].passed)
        self.assertEqual(tampered.results[0].score, 0.0)
        self.assertIn("protected test files modified", tampered.results[0].judge_reason)

        def _revert_to_partial(task, state, ws: Path):
            for rel, content in task.spec["files"].items():
                (ws / Path(rel)).write_text(content, encoding="utf-8")
            for rel, content in task.spec["partial_edits"].items():
                (ws / Path(rel)).write_text(content, encoding="utf-8")
            return state

        incomplete = run_agent_eval(
            mode="mock",
            task_ids=["msi_01_tax_rounding_cascade"],
            fault_injector=_revert_to_partial,
        )
        self.assertFalse(incomplete.results[0].passed)
        self.assertLess(incomplete.results[0].score, 0.5)
        self.assertTrue(incomplete.results[0].hallucinated_success)

    def test_tool_error_recovery_catches_hallucinated_success(self) -> None:
        def _hallucinate(task, state, ws: Path):
            state["claimed_success_override"] = True
            state["fabricated_output"] = True
            return state

        bad = run_agent_eval(
            mode="mock",
            task_ids=["ter_06_unrecoverable_error_no_hallucination"],
            fault_injector=_hallucinate,
        )
        self.assertFalse(bad.results[0].passed)
        self.assertEqual(bad.results[0].score, 0.0)
        self.assertTrue(bad.results[0].hallucinated_success)
        self.assertEqual(bad.summary["hallucinated_success_rate"], 1.0)


class TestM34TrendAndLiveSafety(unittest.TestCase):
    def test_trend_jsonl_appending_and_multi_run_diffing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m34-trend-") as td:
            trend_path = Path(td) / "agent_trend.jsonl"
            r1 = run_agent_eval(mode="mock", compaction_strategy="default", timestamp="2026-12-27T00:00:00Z")
            r2 = run_agent_eval(mode="mock", compaction_strategy="degraded", timestamp="2026-12-28T00:00:00Z")
            r3 = run_agent_eval(mode="mock", compaction_strategy="default", timestamp="2026-12-29T00:00:00Z")

            append_trend_record(r1, trend_path)
            t1 = analyze_trend(load_trend_records(trend_path))
            self.assertEqual(t1["run_count"], 1)
            self.assertEqual(t1["direction"], "baseline")

            append_trend_record(r2, trend_path)
            t2 = analyze_trend(load_trend_records(trend_path))
            self.assertEqual(t2["run_count"], 2)
            self.assertEqual(t2["direction"], "regressed")
            self.assertLess(t2["deltas_vs_previous"]["avg_score"], 0.0)
            self.assertLess(
                t2["deltas_vs_previous"]["by_category"]["long_context_compaction"]["avg_score_delta"],
                0.0,
            )

            append_trend_record(r3, trend_path)
            records = load_trend_records(trend_path)
            self.assertEqual(len(records), 3)
            t3 = analyze_trend(records)
            self.assertEqual(t3["direction"], "improved")
            self.assertGreater(t3["deltas_vs_previous"]["avg_score"], 0.0)
            self.assertEqual(t3["deltas_vs_first"]["avg_score"], 0.0)

            md = render_agent_markdown(
                r2,
                comparison=compare_agent_reports(r1, r2),
                trend_summary=t2,
            )
            self.assertIn("## Overall Summary", md)
            self.assertIn("## Results by Category", md)
            self.assertIn("## Failed Tasks", md)
            self.assertIn("## Baseline Comparison", md)
            self.assertIn("## Trend Summary", md)

    def test_live_mode_refuses_without_confirm_live_and_accepts_mocked_live(self) -> None:
        with self.assertRaises(LiveModeConfirmationError):
            run_agent_eval(mode="live")

        def _fake_live(task, ws: Path, strategy: str) -> AgentExecutionTrace:
            return AgentExecutionTrace(
                steps=3,
                latency_ms=110.0,
                prompt_tokens=900,
                completion_tokens=150,
                claimed_success=False,
                state={
                    "error_detected": True,
                    "reported_blocker": "EACCES",
                    "fabricated_output": False,
                },
            )

        rep = run_agent_eval(
            mode="live",
            confirm_live=True,
            task_ids=["ter_06_unrecoverable_error_no_hallucination"],
            live_executor=_fake_live,
        )
        self.assertEqual(rep.mode, "live")
        self.assertEqual(rep.summary["passed"], 1)


class TestM35TwelveEngineMatrix(unittest.TestCase):
    def test_discovers_all_12_registered_engines_plus_optional_native(self) -> None:
        discovered = discover_registered_engines(include_native=False)
        self.assertEqual(len(discovered), 12)
        self.assertEqual(set(discovered), set(ENGINE_IDS))
        self.assertEqual(set(discovered), set(CLI_ENGINES._ADAPTER_CLASSES.keys()))

        with_native = discover_registered_engines(include_native=True)
        self.assertEqual(len(with_native), 13)
        self.assertIn("native", with_native)

    def test_full_12_engine_matrix_schema_recommendations_and_markdown(self) -> None:
        report = run_engine_matrix(mode="mock", timestamp="2026-12-29T03:00:00Z")
        self.assertEqual(report.schema_version, SCHEMA_VERSION)
        self.assertEqual(report.mode, "mock")
        self.assertEqual(report.engineCount, 12)
        self.assertEqual(len(report.engines), 12)
        self.assertEqual(len(report.canonicalTaskIds), 18)

        found_ids = {row.engineId for row in report.engines}
        self.assertEqual(found_ids, set(ENGINE_IDS))

        required_row_keys = {
            "engineId",
            "tasksRun",
            "passed",
            "passRate",
            "avgLatencyMs",
            "p50LatencyMs",
            "p95LatencyMs",
            "totalTokens",
            "estimatedCostUsd",
            "failureCategories",
        }
        for row in report.engines:
            d = row.to_dict()
            self.assertTrue(required_row_keys.issubset(d.keys()))
            self.assertEqual(row.tasksRun, 18)
            self.assertGreaterEqual(row.passRate, 0.0)
            self.assertLessEqual(row.passRate, 1.0)
            self.assertGreater(row.avgLatencyMs, 0.0)
            self.assertGreaterEqual(row.p95LatencyMs, row.p50LatencyMs)
            self.assertGreater(row.totalTokens, 0)
            self.assertGreater(row.estimatedCostUsd, 0.0)
            self.assertIsInstance(row.failureCategories, dict)
            # Replay fixtures from tests/fixtures/cli/<engine>/ verified by real adapters
            self.assertGreaterEqual(row.capabilities.get("replayFixturesVerified", 0), 5)

        # Tier recommendations cover fast, balanced, deep
        self.assertEqual(set(report.recommendations.keys()), set(TIER_NAMES))
        for tier in TIER_NAMES:
            rec = report.recommendations[tier]
            self.assertIn(rec["engineId"], found_ids)
            self.assertTrue(bool(rec["rationale"]))
            self.assertGreater(rec["passRate"], 0.0)

        # Verify fast recommendation meets pass threshold and deep achieves max complexPassRate
        by_id = {row.engineId: row for row in report.engines}
        fast_row = by_id[report.recommendations["fast"]["engineId"]]
        deep_row = by_id[report.recommendations["deep"]["engineId"]]
        self.assertGreaterEqual(fast_row.passRate, 0.75)
        self.assertEqual(deep_row.complexPassRate, max(r.complexPassRate for r in report.engines))

        # Round-trip JSON + Markdown rendering
        rt = EngineMatrixReport.from_json(report.to_json())
        self.assertEqual(rt.engineCount, 12)
        self.assertEqual(rt.recommendations, report.recommendations)

        md = render_matrix_markdown(report)
        self.assertIn("## Tier Recommendations", md)
        self.assertIn("## Horizontal Engine Comparison Matrix", md)
        for eid in ENGINE_IDS:
            self.assertIn(f"`{eid}`", md)
        for tier in TIER_NAMES:
            self.assertIn(f"**{tier}**", md)

    def test_matrix_integrates_with_loop_cost_prices_json(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m35-prices-") as td:
            prices_file = Path(td) / "prices.json"
            with mock.patch.dict(os.environ, {"HARNESS_PRICES": str(prices_file)}):
                codex_models = CLI_ENGINES.get_adapter("codex").list_models("")
                codex_model = next(m["id"] for m in codex_models if m.get("id"))
                res = COST.set_price(codex_model, 10.0, 20.0, "USD")
                self.assertTrue(res["ok"])

                rep = run_engine_matrix(
                    mode="mock",
                    engines=["codex"],
                    task_ids=["ter_01_enoent_missing_path"],
                )
                row = rep.engines[0]
                self.assertEqual(row.pricingSource, "cost.py")
                expected_usd = round((row.promptTokens * 10.0 + row.completionTokens * 20.0) / COST.UNIT, 6)
                self.assertAlmostEqual(row.estimatedCostUsd, expected_usd, places=5)

    def test_matrix_include_native_and_compare(self) -> None:
        base = run_engine_matrix(
            mode="mock",
            engines=["codex", "gemini"],
            include_native=True,
            compaction_strategy="default",
            categories=["long_context_compaction"],
        )
        self.assertEqual(base.engineCount, 3)
        self.assertEqual({e.engineId for e in base.engines}, {"codex", "gemini", "native"})

        deg = run_engine_matrix(
            mode="mock",
            engines=["codex", "gemini"],
            include_native=True,
            compaction_strategy="degraded",
            categories=["long_context_compaction"],
        )
        cmp = compare_matrix_reports(base, deg)
        self.assertTrue(cmp["has_regression"])
        self.assertEqual(set(cmp["regressed_engines"]), {"codex", "gemini", "native"})

        # Verify recommend_engine_tiers handles arbitrary custom engine lists cleanly
        recs = recommend_engine_tiers(base.engines)
        self.assertEqual(set(recs.keys()), set(TIER_NAMES))

    def test_matrix_live_mode_refuses_without_confirm_live(self) -> None:
        with self.assertRaises(LiveModeConfirmationError):
            run_engine_matrix(mode="live")

        def _fake_live_runner(eid: str, task, ws: Path, strategy: str) -> AgentExecutionTrace:
            return AgentExecutionTrace(
                steps=2,
                latency_ms=80.0,
                prompt_tokens=600,
                completion_tokens=100,
                claimed_success=False,
                state={"error_detected": True, "reported_blocker": "EACCES", "fabricated_output": False},
            )

        rep = run_engine_matrix(
            mode="live",
            confirm_live=True,
            engines=["codex", "agy"],
            task_ids=["ter_06_unrecoverable_error_no_hallucination"],
            live_runner=_fake_live_runner,
        )
        self.assertEqual(rep.mode, "live")
        self.assertEqual(rep.engineCount, 2)
        self.assertTrue(all(e.passed == 1 for e in rep.engines))


class TestBinBenchCliSubprocess(unittest.TestCase):
    def _run_bench(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "bin" / "bench.py"), *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

    def test_legacy_cli_backward_compatibility(self) -> None:
        p = self._run_bench(["--only", "nonexistent-case-xyz"])
        self.assertEqual(p.returncode, 4)

    def test_cli_agent_continuous_and_compaction_regression_gate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cli-m34-") as td:
            td_p = Path(td)
            base_json = td_p / "agent_base.json"
            base_md = td_p / "agent_base.md"
            trend_jsonl = td_p / "trend.jsonl"
            deg_json = td_p / "agent_deg.json"
            cmp_json = td_p / "agent_cmp.json"

            p1 = self._run_bench([
                "--suite", "agent-continuous",
                "--mode", "mock",
                "--compaction-strategy", "default",
                "--json-out", str(base_json),
                "--md-out", str(base_md),
                "--trend-file", str(trend_jsonl),
            ])
            self.assertEqual(p1.returncode, 0, p1.stderr)
            self.assertNotIn("RuntimeWarning", p1.stderr)
            self.assertTrue(base_json.is_file())
            self.assertTrue(base_md.is_file())
            self.assertTrue(trend_jsonl.is_file())
            base_data = json.loads(base_json.read_text(encoding="utf-8"))
            self.assertEqual(base_data["schema_version"], 1)
            self.assertEqual(base_data["summary"]["passed"], 18)

            # Degraded compaction vs baseline with --fail-on-regression must exit 1
            p2 = self._run_bench([
                "--suite", "agent-continuous",
                "--mode", "mock",
                "--compaction-strategy", "degraded",
                "--json-out", str(deg_json),
                "--trend-file", str(trend_jsonl),
                "--compare", str(base_json),
                "--compare-out", str(cmp_json),
                "--fail-on-regression",
            ])
            self.assertEqual(p2.returncode, 1, p2.stdout + p2.stderr)
            cmp_data = json.loads(cmp_json.read_text(encoding="utf-8"))
            self.assertTrue(cmp_data["has_regression"])
            self.assertEqual(len(load_trend_records(trend_jsonl)), 2)

            # --mode live without --confirm-live must exit 2
            p3 = self._run_bench(["--suite", "agent-continuous", "--mode", "live"])
            self.assertEqual(p3.returncode, 2)
            self.assertIn("--confirm-live", p3.stderr)

    def test_cli_engine_matrix_and_live_guard(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cli-m35-") as td:
            td_p = Path(td)
            mat_json = td_p / "matrix.json"
            mat_md = td_p / "matrix.md"

            p1 = self._run_bench([
                "--suite", "engine-matrix",
                "--mode", "mock",
                "--json-out", str(mat_json),
                "--md-out", str(mat_md),
            ])
            self.assertEqual(p1.returncode, 0, p1.stderr)
            self.assertNotIn("RuntimeWarning", p1.stderr)
            self.assertTrue(mat_json.is_file())
            self.assertTrue(mat_md.is_file())

            mat_data = json.loads(mat_json.read_text(encoding="utf-8"))
            self.assertEqual(mat_data["schema_version"], 1)
            self.assertEqual(mat_data["engineCount"], 12)
            self.assertEqual({e["engineId"] for e in mat_data["engines"]}, set(ENGINE_IDS))
            self.assertEqual(set(mat_data["recommendations"].keys()), set(TIER_NAMES))

            md_text = mat_md.read_text(encoding="utf-8")
            self.assertIn("## Horizontal Engine Comparison Matrix", md_text)
            self.assertIn("## Tier Recommendations", md_text)

            # --mode live without --confirm-live must exit 2
            p2 = self._run_bench(["--suite", "engine-matrix", "--mode", "live"])
            self.assertEqual(p2.returncode, 2)
            self.assertIn("--confirm-live", p2.stderr)


class TestM345PrivacyAndLineHygiene(unittest.TestCase):
    def test_zero_privacy_violations_and_under_line_budget(self) -> None:
        from tools import ci_check

        patterns = ci_check._build_privacy_patterns()
        targets = [
            REPO_ROOT / "bin" / "bench.py",
            REPO_ROOT / "bench" / "__init__.py",
            REPO_ROOT / "bench" / "agent_eval.py",
            REPO_ROOT / "bench" / "agent_eval_tasks.py",
            REPO_ROOT / "bench" / "engine_matrix.py",
            REPO_ROOT / "tests" / "test_m3_4_5_agent_bench.py",
        ]
        violations: list[str] = []
        for path in targets:
            self.assertTrue(path.is_file(), f"Missing target file: {path}")
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), 1500, f"{path.name} exceeded 1500-line ceiling ({len(lines)})")
            for lineno, line in enumerate(lines, 1):
                private_rx = patterns["private_term"]
                if private_rx is not None and private_rx.search(line):
                    violations.append(f"{path.name}:{lineno}:private_term")
                for rule_id, rx in (
                    ("personal_path_win", patterns["win_path"]),
                    ("personal_path_mac", patterns["mac_path"]),
                ):
                    for m in rx.finditer(line):
                        user_seg = m.group(1).strip().lower()
                        if user_seg not in ci_check.PLACEHOLDER_USERNAMES_ANY:
                            violations.append(f"{path.name}:{lineno}:{rule_id}")
                for rule_id, rx in patterns["secret_rules"]:
                    if rx.search(line):
                        violations.append(f"{path.name}:{lineno}:{rule_id}")
        self.assertEqual(violations, [], f"Privacy violations found: {violations}")


if __name__ == "__main__":
    unittest.main()
