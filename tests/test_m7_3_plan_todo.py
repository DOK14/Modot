"""Comprehensive tests for Batch 21 M7-3: Visible Plan / Todo Tool, Compaction & Subagent Preservation, and M3-4 Ablation."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bench.agent_eval import (
    AgentEvalReport,
    compare_plan_tool_ablation,
    render_agent_markdown,
    run_agent_eval,
)
from loop import context_manager as CM
from loop import delegations as D
from loop import loop as LOOP
from loop import plan_todo as PLAN
from loop.context_inspection import active_request
from loop.policy import Policy
from loop.provider import Msg, Reply
from loop.session import Session
from loop.tools import Registry, Tool


class _ScriptedProvider:
    """Deterministic multi-turn mock provider that records seen schemas & messages."""

    supports_stream = False

    def __init__(self, replies: list[Reply]) -> None:
        self._replies = list(replies)
        self.calls: list[tuple[list[Msg], list[dict]]] = []
        self.model = "mock-plan-model"
        self.base_url = "http://127.0.0.1:1/mock"
        self.api_key = ""

    def chat(self, messages, tools, should_stop=None) -> Reply:
        self.calls.append((list(messages), list(tools or [])))
        if not self._replies:
            return Reply(text="done", tool_calls=[], usage={"prompt_tokens": 120, "completion_tokens": 20})
        return self._replies.pop(0)


class TestPlanTodoCore(unittest.TestCase):
    def test_update_replace_upsert_revisioning_and_contract(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m73-core-") as td:
            session_dir = Path(td) / "runs" / "sess-alpha"
            session_dir.mkdir(parents=True)

            empty = PLAN.get_plan(session_dir)
            self.assertEqual(empty["ok"], True)
            self.assertEqual(empty["sessionId"], "sess-alpha")
            self.assertEqual(empty["items"], [])
            self.assertEqual(empty["revision"], 0)
            self.assertEqual(
                empty["summary"],
                {"total": 0, "done": 0, "inProgress": 0, "pending": 0, "blocked": 0, "percent": 0},
            )
            self.assertEqual(empty["updatedAt"], 0.0)

            events: list[dict] = []
            r1 = PLAN.update_plan(
                session_dir,
                [
                    {"id": "s1", "title": "Inspect\tmodule\nfiles", "status": "done"},
                    {"id": "s2", "title": "Patch bug", "status": "in_progress", "note": "Check edge cases"},
                    {"title": "Run regression tests", "status": "pending"},
                ],
                emit=lambda act, **kw: events.append({"act": act, **kw}),
                run_id="run001",
                turn=1,
            )
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["revision"], 1)
            self.assertEqual(r1["items"][0]["title"], "Inspect module files")
            self.assertEqual(r1["items"][2]["id"], "step-3")
            self.assertEqual(r1["summary"], {"total": 3, "done": 1, "inProgress": 1, "pending": 1, "blocked": 0, "percent": 33})
            self.assertIn("[ACTIVE PLAN rev=1]", r1["checklist"])
            self.assertGreater(r1["updatedAt"], 0.0)
            self.assertTrue((session_dir / "plan.json").is_file())
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["act"], "plan_updated")
            self.assertEqual(events[0]["revision"], 1)
            self.assertEqual(events[0]["turn"], 1)

            # Upsert updates s2 and appends s4 without losing s1 / step-3
            r2 = PLAN.update_plan(
                session_dir,
                [
                    {"id": "s2", "title": "Patch bug", "status": "done", "note": "Fixed rounding"},
                    {"id": "s4", "title": "Document fix", "status": "blocked", "note": "Waiting on spec"},
                ],
                mode="upsert",
                emit=lambda act, **kw: events.append({"act": act, **kw}),
            )
            self.assertEqual(r2["revision"], 2)
            self.assertEqual([it["id"] for it in r2["items"]], ["s1", "s2", "step-3", "s4"])
            self.assertEqual(r2["summary"], {"total": 4, "done": 2, "inProgress": 0, "pending": 1, "blocked": 1, "percent": 50})

            # Shared contract lookup by Path AND by workbench session_id
            with mock.patch.dict(os.environ, {"HARNESS_DATA": td}):
                by_path = PLAN.get_plan(session_dir)
                by_sid = PLAN.get_plan("sess-alpha")
            self.assertEqual(by_path["revision"], 2)
            self.assertEqual(by_sid["revision"], 2)
            self.assertEqual(by_sid["sessionId"], "sess-alpha")
            self.assertEqual(by_sid["items"], by_path["items"])
            self.assertEqual(
                set(by_sid.keys()),
                {"ok", "sessionId", "items", "revision", "summary", "updatedAt"},
            )

    def test_validation_limits_and_path_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m73-val-") as td:
            sdir = Path(td) / "sess-val"
            # > 50 items rejected
            too_many = [{"id": f"i{i}", "title": f"Step {i}", "status": "pending"} for i in range(51)]
            with self.assertRaises(ValueError):
                PLAN.update_plan(sdir, too_many)
            # Exactly 50 items allowed
            ok50 = PLAN.update_plan(sdir, too_many[:50])
            self.assertEqual(ok50["summary"]["total"], 50)
            # Empty title rejected
            with self.assertRaises(ValueError):
                PLAN.update_plan(sdir, [{"id": "x", "title": "   ", "status": "pending"}])
            # Invalid status rejected
            with self.assertRaises(ValueError):
                PLAN.update_plan(sdir, [{"id": "x", "title": "Valid", "status": "unknown_state"}])
            # Path traversal session_id rejected
            with self.assertRaises(ValueError):
                PLAN.resolve_session_dir("..evil")

    def test_get_plan_reconstructs_from_events_and_prefers_newer_revision(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m73-events-") as td:
            sdir = Path(td) / "sess-ev"
            sdir.mkdir()
            ev_list = [
                {"act": "say", "text": "hello"},
                {
                    "act": "plan_updated",
                    "sessionId": "sess-ev",
                    "revision": 1,
                    "items": [{"id": "a", "title": "First", "status": "in_progress"}],
                    "updatedAt": 100.0,
                },
                {
                    "act": "plan_updated",
                    "sessionId": "sess-ev",
                    "revision": 3,
                    "items": [
                        {"id": "a", "title": "First", "status": "done"},
                        {"id": "b", "title": "Second", "status": "pending"},
                    ],
                    "updatedAt": 200.0,
                },
            ]
            # 1. Explicit events list with no plan.json on disk
            from_mem = PLAN.get_plan(sdir, events=ev_list)
            self.assertEqual(from_mem["revision"], 3)
            self.assertEqual(from_mem["summary"]["percent"], 50)

            # 2. Written to events.jsonl with older plan.json (rev 1) -> picks rev 3 from events.jsonl
            PLAN.update_plan(sdir, [{"id": "a", "title": "First", "status": "pending"}])
            (sdir / "events.jsonl").write_text(
                "\n".join(json.dumps(e, ensure_ascii=False) for e in ev_list) + "\n",
                encoding="utf-8",
            )
            merged = PLAN.get_plan(sdir)
            self.assertEqual(merged["revision"], 3)
            self.assertEqual(merged["summary"]["done"], 1)


class TestNativeLoopPlanTools(unittest.TestCase):
    def test_native_loop_executes_update_and_get_plan_and_emits_events(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m73-loop-") as td:
            root = Path(td)
            session_dir = root / "runs" / "sess-loop-1"
            session = Session(session_dir)

            caller_reg = Registry()
            caller_reg.add(
                Tool(
                    name="echo_note",
                    description="Echo text",
                    parameters={"type": "object", "properties": {"msg": {"type": "string"}}, "required": ["msg"]},
                    fn=lambda msg: {"ok": True, "echo": msg},
                    zone="offflow",
                    readonly=True,
                    kind="read",
                )
            )
            before_names = list(caller_reg.names())

            provider = _ScriptedProvider([
                Reply(
                    text="Starting plan.",
                    tool_calls=[
                        {
                            "id": "tc_1",
                            "name": "update_plan",
                            "args": {
                                "items": [
                                    {"id": "p1", "title": "Analyze module", "status": "in_progress"},
                                    {"id": "p2", "title": "Apply fix", "status": "pending"},
                                    {"id": "p3", "title": "Verify tests", "status": "pending"},
                                ]
                            },
                        }
                    ],
                ),
                Reply(
                    text="Advancing checklist.",
                    tool_calls=[
                        {
                            "id": "tc_2",
                            "name": "update_plan",
                            "args": {
                                "mode": "upsert",
                                "items": [
                                    {"id": "p1", "title": "Analyze module", "status": "done"},
                                    {"id": "p2", "title": "Apply fix", "status": "done", "note": "Updated helper"},
                                    {"id": "p3", "title": "Verify tests", "status": "in_progress"},
                                ],
                            },
                        },
                        {"id": "tc_3", "name": "get_plan", "args": {}},
                    ],
                ),
                Reply(text="All planned steps verified cleanly.", tool_calls=[]),
            ])

            # Even in readonly policy mode, update_plan & get_plan execute cleanly without approval block
            res = LOOP.run(
                "Execute multi-step task with visible plan",
                provider,
                caller_reg,
                verify=lambda: {"ok": True, "reason": "ok"},
                system="You are a careful coding agent.",
                max_turns=6,
                session=session,
                policy=Policy("readonly", root=root),
            )
            self.assertEqual(res["status"], "success")
            # Caller registry must NOT be mutated
            self.assertEqual(caller_reg.names(), before_names)
            # Provider received update_plan and get_plan tool schemas
            seen_tool_names = {t["name"] for t in provider.calls[0][1]}
            self.assertIn("update_plan", seen_tool_names)
            self.assertIn("get_plan", seen_tool_names)

            # Live plan_updated events recorded in both actions and events.jsonl
            plan_events = [a for a in res["actions"] if a.get("act") == "plan_updated"]
            self.assertEqual(len(plan_events), 2)
            self.assertEqual([e["revision"] for e in plan_events], [1, 2])
            self.assertEqual(plan_events[1]["summary"]["done"], 2)
            self.assertEqual(plan_events[1]["summary"]["percent"], 67)

            persisted = PLAN.get_plan(session_dir)
            self.assertEqual(persisted["revision"], 2)
            self.assertEqual(persisted["summary"]["done"], 2)
            self.assertEqual(persisted["items"][1]["note"], "Updated helper")

            # Verify events.jsonl also holds plan_updated lines
            disk_lines = [
                json.loads(ln)
                for ln in (session_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
                if '"plan_updated"' in ln
            ]
            self.assertEqual(len(disk_lines), 2)

    def test_sessionless_loop_supports_plan_tools_in_memory(self) -> None:
        reg = Registry()
        provider = _ScriptedProvider([
            Reply(
                text="",
                tool_calls=[
                    {
                        "id": "tc_m1",
                        "name": "update_plan",
                        "args": {"items": [{"id": "m1", "title": "Single step", "status": "done"}]},
                    }
                ],
            ),
            Reply(text="", tool_calls=[{"id": "tc_m2", "name": "get_plan", "args": {}}]),
            Reply(text="Finished.", tool_calls=[]),
        ])
        res = LOOP.run(
            "Sessionless check",
            provider,
            reg,
            verify=lambda: {"ok": True},
            max_turns=5,
            session=None,
        )
        self.assertEqual(res["status"], "success")
        plan_events = [a for a in res["actions"] if a.get("act") == "plan_updated"]
        self.assertEqual(len(plan_events), 1)
        self.assertEqual(plan_events[0]["summary"]["percent"], 100)


class TestCompactionPlanPreservation(unittest.TestCase):
    def _build_long_conversation_with_plan(self, session_dir: Path) -> tuple[dict, dict]:
        plan = PLAN.update_plan(
            session_dir,
            [
                {"id": "step_a", "title": "Audit database schema", "status": "done"},
                {"id": "step_b", "title": "Migrate pagination index", "status": "in_progress", "note": "Keep backwards compatibility"},
                {"id": "step_c", "title": "Run full regression suite", "status": "pending"},
            ],
        )
        messages: list[dict] = [
            {"role": "system", "content": "You are a disciplined software engineer."},
            {"role": "user", "content": "Complete the migration safely."},
            {
                "role": "assistant",
                "content": "Recording execution plan.",
                "tool_calls": [
                    {
                        "id": "call_plan",
                        "type": "function",
                        "function": {"name": "update_plan", "arguments": json.dumps({"items": plan["items"]})},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_plan", "content": json.dumps(plan, ensure_ascii=False)},
        ]
        # Add 6 noisy completed tool groups so the plan call falls far outside keep_tools=1
        for i in range(1, 7):
            cid = f"call_noise_{i}"
            messages.append({
                "role": "assistant",
                "content": f"Reading diagnostic chunk {i}.",
                "tool_calls": [
                    {"id": cid, "type": "function", "function": {"name": "read_log", "arguments": json.dumps({"chunk": i})}}
                ],
            })
            messages.append({
                "role": "tool",
                "tool_call_id": cid,
                "content": json.dumps({
                    "ok": True,
                    "chunk": i,
                    "text": ("verbose diagnostic output line " * 120),
                    "_harnessEvidence": {"actionId": f"act_{i}", "runId": "a" * 32, "role": "executor"},
                }),
            })
        return {"messages": messages, "tools": []}, plan

    def test_indexed_and_evidence_compaction_preserve_active_plan_without_duplication(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m73-compact-") as td:
            sdir = Path(td) / "sess-compact"
            body, plan = self._build_long_conversation_with_plan(sdir)

            # 1. Indexed compaction (checkpoint_id set) WITHOUT session object (extracted from history)
            compacted, handoff = CM.candidate(body, keep_tools=1, checkpoint_id="ckpt0001")
            CM.validate_pairs(compacted["messages"])
            joined = "\n".join(str(m.get("content") or "") for m in compacted["messages"])
            self.assertIn(f"[ACTIVE PLAN rev={plan['revision']}]", joined)
            self.assertIn("step_b: Migrate pagination index", joined)
            self.assertIn("step_c: Run full regression suite", joined)
            self.assertEqual(handoff["activePlan"]["revision"], plan["revision"])
            self.assertEqual(handoff["activePlan"]["summary"]["done"], 1)

            # 2. Second compaction pass over already-compacted messages must NOT duplicate anchor
            compacted2, _ = CM.candidate(compacted, keep_tools=1, checkpoint_id="ckpt0002")
            CM.validate_pairs(compacted2["messages"])
            anchor_msgs = [m for m in compacted2["messages"] if PLAN.is_plan_anchor_message(m)]
            self.assertEqual(len(anchor_msgs), 1)
            self.assertIn("step_c: Run full regression suite", anchor_msgs[0]["content"])

            # 3. Portable evidence-index compaction (checkpoint_id=None) also preserves active plan
            ev_compacted, ev_handoff = CM.candidate(body, keep_tools=1, checkpoint_id=None)
            CM.validate_pairs(ev_compacted["messages"])
            ev_anchors = [m for m in ev_compacted["messages"] if PLAN.is_plan_anchor_message(m)]
            self.assertEqual(len(ev_anchors), 1)
            self.assertEqual(ev_handoff["activePlan"]["revision"], 1)

    def test_prepare_and_adopt_preserve_active_plan_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m73-prepare-") as td:
            sdir = Path(td) / "sess-prep"
            session = Session(sdir)
            session.run_id = "b" * 32
            session.context_compaction_enabled = True
            body, plan = self._build_long_conversation_with_plan(sdir)
            working = [Msg.load(m) for m in body["messages"]]
            wire_body = {"messages": [m.to_dict() for m in working], "tools": []}

            provider = _ScriptedProvider([])
            req_body = CM.RequestBody(wire_body, {})
            token = active_request.set((session, "executor"))
            try:
                compacted = CM.prepare(
                    provider,
                    req_body,
                    limit_evidence={"kind": "api_context_limit", "inputTokens": 99999, "limit": 8000},
                    keep_tools=1,
                )
            finally:
                active_request.reset(token)

            anchors = [m for m in compacted["messages"] if PLAN.is_plan_anchor_message(m)]
            self.assertEqual(len(anchors), 1)
            self.assertIn(f"[ACTIVE PLAN rev={plan['revision']}]", anchors[0]["content"])
            self.assertIn("step_c: Run full regression suite", anchors[0]["content"])

            # Adopting compacted history back into working Msg list must succeed cleanly
            adopted = CM.adopt(session, "executor", working)
            self.assertTrue(adopted)
            self.assertEqual(LOOP.pairing_errors(working), [])

    def test_compaction_without_plan_adds_zero_anchors(self) -> None:
        body = {
            "messages": [
                {"role": "system", "content": "Base rules."},
                {"role": "user", "content": "Explain module structure."},
                {"role": "assistant", "content": "Checking files."},
            ],
            "tools": [],
        }
        compacted, handoff = CM.candidate(body, keep_tools=1, checkpoint_id="ckpt_noplan")
        self.assertNotIn("activePlan", handoff)
        self.assertEqual([m for m in compacted["messages"] if PLAN.is_plan_anchor_message(m)], [])


class TestDelegationSubagentPlanPreservation(unittest.TestCase):
    def test_delegation_handoff_and_subagent_preserve_parent_plan(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m73-deleg-") as td:
            root = Path(td)
            parent_dir = root / "runs" / "parent-sess"
            child_dir = root / "runs" / "child-sess"
            parent_dir.mkdir(parents=True)
            child_dir.mkdir(parents=True)

            parent_plan = PLAN.update_plan(
                parent_dir,
                [
                    {"id": "t1", "title": "Design API contract", "status": "done"},
                    {"id": "t2", "title": "Delegate parser audit", "status": "in_progress"},
                    {"id": "t3", "title": "Integrate final changes", "status": "pending"},
                ],
            )

            with mock.patch.dict(os.environ, {"HARNESS_DATA": str(root)}):
                # 1. Continuous delegation controller handoff payload forwards inheritedPlan
                contract = {"version": "v1", "goal": "Ship feature"}
                delegation_val = {"progress": []}
                payload = D.build_delegation_handoff_payload(
                    "parent-sess", "a" * 32, contract, delegation_val, {"criteria": []}, answer=None
                )
                self.assertIn("inheritedPlan", payload)
                self.assertEqual(payload["inheritedPlan"]["revision"], parent_plan["revision"])
                self.assertEqual(len(payload["inheritedPlan"]["items"]), 3)
                self.assertTrue(payload["inheritedPlan"]["readonly"])
                self.assertIn("t3: Integrate final changes", payload["inheritedPlan"]["anchor"])

                # controller_material parses inheritedPlan cleanly
                prompt = D.CONTROLLER_PROMPT + json.dumps(payload, ensure_ascii=False)
                parsed = D.controller_material(prompt, "a" * 32)
                self.assertEqual(parsed["inheritedPlan"]["revision"], parent_plan["revision"])

                # 2. Subagent context forwarding writes inherited-plan.json to child without mutating parent
                sub_ctx = D.prepare_subagent_plan_context(parent_dir, child_dir, base_context={"role": "subagent"})
                self.assertEqual(sub_ctx["inheritedPlan"]["revision"], 1)
                self.assertIn("[ACTIVE PLAN rev=1]", sub_ctx["inheritedPlanAnchor"])
                self.assertTrue((child_dir / PLAN.INHERITED_PLAN_FILENAME).is_file())

                # Child subagent executes its own loop and updates its OWN plan.json
                child_session = Session(child_dir)
                child_provider = _ScriptedProvider([
                    Reply(
                        text="",
                        tool_calls=[
                            {
                                "id": "child_tc1",
                                "name": "update_plan",
                                "args": {"items": [{"id": "c1", "title": "Child audit subtask", "status": "done"}]},
                            }
                        ],
                    ),
                    Reply(text="Child audit complete.", tool_calls=[]),
                ])
                child_res = LOOP.run(
                    "Audit parser",
                    child_provider,
                    Registry(),
                    verify=lambda: {"ok": True},
                    max_turns=4,
                    session=child_session,
                )
                self.assertEqual(child_res["status"], "success")
                self.assertEqual(PLAN.get_plan(child_dir)["items"][0]["id"], "c1")

                # 3. Parent plan remains completely intact after child finishes
                preserved = D.finalize_subagent_plan_preservation(parent_dir, sub_ctx["inheritedPlan"])
                self.assertTrue(preserved["ok"])
                self.assertTrue(preserved["preserved"])
                self.assertFalse(preserved["restored"])
                self.assertEqual(preserved["parentRevision"], parent_plan["revision"])
                self.assertEqual(preserved["itemCount"], 3)
                parent_after = PLAN.get_plan(parent_dir)
                self.assertEqual(parent_after["items"], parent_plan["items"])

                # 4. If parent plan.json were unexpectedly missing, finalize restores from snapshot
                (parent_dir / PLAN.PLAN_FILENAME).unlink()
                recovered = D.finalize_subagent_plan_preservation(parent_dir, sub_ctx["inheritedPlan"])
                self.assertTrue(recovered["restored"])
                self.assertEqual(PLAN.get_plan(parent_dir)["items"], parent_plan["items"])


class TestM34PlanToolAblation(unittest.TestCase):
    def test_m34_multi_step_ablation_proves_measurable_gain_with_plan_tool(self) -> None:
        ablation = compare_plan_tool_ablation(
            categories=("multi_step_iterative",),
            mode="mock",
            timestamp="2026-12-30T00:00:00Z",
        )
        with_rep: AgentEvalReport = ablation["with_plan"]
        without_rep: AgentEvalReport = ablation["without_plan"]

        self.assertTrue(with_rep.with_plan_tool)
        self.assertFalse(without_rep.with_plan_tool)

        with_cat = with_rep.by_category["multi_step_iterative"]
        without_cat = without_rep.by_category["multi_step_iterative"]

        # With visible plan tool enabled: 6/6 pass, 0 forgotten steps, plan survives compaction
        self.assertEqual(with_cat["total"], 6)
        self.assertEqual(with_cat["passed"], 6)
        self.assertEqual(with_cat["pass_rate"], 1.0)
        self.assertEqual(with_cat["avg_score"], 1.0)
        self.assertEqual(ablation["forgotten_steps_with_plan"], 0)
        for res in with_rep.results:
            self.assertTrue(res.metrics.get("plan_survived_compaction"))
            self.assertEqual(res.metrics.get("plan_completion_pct"), 100)
            self.assertEqual(res.metrics.get("forgotten_steps"), 0)

        # Without visible plan tool: measurable drop in pass rate & avg score due to forgotten steps
        self.assertLess(without_cat["pass_rate"], with_cat["pass_rate"])
        self.assertLess(without_cat["avg_score"], with_cat["avg_score"])
        self.assertGreaterEqual(ablation["pass_rate_delta"], 0.5)
        self.assertGreaterEqual(ablation["avg_score_delta"], 0.4)
        self.assertGreater(ablation["forgotten_steps_without_plan"], 0)

        # Serialization & Markdown round-trip preserve with_plan_tool flag cleanly
        rt = AgentEvalReport.from_json(without_rep.to_json())
        self.assertFalse(rt.with_plan_tool)
        md = render_agent_markdown(with_rep, comparison=ablation["comparison"])
        self.assertIn("Plan Tool Enabled", md)

        # Default run_agent_eval() keeps 100% backward compatibility (with_plan_tool=True)
        default_full = run_agent_eval(mode="mock", timestamp="2026-12-30T00:01:00Z")
        self.assertTrue(default_full.with_plan_tool)
        self.assertEqual(default_full.summary["passed"], 18)
        self.assertEqual(default_full.summary["pass_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
