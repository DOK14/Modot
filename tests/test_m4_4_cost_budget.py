"""Comprehensive unit and integration tests for M4-4: Three-Level Cost & Token Budget Limits."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import (
    approval_presenter as AP,
    cost as COST,
    delegations as DEL,
    loop as LOOP,
    permissions as PERM,
    runtime as RT,
    scheduled_tasks as SCHED,
    workbench as W,
)
from loop.policy import Policy
from loop.provider import Provider, Reply
from loop.session import Session
from loop.tools import Registry, Tool
from tools.test_conversations import ConversationFixture


class _ScriptedUsageProvider(Provider):
    """Deterministic multi-turn provider returning exact Reply objects with token usage."""

    name = "scripted-budget"

    def __init__(self, steps: list[dict], *, model: str = "demo-budget-model"):
        self.steps = list(steps)
        self.model = model
        self.calls = 0

    def chat(self, messages, tools, should_stop=None) -> Reply:
        if self.calls >= len(self.steps):
            raise RuntimeError(f"Script exhausted at call #{self.calls + 1}")
        step = self.steps[self.calls]
        self.calls += 1
        tool_calls = None
        if "tool" in step:
            tool_calls = [
                {
                    "id": f"call_{self.calls}",
                    "name": step["tool"],
                    "args": step.get("args") or {},
                }
            ]
        reply = Reply(
            text=step.get("text", ""),
            tool_calls=tool_calls,
            usage=step.get("usage") or {},
            finish_reason=step.get("finish_reason", "tool_calls" if tool_calls else "stop"),
        )
        if step.get("model"):
            reply.model = step["model"]
        return reply


def _make_echo_registry(counter: list[int]) -> Registry:
    reg = Registry()

    def _echo(msg: str = "") -> dict:
        counter.append(1)
        return {"ok": True, "echo": msg}

    reg.add(
        Tool(
            name="echo_step",
            description="Record a harmless step in test loops.",
            parameters={
                "type": "object",
                "properties": {"msg": {"type": "string"}},
            },
            fn=_echo,
            zone="offflow",
            kind="meta",
            readonly=True,
        )
    )
    return reg


from contextlib import contextmanager


@contextmanager
def _budget_approver(
    session_id: str,
    decisions: list[str],
    captured_actions: list[dict],
    *,
    timeout: float = 10.0,
):
    """Poll the real SQLite approval queue and respond to `budget-limit-exceeded` cards in order."""
    seen_ids: set[str] = set()
    stop_evt = threading.Event()

    def _worker():
        idx = 0
        deadline = time.monotonic() + timeout
        while idx < len(decisions) and not stop_evt.is_set() and time.monotonic() < deadline:
            try:
                rows = PERM.listing(summary=False, session=session_id)
            except Exception:
                rows = []
            for row in rows:
                if row.get("state") != "pending":
                    continue
                rid = row.get("id")
                if not rid or rid in seen_ids:
                    continue
                action = row.get("action") if isinstance(row.get("action"), dict) else {}
                if action.get("kind") != "budget-limit-exceeded":
                    continue
                seen_ids.add(rid)
                captured_actions.append(dict(action))
                # Verify real approval detail route presents the Chinese humanView card
                status_detail, detail = PERM.route("GET", [rid], {})
                assert status_detail == 200 and isinstance(detail.get("humanView"), dict)
                assert detail["humanView"]["headline"] == "已达到花费上限，已暂停等待确认"
                decision = decisions[idx]
                idx += 1
                PERM.decide(
                    rid,
                    {
                        "decision": decision,
                        "fingerprint": row.get("fingerprint"),
                        "note": "批准继续" if decision == "allow" else "预算达上限，拒绝继续",
                    },
                )
                break
            stop_evt.wait(0.03)

    t = threading.Thread(target=_worker, daemon=True, name="test-budget-approver")
    t.start()
    try:
        yield t
    finally:
        stop_evt.set()
        t.join(timeout=5)


class TestCostBudgetEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.prices_path = self.root / "prices.json"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HARNESS_DATA": str(self.root),
                    "HARNESS_PRICES": str(self.prices_path),
                },
            )
        )

    def test_normalize_budget_camel_snake_unlimited_and_strict(self):
        self.assertIsNone(COST.normalize_budget(None))
        self.assertIsNone(COST.normalize_budget({}))
        self.assertIsNone(COST.normalize_budget({"maxTokens": 0, "maxCostUsd": -1.5}))
        self.assertIsNone(COST.normalize_budget({"warnRatio": 0.9}))

        b_camel = COST.normalize_budget({"maxTokens": 1200, "maxCostUsd": 0.25, "warnRatio": 0.75})
        self.assertEqual(b_camel, {"maxTokens": 1200, "maxCostUsd": 0.25, "warnRatio": 0.75})

        b_snake = COST.normalize_budget({"max_tokens": 500, "max_cost_usd": 0.1, "warn_ratio": 0.9})
        self.assertEqual(b_snake, {"maxTokens": 500, "maxCostUsd": 0.1, "warnRatio": 0.9})

        b_tokens_only = COST.normalize_budget({"maxTokens": 800, "maxCostUsd": 0})
        self.assertEqual(b_tokens_only, {"maxTokens": 800, "maxCostUsd": None, "warnRatio": COST.DEFAULT_WARN_RATIO})

        b_cost_only = COST.normalize_budget({"max_tokens": -10, "max_cost_usd": 0.05})
        self.assertEqual(b_cost_only, {"maxTokens": None, "maxCostUsd": 0.05, "warnRatio": COST.DEFAULT_WARN_RATIO})

        for bad in (
            "invalid",
            {"unknownField": 123},
            {"maxTokens": True},
            {"maxCostUsd": False},
            {"maxTokens": 100, "warnRatio": 1.5},
            {"maxTokens": 100, "warnRatio": 0},
            {"maxCostUsd": float("nan")},
            {"maxCostUsd": float("inf")},
            {"maxTokens": 12.5},
        ):
            with self.assertRaises(ValueError, msg=f"expected strict rejection for {bad!r}"):
                COST.normalize_budget(bad, strict=True)

    def test_summarize_usage_cost_exact_pricing_consistency_with_billing(self):
        self.assertTrue(COST.set_price("model-alpha", 1.5, 6.0, "USD")["ok"])
        self.assertTrue(COST.set_price("model-beta", 3.25, 12.75, "USD")["ok"])

        sess_dir = self.root / "runs" / "sess-pricing"
        sess_dir.mkdir(parents=True)
        raw_events = [
            {
                "act": "llm",
                "turn": 1,
                "model": "model-alpha",
                "prompt_tokens": 12_345,
                "completion_tokens": 6_789,
                "prompt_cache_hit_tokens": 4_000,
                "prompt_cache_write_tokens": 1_200,
            },
            {"act": "tool", "tool": "echo_step", "ok": True},
            {
                "act": "llm",
                "turn": 2,
                "model": "model-beta",
                "prompt_tokens": 9_876,
                "completion_tokens": 4_321,
                "prompt_cache_hit_tokens": 500,
            },
        ]
        (sess_dir / "events.jsonl").write_text(
            "\n".join(json.dumps(e) for e in raw_events) + "\n", encoding="utf-8"
        )

        billing = COST.session(sess_dir)
        expected_cost = (
            COST.turn_cost("model-alpha", 12_345, 6_789)["cost"]
            + COST.turn_cost("model-beta", 9_876, 4_321)["cost"]
        )
        self.assertEqual(billing["total"], expected_cost)

        summary_from_list = COST.summarize_usage_cost(raw_events)
        summary_from_path = COST.summarize_usage_cost(sess_dir)
        self.assertEqual(summary_from_list, summary_from_path)
        self.assertEqual(summary_from_list["inputTokens"], 12_345 + 9_876)
        self.assertEqual(summary_from_list["outputTokens"], 6_789 + 4_321)
        self.assertEqual(summary_from_list["cacheReadTokens"], 4_500)
        self.assertEqual(summary_from_list["cacheWriteTokens"], 1_200)
        self.assertEqual(summary_from_list["totalTokens"], 12_345 + 6_789 + 9_876 + 4_321)
        # Exact float precision match between budget engine and cost.py billing!
        self.assertEqual(summary_from_list["costUsd"], billing["total"])
        self.assertEqual(summary_from_list["costUsd"], expected_cost)

        ev = COST.evaluate_budgets(
            summary_from_list,
            session_budget={"maxCostUsd": expected_cost},
        )
        self.assertTrue(ev["exceeded"])
        self.assertEqual(ev["usage"]["costUsd"], expected_cost)
        self.assertEqual(len(ev["breaches"]), 1)
        self.assertEqual(ev["breaches"][0]["scope"], "session")
        self.assertEqual(ev["breaches"][0]["metric"], "cost_usd")
        self.assertEqual(ev["breaches"][0]["used"], expected_cost)
        self.assertEqual(ev["breaches"][0]["remaining"], 0.0)

    def test_evaluate_budgets_warnings_and_three_levels(self):
        usage = {
            "inputTokens": 500,
            "outputTokens": 350,
            "cacheReadTokens": 100,
            "cacheWriteTokens": 0,
            "totalTokens": 850,
            "costUsd": 0.085,
        }
        res_warn = COST.evaluate_budgets(
            usage,
            session_budget={"maxTokens": 1000, "maxCostUsd": 0.10, "warnRatio": 0.8},
            scheduled_budget={"maxTokens": 900, "warnRatio": 0.9},
            subagent_budget={"maxTokens": 2000, "warnRatio": 0.8},
        )
        self.assertFalse(res_warn["exceeded"])
        self.assertEqual(res_warn["breaches"], [])
        warn_pairs = {(w["scope"], w["metric"]) for w in res_warn["warnings"]}
        self.assertEqual(warn_pairs, {("session", "tokens"), ("session", "cost_usd"), ("scheduled_task", "tokens")})

        res_breach = COST.evaluate_budgets(
            usage,
            session_budget={"maxTokens": 850},
            scheduled_budget={"maxCostUsd": 0.08},
            subagent_budget={"maxTokens": 500, "maxCostUsd": 0.05},
        )
        self.assertTrue(res_breach["exceeded"])
        breach_pairs = {(b["scope"], b["metric"]) for b in res_breach["breaches"]}
        self.assertEqual(
            breach_pairs,
            {
                ("session", "tokens"),
                ("scheduled_task", "cost_usd"),
                ("subagent", "tokens"),
                ("subagent", "cost_usd"),
            },
        )

    def test_session_budget_storage_helpers(self):
        sess_dir = self.root / "runs" / "sess-store"
        sess_dir.mkdir(parents=True)
        self.assertIsNone(COST.get_session_budget(sess_dir))

        saved = COST.set_session_budget(sess_dir, {"max_tokens": 1500, "max_cost_usd": 0.2})
        self.assertEqual(saved, {"maxTokens": 1500, "maxCostUsd": 0.2, "warnRatio": 0.8})
        self.assertEqual(COST.get_session_budget(sess_dir), saved)
        self.assertEqual(COST.get_session_budget("sess-store"), saved)

        self.assertIsNone(COST.set_session_budget(sess_dir, None))
        self.assertIsNone(COST.get_session_budget(sess_dir))


class TestApprovalPresenterBudgetCard(unittest.TestCase):
    def test_budget_limit_exceeded_renders_chinese_card_for_all_three_scopes(self):
        cases = [
            ("session", "会话预算"),
            ("scheduled_task", "定时任务预算"),
            ("subagent", "子代理预算"),
        ]
        for scope, expected_label in cases:
            with self.subTest(scope=scope):
                action = {
                    "kind": "budget-limit-exceeded",
                    "scope": scope,
                    "metric": "tokens",
                    "usedTokens": 1200,
                    "limitTokens": 1000,
                    "usedCostUsd": 0.015,
                    "limitCostUsd": 0.01,
                    "breaches": [
                        {"scope": scope, "metric": "tokens", "used": 1200, "limit": 1000, "remaining": 0},
                        {"scope": scope, "metric": "cost_usd", "used": 0.015, "limit": 0.01, "remaining": 0.0},
                    ],
                    "sessionId": "demo-session-1",
                }
                hv = AP.present_action(action)
                self.assertEqual(hv["headline"], "已达到花费上限，已暂停等待确认")
                self.assertEqual(hv["riskLevel"], "high")
                self.assertFalse(hv["reversible"])
                self.assertIn(expected_label, hv["summary"])
                self.assertIn("批准", hv["summary"])
                self.assertIn("拒绝", hv["summary"])
                target_map = {t["label"]: t["value"] for t in hv["targets"]}
                self.assertEqual(target_map["预算范围"], expected_label)
                self.assertIn("1200 / 1000", target_map["Token 用量 / 上限"])
                self.assertIn("$0.015 / $0.01", target_map["预估费用 / 上限"])
                self.assertTrue(any(expected_label in r and "1200" in r for r in hv["riskReasons"]))
                self.assertTrue(any(expected_label in r and "$0.015" in r for r in hv["riskReasons"]))
                summary = AP.summarize_action(action)
                self.assertEqual(summary["headline"], "已达到花费上限，已暂停等待确认")
                self.assertEqual(summary["riskLevel"], "high")


class TestLoopSessionBudgetEnforcement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.prices_path = self.root / "prices.json"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HARNESS_DATA": str(self.root),
                    "HARNESS_PRICES": str(self.prices_path),
                },
            )
        )
        # Switch global permission mode to `full` to prove `human_only=True` still pops an approval card!
        PERM.change_preset({"mode": "full", "expectedRevision": 1, "confirm": True})

    def _new_session(self, sid: str) -> Session:
        sdir = self.root / "runs" / sid
        sdir.mkdir(parents=True, exist_ok=True)
        RT.register(sdir, os.getpid())
        return Session(sdir)

    def test_session_max_tokens_pauses_at_exact_threshold_and_denial_preserves_partial_output(self):
        sess = self._new_session("sess-tok-deny")
        COST.set_session_budget(sess, {"maxTokens": 100})

        tool_runs: list[int] = []
        reg = _make_echo_registry(tool_runs)
        provider = _ScriptedUsageProvider(
            [
                {
                    "text": "第一阶段已完成分析。",
                    "tool": "echo_step",
                    "args": {"msg": "step1"},
                    "usage": {"prompt_tokens": 30, "completion_tokens": 20, "total_tokens": 50},
                },
                {
                    "text": "第二阶段已整理摘要。",
                    "tool": "echo_step",
                    "args": {"msg": "step2"},
                    "usage": {"prompt_tokens": 30, "completion_tokens": 20, "total_tokens": 50},
                },
                {
                    "text": "绝不应触发的第三轮",
                    "usage": {"prompt_tokens": 30, "completion_tokens": 20, "total_tokens": 50},
                },
            ]
        )
        captured: list[dict] = []
        with _budget_approver("sess-tok-deny", ["deny"], captured):
            res = LOOP.run(
                "执行多步循环任务",
                provider,
                reg,
                lambda _: {"ok": True},
                session=sess,
                policy=Policy("workspace", root=self.root),
                max_turns=10,
            )

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["kind"], "budget-limit-exceeded")
        self.assertEqual(captured[0]["scope"], "session")
        self.assertEqual(captured[0]["metric"], "tokens")
        self.assertEqual(captured[0]["usedTokens"], 100)
        self.assertEqual(captured[0]["limitTokens"], 100)

        self.assertEqual(res["status"], "budget")
        self.assertTrue(res["budgetExceeded"])
        self.assertEqual(res["budgetUsage"]["totalTokens"], 100)
        # 0 extra model calls after breach at turn 2; turn 2 tool was never executed!
        self.assertEqual(provider.calls, 2)
        self.assertEqual(len(tool_runs), 1)
        # Partial outputs from turns 1 and 2 are preserved intact.
        self.assertIn("第一阶段已完成分析", res["final"])
        self.assertIn("第二阶段已整理摘要", res["final"])
        # Emitted audit events include budget_exceeded and budget_halted.
        acts = [e.get("act") for e in sess.events()]
        self.assertIn("budget_exceeded", acts)
        self.assertIn("budget_halted", acts)
        # Saved checkpoint has valid tool pairing.
        saved = sess.load()
        self.assertTrue(saved.get("budgetExceeded"))
        self.assertEqual(saved.get("status"), "budget")

    def test_session_max_cost_usd_pauses_in_full_mode_and_resumes_on_approve(self):
        COST.set_price("demo-budget-model", 1.0, 2.0, "USD")
        # Per turn: (500 in * 1.0 + 500 out * 2.0) / 1e6 = 0.0005 + 0.0010 = 0.0015 USD.
        # Limit 0.0025 => Turn 1 = 0.0015 (< 0.0025), Turn 2 = 0.0030 (>= 0.0025 -> PAUSE).
        sess = self._new_session("sess-cost-allow")
        COST.set_session_budget(sess, {"maxCostUsd": 0.0025})

        tool_runs: list[int] = []
        reg = _make_echo_registry(tool_runs)
        provider = _ScriptedUsageProvider(
            [
                {
                    "text": "准备步骤一",
                    "tool": "echo_step",
                    "args": {"msg": "a"},
                    "usage": {"prompt_tokens": 500, "completion_tokens": 500, "total_tokens": 1000},
                },
                {
                    "text": "准备步骤二",
                    "tool": "echo_step",
                    "args": {"msg": "b"},
                    "usage": {"prompt_tokens": 500, "completion_tokens": 500, "total_tokens": 1000},
                },
                {
                    "text": "审批通过后顺利完成全部任务。",
                    "usage": {"prompt_tokens": 200, "completion_tokens": 100, "total_tokens": 300},
                },
            ],
            model="demo-budget-model",
        )
        captured: list[dict] = []
        with _budget_approver("sess-cost-allow", ["allow"], captured):
            res = LOOP.run(
                "按金额预算执行",
                provider,
                reg,
                lambda _: {"ok": True},
                session=sess,
                policy=Policy("workspace", root=self.root),
                max_turns=10,
            )

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["scope"], "session")
        self.assertEqual(captured[0]["metric"], "cost_usd")
        self.assertAlmostEqual(captured[0]["usedCostUsd"], 0.003, places=12)
        self.assertEqual(captured[0]["limitCostUsd"], 0.0025)

        self.assertEqual(res["status"], "success")
        self.assertFalse(res["budgetExceeded"])
        self.assertTrue(res["budgetApproved"])
        self.assertEqual(provider.calls, 3)
        self.assertEqual(len(tool_runs), 2)
        self.assertEqual(res["final"], "审批通过后顺利完成全部任务。")
        # Exact float match against cost.session() billing!
        self.assertEqual(res["budgetUsage"]["costUsd"], COST.session(sess.dir)["total"])
        acts = [e.get("act") for e in sess.events()]
        self.assertIn("budget_exceeded", acts)
        self.assertIn("budget_approved", acts)

    def test_watermark_retriggers_on_next_increment_after_approval(self):
        sess = self._new_session("sess-watermark")
        COST.set_session_budget(sess, {"maxTokens": 100})

        tool_runs: list[int] = []
        reg = _make_echo_registry(tool_runs)
        provider = _ScriptedUsageProvider(
            [
                {"text": "t1", "tool": "echo_step", "args": {"msg": "1"}, "usage": {"prompt_tokens": 60, "completion_tokens": 40}},
                {"text": "t2", "tool": "echo_step", "args": {"msg": "2"}, "usage": {"prompt_tokens": 30, "completion_tokens": 20}},
                {"text": "t3", "tool": "echo_step", "args": {"msg": "3"}, "usage": {"prompt_tokens": 30, "completion_tokens": 20}},
                {"text": "t4-should-not-run", "usage": {"prompt_tokens": 10, "completion_tokens": 10}},
            ]
        )
        captured: list[dict] = []
        with _budget_approver("sess-watermark", ["allow", "deny"], captured):
            res = LOOP.run(
                "多轮递增水位验证",
                provider,
                reg,
                lambda _: {"ok": True},
                session=sess,
                policy=Policy("workspace", root=self.root),
                max_turns=10,
            )

        self.assertEqual(len(captured), 2)
        self.assertEqual((captured[0]["usedTokens"], captured[0]["limitTokens"]), (100, 100))
        self.assertEqual((captured[1]["usedTokens"], captured[1]["limitTokens"]), (200, 200))
        self.assertEqual(provider.calls, 3)
        self.assertEqual(len(tool_runs), 2)
        self.assertEqual(res["status"], "budget")
        self.assertTrue(res["budgetExceeded"])

    def test_no_budget_configured_zero_regression(self):
        sess = self._new_session("sess-no-budget")
        tool_runs: list[int] = []
        reg = _make_echo_registry(tool_runs)
        provider = _ScriptedUsageProvider(
            [
                {"text": "s1", "tool": "echo_step", "args": {"msg": "1"}, "usage": {"prompt_tokens": 5000, "completion_tokens": 5000}},
                {"text": "正常完成", "usage": {"prompt_tokens": 5000, "completion_tokens": 5000}},
            ]
        )
        res = LOOP.run(
            "无预算约束回归",
            provider,
            reg,
            lambda _: {"ok": True},
            session=sess,
            policy=Policy("workspace", root=self.root),
            max_turns=5,
        )
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["final"], "正常完成")
        self.assertEqual(provider.calls, 2)
        self.assertNotIn("budgetExceeded", res)
        self.assertNotIn("budgetUsage", res)
        self.assertEqual(PERM.listing(session="sess-no-budget"), [])
        self.assertNotIn("budget_exceeded", [e.get("act") for e in sess.events()])

    def test_auto_mode_and_timeout_exception_halt_cleanly_without_crash(self):
        # Switch to `auto` mode and simulate approval timeout (`approval_expired`)
        PERM.change_preset({"mode": "auto", "expectedRevision": PERM.default_profile()["revision"]})
        sess = self._new_session("sess-timeout")
        COST.set_session_budget(sess, {"maxTokens": 80})

        tool_runs: list[int] = []
        reg = _make_echo_registry(tool_runs)
        provider = _ScriptedUsageProvider(
            [
                {
                    "text": "超时前已产出的阶段摘要",
                    "tool": "echo_step",
                    "args": {"msg": "x"},
                    "usage": {"prompt_tokens": 50, "completion_tokens": 30},
                },
                {"text": "绝不应调用", "usage": {"prompt_tokens": 10, "completion_tokens": 10}},
            ]
        )

        auth_calls: list[tuple[dict, bool]] = []

        def _fake_authorize(action, *, human_only=False, **kw):
            auth_calls.append((dict(action), bool(human_only)))
            raise W.Problem("approval_expired", "批准请求已过期，未收到有效决定", 403)

        with patch.object(PERM, "authorize", side_effect=_fake_authorize):
            res = LOOP.run(
                "模拟审批超时",
                provider,
                reg,
                lambda _: {"ok": True},
                session=sess,
                policy=Policy("workspace", root=self.root),
                max_turns=5,
            )

        self.assertEqual(len(auth_calls), 1)
        self.assertTrue(auth_calls[0][1], "budget-limit-exceeded must always set human_only=True")
        self.assertEqual(auth_calls[0][0]["kind"], "budget-limit-exceeded")
        self.assertEqual(res["status"], "budget")
        self.assertTrue(res["budgetExceeded"])
        self.assertEqual(provider.calls, 1)
        self.assertEqual(len(tool_runs), 0)
        self.assertIn("超时前已产出的阶段摘要", res["final"])

    def test_session_budget_accumulates_across_multiple_runs_in_same_session(self):
        sess1 = self._new_session("sess-multi-run")
        COST.set_session_budget(sess1, {"maxTokens": 100})

        # Run 1 spends 70 tokens and completes under budget
        p1 = _ScriptedUsageProvider(
            [{"text": "首轮完成", "usage": {"prompt_tokens": 40, "completion_tokens": 30}}]
        )
        r1 = LOOP.run(
            "第一轮",
            p1,
            _make_echo_registry([]),
            lambda _: {"ok": True},
            session=sess1,
            policy=Policy("workspace", root=self.root),
            max_turns=5,
        )
        self.assertEqual(r1["status"], "success")
        self.assertFalse(r1["budgetExceeded"])

        # Run 2 spends 30 more tokens (cumulative 100 == limit) and triggers pause on tool round
        (sess1.dir / "runtime.json").unlink(missing_ok=True)
        RT.register(sess1.dir, os.getpid())
        sess2 = Session(sess1.dir)
        p2 = _ScriptedUsageProvider(
            [
                {"text": "次轮阶段输出", "tool": "echo_step", "args": {"msg": "m2"}, "usage": {"prompt_tokens": 20, "completion_tokens": 10}},
                {"text": "不应执行", "usage": {"prompt_tokens": 10, "completion_tokens": 10}},
            ]
        )
        captured: list[dict] = []
        with _budget_approver("sess-multi-run", ["deny"], captured):
            r2 = LOOP.run(
                "第二轮",
                p2,
                _make_echo_registry([]),
                lambda _: {"ok": True},
                session=sess2,
                policy=Policy("workspace", root=self.root),
                max_turns=5,
            )
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["scope"], "session")
        self.assertEqual(captured[0]["usedTokens"], 100)
        self.assertEqual(captured[0]["limitTokens"], 100)
        self.assertEqual(r2["status"], "budget")
        self.assertTrue(r2["budgetExceeded"])
        self.assertEqual(p2.calls, 1)


class TestScheduledTaskBudgetIntegration(ConversationFixture, unittest.TestCase):
    BASE = "/api/v2/scheduled-tasks"

    def request(self, method, path="", body=None, query=None):
        return W.handle(method, self.BASE + path, query or {}, body or {}, self.sv)

    def create_plan(self, **overrides):
        body = {
            "title": "定时预算检查",
            "instructions": "周期汇总状态",
            "timing": {"frequency": "daily", "time": "09:00", "timezone": "Asia/Hong_Kong"},
            "target": {"projectId": None},
            "authority": {"mode": "ask", "expectedRevision": PERM.default_profile()["revision"]},
            "confirm": True,
        }
        body.update(overrides)
        code, plan = self.request("POST", body=body)
        self.assertEqual(code, 201, plan)
        return plan

    def test_scheduled_plan_persists_updates_and_validates_budget(self):
        plain = self.create_plan()
        self.assertNotIn("budget", plain)
        self.assertIsNone(SCHED.effective_scheduled_budget(plain["conversationId"]))

        plan = self.create_plan(budget={"maxTokens": 120, "maxCostUsd": 0.05})
        self.assertEqual(plan["budget"], {"maxTokens": 120, "maxCostUsd": 0.05, "warnRatio": 0.8})
        code, fetched = self.request("GET", "/" + plan["id"])
        self.assertEqual(code, 200)
        self.assertEqual(fetched["budget"], plan["budget"])
        self.assertEqual(SCHED.effective_scheduled_budget(plan["conversationId"]), plan["budget"])

        # Update budget and clear budget cleanly
        upd_body = {
            "title": plan["title"],
            "instructions": plan["instructions"],
            "timing": plan["timing"],
            "target": {"projectId": None},
            "authority": {"mode": "ask", "expectedRevision": PERM.default_profile()["revision"]},
            "confirm": True,
            "expectedRevision": plan["revision"],
            "budget": {"maxTokens": 250},
        }
        code, updated = self.request("POST", "/" + plan["id"], upd_body)
        self.assertEqual(code, 200, updated)
        self.assertEqual(updated["budget"], {"maxTokens": 250, "maxCostUsd": None, "warnRatio": 0.8})
        self.assertEqual(SCHED.effective_scheduled_budget(plan["conversationId"]), updated["budget"])

        clear_body = dict(upd_body, expectedRevision=updated["revision"], budget=None)
        code, cleared = self.request("POST", "/" + plan["id"], clear_body)
        self.assertEqual(code, 200, cleared)
        self.assertNotIn("budget", cleared)
        self.assertIsNone(SCHED.effective_scheduled_budget(plan["conversationId"]))

        # Invalid budget returns 400
        bad_body = dict(clear_body, expectedRevision=cleared["revision"], budget={"maxTokens": True})
        code, err = self.request("POST", "/" + plan["id"], bad_body)
        self.assertEqual(code, 400)
        self.assertEqual(err.get("code"), "invalid_schedule_budget")

    def test_scheduled_run_enforces_budget_pauses_at_threshold_and_preserves_state_enum(self):
        PERM.change_preset({"mode": "full", "expectedRevision": 1, "confirm": True})
        plan = self.create_plan(
            authority={"mode": "full", "expectedRevision": PERM.default_profile()["revision"]},
            budget={"maxTokens": 100},
        )
        conv_id = plan["conversationId"]
        conv_dir = self.root / "runs" / conv_id
        conv_dir.mkdir(parents=True, exist_ok=True)
        self.sv.PROCS = {}

        # Case 1: Denied at threshold -> loop halts cleanly, scheduled run settles as failed + budgetExceeded=True
        captured_deny: list[dict] = []
        provider_deny = _ScriptedUsageProvider(
            [
                {"text": "定时首步输出", "tool": "echo_step", "args": {"msg": "s1"}, "usage": {"prompt_tokens": 30, "completion_tokens": 20}},
                {"text": "定时次步输出", "tool": "echo_step", "args": {"msg": "s2"}, "usage": {"prompt_tokens": 30, "completion_tokens": 20}},
                {"text": "不应执行", "usage": {"prompt_tokens": 30, "completion_tokens": 20}},
            ]
        )
        tool_runs_deny: list[int] = []
        loop_outcome_deny: dict = {}

        def _launch_deny(directory, text, **options):
            RT.register(directory, os.getpid())
            sess = Session(directory)
            with _budget_approver(conv_id, ["deny"], captured_deny):
                res = LOOP.run(
                    text,
                    provider_deny,
                    _make_echo_registry(tool_runs_deny),
                    lambda _: {"ok": True},
                    session=sess,
                    policy=Policy("workspace", root=self.root),
                    max_turns=10,
                )
            loop_outcome_deny.update(res)
            RT.update_owned(directory, state="failed", phase="finished", outcome=res["status"])
            return 200, dict(pid=os.getpid())

        status, receipt = self.request(
            "POST",
            f"/{plan['id']}/run-now",
            {"expectedRevision": plan["revision"], "requestId": "sched-budget-deny-1"},
        )
        self.assertEqual(status, 202, receipt)
        runner = SCHED.Scheduler(self.sv)
        taken = runner._take()
        self.assertEqual(taken["id"], receipt["id"])
        with patch.object(self.sv, "_continue", side_effect=_launch_deny):
            runner._dispatch(taken)
        with patch.object(RT, "identity", return_value=None):
            runner._observe(False)

        self.assertEqual(len(captured_deny), 1)
        self.assertEqual(captured_deny[0]["scope"], "scheduled_task")
        self.assertEqual(captured_deny[0]["usedTokens"], 100)
        self.assertEqual(captured_deny[0]["limitTokens"], 100)
        self.assertEqual(provider_deny.calls, 2)
        self.assertTrue(loop_outcome_deny.get("budgetExceeded"))
        self.assertIn("定时首步输出", loop_outcome_deny.get("final", ""))

        code, run_row = self.request("GET", f"/{plan['id']}/runs/{taken['id']}")
        self.assertEqual(code, 200, run_row)
        self.assertEqual(run_row["state"], "failed")
        self.assertEqual(run_row["disposition"], "error")
        self.assertTrue(run_row["budgetExceeded"])
        self.assertEqual(run_row["budgetUsage"]["totalTokens"], 100)

        # Case 2: Approved at threshold -> resumes and completes with state='completed'
        captured_allow: list[dict] = []
        provider_allow = _ScriptedUsageProvider(
            [
                {"text": "续跑首步", "tool": "echo_step", "args": {"msg": "a1"}, "usage": {"prompt_tokens": 60, "completion_tokens": 40}},
                {"text": "定时任务审批通过后完成", "usage": {"prompt_tokens": 20, "completion_tokens": 30}},
            ]
        )
        tool_runs_allow: list[int] = []

        def _launch_allow(directory, text, **options):
            (Path(directory) / "runtime.json").unlink(missing_ok=True)
            RT.register(directory, os.getpid())
            sess = Session(directory)
            with _budget_approver(conv_id, ["allow"], captured_allow):
                res = LOOP.run(
                    text,
                    provider_allow,
                    _make_echo_registry(tool_runs_allow),
                    lambda _: {"ok": True},
                    session=sess,
                    policy=Policy("workspace", root=self.root),
                    max_turns=10,
                )
            RT.update_owned(directory, state="completed", phase="finished", outcome=res["status"])
            return 200, dict(pid=os.getpid())

        status2, receipt2 = self.request(
            "POST",
            f"/{plan['id']}/run-now",
            {"expectedRevision": plan["revision"], "requestId": "sched-budget-allow-2"},
        )
        self.assertEqual(status2, 202, receipt2)
        taken2 = runner._take()
        with patch.object(self.sv, "_continue", side_effect=_launch_allow):
            runner._dispatch(taken2)
        with patch.object(RT, "identity", return_value=None):
            runner._observe(False)

        self.assertEqual(len(captured_allow), 1)
        self.assertEqual(captured_allow[0]["scope"], "scheduled_task")
        self.assertEqual(provider_allow.calls, 2)
        self.assertEqual(len(tool_runs_allow), 1)
        code2, run_row2 = self.request("GET", f"/{plan['id']}/runs/{taken2['id']}")
        self.assertEqual(code2, 200, run_row2)
        self.assertEqual(run_row2["state"], "completed")
        self.assertEqual(run_row2["disposition"], "no_action")
        self.assertEqual(run_row2["budgetUsage"]["totalTokens"], 150)
        self.assertTrue(run_row2["budgetExceeded"])


class TestSubagentDelegationBudgetIntegration(ConversationFixture, unittest.TestCase):
    def _base_spec(self, **extra):
        spec = {
            "goal": "整理子代理测试报告",
            "boundaries": "仅限当前会话资料",
            "criteria": [{"id": "c1", "text": "完成总结", "kind": "agent_check"}],
            "maxRounds": 3,
            "modelCalls": 20,
        }
        spec.update(extra)
        return spec

    def test_delegation_persists_budget_and_omitted_is_unlimited(self):
        _, thread = self.call("POST")
        ident = thread["id"]

        plain_job = DEL.create(ident, self._base_spec())
        self.assertNotIn("budget", plain_job["versions"][0]["spec"])
        self.assertIsNone(DEL.effective_subagent_budget(ident))
        self.assertIsNone(DEL.effective_subagent_budget(ident, plain_job["id"]))

        # Invalid budget rejected
        with self.assertRaises(W.Problem) as bad:
            DEL.propose(ident, plain_job["id"], self._base_spec(budget={"badField": 1}), plain_job["revision"])
        self.assertEqual(bad.exception.code, "invalid_agreement")

        # Update with valid budget and lock
        updated = DEL.propose(
            ident,
            plain_job["id"],
            self._base_spec(budget={"maxTokens": 100, "maxCostUsd": 0.02}),
            plain_job["revision"],
        )
        locked = DEL.lock(
            ident,
            plain_job["id"],
            {
                "confirm": True,
                "version": updated["pendingVersion"],
                "expectedRevision": updated["revision"],
            },
        )
        expected_budget = {"maxTokens": 100, "maxCostUsd": 0.02, "warnRatio": 0.8}
        contract = W.read(DEL.directory(plain_job["id"]) / "contract" / "done.json")
        self.assertEqual(contract["budget"], expected_budget)
        self.assertEqual(DEL.effective_subagent_budget(ident), expected_budget)
        self.assertEqual(DEL.effective_subagent_budget(ident, plain_job["id"]), expected_budget)

        # Unconfirmed draft changing budget must NOT override locked active budget
        DEL.propose(
            ident,
            plain_job["id"],
            self._base_spec(budget={"maxTokens": 999999}),
            locked["revision"],
        )
        self.assertEqual(DEL.effective_subagent_budget(ident), expected_budget)

    def test_child_subagent_inherits_delegation_budget_and_pauses_at_threshold(self):
        PERM.change_preset({"mode": "full", "expectedRevision": 1, "confirm": True})
        _, parent = self.call("POST")
        parent_id = parent["id"]
        job = DEL.create(parent_id, self._base_spec(budget={"maxTokens": 100}))
        DEL.lock(
            parent_id,
            job["id"],
            {"confirm": True, "version": job["pendingVersion"], "expectedRevision": job["revision"]},
        )

        # Register a real parent run and a child subtask conversation inheriting from parent_id
        parent_dir = self.root / "runs" / parent_id
        parent_dir.mkdir(parents=True, exist_ok=True)
        parent_run_id = RT.register(parent_dir, os.getpid())["run_id"]
        PERM.freeze(parent_run_id, parent_id)

        child_id = "subchild-" + uuid.uuid4().hex[:12]
        task_id = uuid.uuid4().hex
        W.change_registry(
            lambda reg: reg["threads"].__setitem__(
                child_id,
                {
                    "id": child_id,
                    "title": "子代理执行",
                    "projectless": True,
                    "subtaskOf": {"parentId": parent_id, "taskId": task_id, "runId": parent_run_id},
                },
            )
        )
        self.assertEqual(
            DEL.effective_subagent_budget(child_id),
            {"maxTokens": 100, "maxCostUsd": None, "warnRatio": 0.8},
        )

        # Run 1: Child hits inherited subagent budget and user DENIES
        child_dir = self.root / "runs" / child_id
        child_dir.mkdir(parents=True, exist_ok=True)
        RT.register(child_dir, os.getpid())
        child_sess = Session(child_dir)

        captured_deny: list[dict] = []
        provider_deny = _ScriptedUsageProvider(
            [
                {"text": "子代理阶段一结果", "tool": "echo_step", "args": {"msg": "c1"}, "usage": {"prompt_tokens": 50, "completion_tokens": 50}},
                {"text": "不应调用", "usage": {"prompt_tokens": 20, "completion_tokens": 20}},
            ]
        )
        tool_runs_deny: list[int] = []
        with _budget_approver(child_id, ["deny"], captured_deny):
            res_deny = LOOP.run(
                "执行子代理任务",
                provider_deny,
                _make_echo_registry(tool_runs_deny),
                lambda _: {"ok": True},
                session=child_sess,
                policy=Policy("workspace", root=self.root),
                max_turns=5,
            )

        self.assertEqual(len(captured_deny), 1)
        self.assertEqual(captured_deny[0]["scope"], "subagent")
        self.assertEqual(captured_deny[0]["metric"], "tokens")
        self.assertEqual(captured_deny[0]["usedTokens"], 100)
        self.assertEqual(captured_deny[0]["limitTokens"], 100)
        self.assertEqual(res_deny["status"], "budget")
        self.assertTrue(res_deny["budgetExceeded"])
        self.assertEqual(provider_deny.calls, 1)
        self.assertEqual(len(tool_runs_deny), 0)
        self.assertIn("子代理阶段一结果", res_deny["final"])

        # Run 2: Child hits inherited subagent budget and user APPROVES -> completes cleanly
        (child_dir / "runtime.json").unlink(missing_ok=True)
        RT.register(child_dir, os.getpid())
        child_sess2 = Session(child_dir)
        captured_allow: list[dict] = []
        provider_allow = _ScriptedUsageProvider(
            [
                {"text": "子代理重试阶段一", "tool": "echo_step", "args": {"msg": "c1"}, "usage": {"prompt_tokens": 60, "completion_tokens": 40}},
                {"text": "子代理已获批准并完成交付", "usage": {"prompt_tokens": 20, "completion_tokens": 20}},
            ]
        )
        tool_runs_allow: list[int] = []
        with _budget_approver(child_id, ["allow"], captured_allow):
            res_allow = LOOP.run(
                "执行子代理任务",
                provider_allow,
                _make_echo_registry(tool_runs_allow),
                lambda _: {"ok": True},
                session=child_sess2,
                policy=Policy("workspace", root=self.root),
                max_turns=5,
            )

        self.assertEqual(len(captured_allow), 1)
        self.assertEqual(captured_allow[0]["scope"], "subagent")
        self.assertEqual(res_allow["status"], "success")
        self.assertTrue(res_allow["budgetApproved"])
        self.assertFalse(res_allow["budgetExceeded"])
        self.assertEqual(provider_allow.calls, 2)
        self.assertEqual(len(tool_runs_allow), 1)
        self.assertEqual(res_allow["final"], "子代理已获批准并完成交付")


if __name__ == "__main__":
    unittest.main(verbosity=2)
