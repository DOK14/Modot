"""A real context-summary request is part of the active run's token bill and trace."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from loop import context_manager, cost, loop, runtime
from loop.context_inspection import request_owner
from loop.policy import Policy
from loop.provider import Reply
from loop.session import Session
from tests.test_m4_4_cost_budget import _ScriptedUsageProvider, _budget_approver, _make_echo_registry
from tools import test_context_capacity_repair as fixtures


class CompactionBudgetTests(unittest.TestCase):
    def test_writeback_prices_the_actual_fallback_reply(self):
        from loop import project_delivery
        from loop.provider import FallbackProvider, ProviderError

        class Offline:
            model = "first"
            def chat(self, messages, tools, should_stop=None):
                raise ProviderError("local", "server")

        usage = {"prompt_tokens": 9000, "completion_tokens": 1000,
                 "prompt_tokens_details": {"cached_tokens": 8200, "cache_creation_tokens": 70}}
        backup = _ScriptedUsageProvider([dict(text="done", usage=usage)], model="second")
        chain = FallbackProvider([Offline(), backup], quiet=True)
        events = []
        project_delivery.close_answer(chain, "local", "local", [dict(state="published")], "receipt",
                                      can_request=True, stop=lambda: False, review=None,
                                      record=lambda kind, **kw: events.append(dict(act=kind, **kw)), turn=1)
        self.assertEqual((len(chain.switches), backup.calls), (1, 1))
        self.assertEqual(events[0]["model"], "second")
        self.assertEqual(events[0]["prompt_cache_hit_tokens"], 8200)
        self.assertEqual(events[0]["prompt_cache_write_tokens"], 70)

    def test_summary_and_main_reply_charge_before_tool_and_have_distinct_spans(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "HARNESS_DATA": str(root), "HARNESS_PRICES": str(root / "prices.json"), "HARNESS_OTLP_ENDPOINT": "",
        }))
        directory = root / "runs" / "summary-budget"
        directory.mkdir(parents=True)
        runtime.register(directory, os.getpid())
        session = Session(directory)
        case = fixtures.ContextCapacityRepair()
        case.setUp()
        self.addCleanup(case.doCleanups)
        usage = {"prompt_tokens": 90, "completion_tokens": 10, "total_tokens": 100}
        summary = self.enterContext(patch.object(case.provider, "chat", return_value=Reply(fixtures.SUMMARY, usage=usage)))

        class CompressOnce(_ScriptedUsageProvider):
            def chat(self, *args, **kwargs):
                if self.calls == 0:
                    # Use the working-view path, including actual summary projection, event and checkpoint.
                    with patch("loop.memory_runtime.prepare_body", side_effect=lambda s, r, b: b), \
                            patch.multiple(session, executor_core=object(), task_input={"id": "task"},
                                           request_context_limit=131072, run_id=session.owned_run_id(), create=True), \
                            request_owner(session, "executor"):
                        context_manager.prepare(case.provider, case.nested_receipts(), limit_evidence={
                            "kind": "provider_usage", "inputTokens": 131073, "limit": 131072,
                        })
                return super().chat(*args, **kwargs)

        provider = CompressOnce([
            {"text": "partial", "tool": "echo_step", "usage": {"prompt_tokens": 4, "completion_tokens": 2}},
            {"text": "unexpected", "usage": {"prompt_tokens": 4, "completion_tokens": 2}},
        ])
        calls, approvals = [], []
        with _budget_approver(directory.name, ["deny"], approvals):
            result = loop.run("local", provider, _make_echo_registry(calls), lambda _: {"ok": True},
                              session=session, policy=Policy("workspace", root=root), session_budget={"maxTokens": 100})

        self.assertEqual(summary.call_count, 1, result.get("why"))
        self.assertEqual((provider.calls, calls, result["budgetUsage"]["totalTokens"], result["budgetExceeded"]),
                         (1, [], 106, True))
        self.assertEqual(result["status"], "budget")
        self.assertIn("partial", result["final"])
        self.assertEqual([action["usedTokens"] for action in approvals], [106])
        self.assertEqual(cost.summarize_usage_cost(directory)["totalTokens"], 106)
        spans = [json.loads(line) for path in (directory / "observability").glob("*.jsonl")
                 for line in path.read_text(encoding="utf-8").splitlines()]
        done = {s["spanId"]: s for s in spans if s["endMs"] is not None}
        models = [s for s in done.values() if s["kind"] == "model_call"]
        self.assertCountEqual([s["attributes"]["prompt_tokens"] for s in models], [90, 4])
        self.assertCountEqual([done[s["parentSpanId"]]["kind"] for s in models], ["turn", "compaction"])
        self.assertFalse(any(s["kind"] == "tool_call" for s in spans))

    def _resume_settled_project(self, limit):
        from types import SimpleNamespace
        from loop.provider import Msg

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "HARNESS_DATA": str(root), "HARNESS_PRICES": str(root / "prices.json"), "HARNESS_OTLP_ENDPOINT": "",
        }))
        directory = root / "runs" / "resume-writeback"
        directory.mkdir(parents=True)
        runtime.register(directory, os.getpid())
        session = Session(directory)
        # A previous process saved the filesystem receipt but never published its answer.
        session.restart_run = "previous-run"
        session.emit("llm", run_id=session.restart_run, turn=1, prompt_tokens=99, completion_tokens=1)
        receipt = [{"state": "published", "paths": ["result.txt"]}]
        session.save(projectWritebackRunId=session.restart_run, projectWriteback=receipt,
                     projectWritebackBoundary={"status": "success", "turns": 1})
        provider = _ScriptedUsageProvider([{"text": "done", "usage": {"prompt_tokens": 9, "completion_tokens": 1}}])
        approvals, tools = [], []
        core = SimpleNamespace(root=root, finish=lambda *args: None)
        with _budget_approver(directory.name, ["deny"], approvals), \
                patch("loop.project_task_view.settle") as settle:
            result = loop.run("local", provider, _make_echo_registry(tools), lambda _: {"ok": True},
                              session=session, resume_msgs=[Msg("user", "local")], executor_only=True,
                              execution_core=core, policy=Policy("workspace", root=root), max_turns=4,
                              session_budget={"maxTokens": limit})
        settle.assert_not_called()
        self.assertEqual(tools, [])
        self.assertEqual(session.load()["projectWriteback"], receipt)
        spans = [json.loads(line) for path in (directory / "observability").glob("*.jsonl")
                 for line in path.read_text(encoding="utf-8").splitlines()]
        done = {s["spanId"]: s for s in spans if s["endMs"] is not None}
        return result, provider.calls, [a["usedTokens"] for a in approvals], done, session

    def test_resume_writeback_asks_before_spending_over_session_budget(self):
        result, calls, approvals, done, session = self._resume_settled_project(100)
        self.assertEqual((calls, approvals, result["budgetExceeded"]), (0, [100], True), result.get("why"))
        self.assertEqual(result["status"], "budget")
        self.assertIn("已写回项目", result["final"])
        self.assertEqual(cost.summarize_usage_cost(session.dir)["totalTokens"], 100)
        self.assertFalse(any(s["kind"] == "model_call" for s in done.values()))

    def test_resume_writeback_has_its_own_turn_and_single_charge(self):
        result, calls, approvals, done, session = self._resume_settled_project(200)
        self.assertEqual((result["status"], result["turns"], calls, approvals), ("success", 2, 1, []), result.get("why"))
        self.assertEqual(result["budgetUsage"]["totalTokens"], 10)
        self.assertEqual(cost.summarize_usage_cost(session.dir)["totalTokens"], 110)
        self.assertEqual([e["turn"] for e in session.events() if e["act"] == "llm"], [1, 2])
        self.assertEqual([s["attributes"]["turn"] for s in done.values() if s["kind"] == "turn"], [2])
        model, = (s for s in done.values() if s["kind"] == "model_call")
        turn = done[model["parentSpanId"]]
        self.assertEqual((model["name"], turn["kind"], done[turn["parentSpanId"]]["kind"]),
                         ("project_writeback", "turn", "run"))
