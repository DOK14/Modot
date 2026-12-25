#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安全脱敏、MCP 存活校验、多会话编排、子任务清理与 SQLite WAL 综合回归测试。"""
from __future__ import annotations

import builtins
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import (  # noqa: E402
    agent_gateway,
    cli_engines,
    context_archive,
    control as CTRL,
    evidence_redaction,
    human_actions,
    leaks,
    modot_mcp_server as MCP,
    operations,
    permissions,
    projects,
    runtime as RT,
    scheduled_tasks,
    shared_conversations as SC,
    subtasks,
    workbench as W,
)
from loop.engines import common as engine_common, mcp_bridge  # noqa: E402
from loop.filelock import atomic_json  # noqa: E402
from loop.tools import reset_call, set_call  # noqa: E402


class _FakeServer:
    def __init__(self, runs_root: Path):
        self.runs_root = runs_root
        self.PROCS: dict[str, object] = {}

    def _resolve_sid(self, sid: str) -> Path | None:
        if not sid:
            return None
        d = self.runs_root / sid
        return d if d.is_dir() else None


class _IsolatedHarnessCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.data_root = self.base / "data"
        self.runs_root = self.data_root / "runs"
        self.runs_root.mkdir(parents=True, exist_ok=True)
        self.sv = _FakeServer(self.runs_root)

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HARNESS_DATA_ROOT": str(self.data_root),
                "HARNESS_CLI_ENGINES": str(self.data_root / "cli_engines.json"),
            },
            clear=False,
        )
        self._env_patch.start()
        self._p_data = mock.patch.object(W.P, "data_root", return_value=self.data_root)
        self._p_data.start()
        self._p_rv = mock.patch(
            "loop.code_service.RuntimeView._resolve_sid",
            side_effect=lambda sid: self.sv._resolve_sid(sid),
        )
        self._p_rv.start()

    def tearDown(self) -> None:
        self._p_rv.stop()
        self._p_data.stop()
        self._env_patch.stop()
        self._tmp.cleanup()

    def make_thread(
        self,
        ident: str,
        *,
        title: str = "Chat",
        project_id: str | None = None,
        extra: dict | None = None,
    ) -> Path:
        ws_dir = self.base / f"ws-{ident}"
        ws_dir.mkdir(parents=True, exist_ok=True)
        ws = W.register(str(ws_dir))
        run_dir = self.runs_root / ident
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "session.json").write_text(json.dumps({"msgs": []}), encoding="utf-8")

        def _add(reg: dict) -> None:
            reg.setdefault("threads", {})[ident] = {
                "id": ident,
                "title": title,
                "workspaceId": ws["id"],
                "projectId": project_id,
                "projectless": True,
                "created": time.time(),
                "resourceIds": [],
                **(extra or {}),
            }

        W.change_registry(_add)
        return run_dir

    def write_events(self, ident: str, *rows: dict) -> None:
        path = self.runs_root / ident / "events.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")


class TestP01TokenLeakAndRedaction(_IsolatedHarnessCase):
    def test_leaks_and_evidence_redaction_mask_modot_mcp_tokens(self) -> None:
        ext_tok = "mmcp_ext_AbCdEf0123456789_ZyXwVu987654"
        sess_tok = "mmcp_app-20261225-093001:SecretPart_0123456789abcdef"
        custom_tok = "custom_mcp_secret_token_9876543210"

        self.assertTrue(leaks.has_high_confidence_secret(ext_tok))
        self.assertTrue(leaks.has_high_confidence_secret(sess_tok))
        self.assertTrue(leaks.has_secret(f'MODOT_MCP_TOKEN="{ext_tok}"'))
        self.assertTrue(leaks.has_secret(f'MODOT_MCP_TOKEN="{sess_tok}"'))
        self.assertTrue(leaks.has_secret(f'MODOT_MCP_TOKEN="{custom_tok}"'))
        # Placeholder text must not trigger false positives
        self.assertFalse(leaks.has_secret('MODOT_MCP_TOKEN="<请先开启外部终端接入>"'))

        snippet = {
            "mcpJson": json.dumps({"env": {"MODOT_MCP_TOKEN": ext_tok}}),
            "codexAddCommand": f'codex mcp add modot --env MODOT_MCP_TOKEN="{ext_tok}" -- python -m loop.modot_mcp_server',
            "agyAddCommand": f'agy mcp add -e MODOT_MCP_TOKEN="{sess_tok}" modot -- python -m loop.modot_mcp_server',
            "MODOT_MCP_TOKEN": "short_tok",
        }
        redacted = evidence_redaction.redact(snippet)
        blob = json.dumps(redacted, ensure_ascii=False)
        self.assertNotIn(ext_tok, blob)
        self.assertNotIn(sess_tok, blob)
        self.assertNotIn("short_tok", blob)
        self.assertIn("«凭据已遮", blob)

    def test_agent_gateway_engines_list_strips_external_mcp_and_roster_presets(self) -> None:
        self.make_thread("conv-main", title="Main")
        fake_tok = "mmcp_ext_SUPERSECRET_0123456789ABCDEF"
        fake_full = {
            "ok": True,
            "engines": [
                {
                    "id": "codex",
                    "name": "Codex CLI",
                    "installed": True,
                    "version": "1.0.0",
                    "authStatus": {"authenticated": True, "detail": "Logged in"},
                    "efforts": ["low", "medium", "high"],
                    "models": [
                        {
                            "id": "m-1",
                            "label": "M1",
                            "efforts": ["low", "medium", "high"],
                            "effortDescriptions": {"low": "long desc " * 20},
                        }
                    ],
                },
                {
                    "id": "claude",
                    "name": "Claude Code",
                    "installed": False,
                    "models": [{"id": "c-1", "label": "C1"}],
                    "efforts": ["low", "high"],
                },
            ],
            "apiProfiles": [{"id": "p1", "name": "Fast", "model": "fast-1", "isMain": True}],
            "mcpGroups": [{"id": "supervision", "label": "S", "description": "big " * 50, "enabled": True}],
            "dispatchPolicy": {"maxConcurrentChildren": 8},
            "externalMcp": {
                "enabled": True,
                "mcpJson": f'{{"MODOT_MCP_TOKEN": "{fake_tok}"}}',
                "codexAddCommand": f'codex mcp add modot --env MODOT_MCP_TOKEN="{fake_tok}"',
                "agyAddCommand": f'agy mcp add -e MODOT_MCP_TOKEN="{fake_tok}" modot',
            },
            "rosterPresets": [{"id": "preset-1", "name": "Big Team", "members": [{"role": "x"}] * 20}],
            "activeRosterPresetId": "preset-1",
        }
        body = {
            "operation": "engines-list",
            "context": {
                "sessionId": "conv-main",
                "runId": "run-1",
                "actionId": "act-1",
                "tool": "list_available_engines",
            },
            "args": {},
        }
        with mock.patch.object(cli_engines, "list_all_engines_summary", return_value=fake_full):
            out = agent_gateway.dispatch("conv-main", body, validate_live=lambda: None, server=self.sv)

        blob = json.dumps(out, ensure_ascii=False)
        self.assertTrue(out["ok"])
        self.assertNotIn("externalMcp", out)
        self.assertNotIn("rosterPresets", out)
        self.assertNotIn("mcpGroups", out)
        self.assertNotIn(fake_tok, blob)
        self.assertNotIn("effortDescriptions", blob)
        by_id = {e["id"]: e for e in out["engines"]}
        self.assertEqual(by_id["codex"]["authStatus"]["loggedIn"], True)
        self.assertNotIn("models", by_id["claude"])
        self.assertNotIn("efforts", by_id["claude"])


class TestP02SelfReadRevocation(_IsolatedHarnessCase):
    def test_shared_conversations_read_forbids_self_and_mcp_routes_self_through_context_archive(self) -> None:
        doc_dir = self.base / "docs"
        doc_dir.mkdir(parents=True, exist_ok=True)
        (doc_dir / "secret.md").write_text("confidential spec", encoding="utf-8")

        proj_id = "proj-sec"
        res_id = "res-doc-1"
        run_dir = self.make_thread("conv-self", title="Self Thread", project_id=proj_id)
        W.change_registry(
            lambda reg: (
                reg.setdefault("projects", {}).__setitem__(
                    proj_id,
                    {
                        "id": proj_id,
                        "name": "SecProj",
                        "resources": {
                            res_id: {
                                "id": res_id,
                                "kind": "documents",
                                "name": "SecretDocs",
                                "path": str(doc_dir),
                                "permission": "read",
                            }
                        },
                    },
                ),
                reg["threads"]["conv-self"].update(
                    resourceIds=[res_id],
                    resourceSnapshot={
                        "resources": [
                            {
                                "id": res_id,
                                "kind": "documents",
                                "path": str(doc_dir),
                                "permission": "read",
                            }
                        ]
                    },
                ),
            )
        )

        # Write a user turn + an assistant reply tied to a request snapshot reading res_id
        self.write_events(
            "conv-self",
            {"seq": 1, "act": "user", "text": "Summarize the doc", "run_id": "run-1", "at": 100},
            {"seq": 2, "act": "say", "text": "REVOKED-DOC-CONTENT-SUMMARY", "role": "executor", "run_id": "run-1", "at": 101},
        )
        req_dir = run_dir / "context-requests"
        req_dir.mkdir(parents=True, exist_ok=True)
        atomic_json(
            req_dir / "run-1-1.json",
            {
                "runId": "run-1",
                "role": "executor",
                "at": 100,
                "purpose": "dialogue",
                "omittedResults": 0,
                "results": [],
                "resourceScope": {
                    "resources": [
                        {"id": res_id, "kind": "documents", "path": str(doc_dir), "permission": "read", "status": "loaded"}
                    ]
                },
            },
        )
        # Register active runtime for conv-self
        RT.register(run_dir, os.getpid(), policy="workspace")
        run_id = RT.read(run_dir)["run_id"]
        # Update event/snapshot run_id to match or keep run-1 (context_archive reads past runs too)

        # 1. Direct shared_conversations.read(self, self) MUST be denied (invariant restored)
        with self.assertRaises(W.Problem) as err:
            SC.read("conv-self", "conv-self")
        self.assertEqual(err.exception.code, "conversation_not_shared")

        auth_ctx = {
            "conversationId": "conv-self",
            "runId": run_id,
            "groups": ["supervision"],
            "external": False,
        }

        # 2. While doc resource is still authorized, modot_read_conversation("self") returns both turns
        res_before = mcp_bridge.dispatch_mcp_call(
            auth_ctx,
            {"tool": "modot_read_conversation", "arguments": {"conversation_id": "self"}},
            self.sv,
        )
        self.assertTrue(res_before["ok"], res_before)
        self.assertEqual(res_before["source"]["id"], "conv-self")
        self.assertIn("REVOKED-DOC-CONTENT-SUMMARY", json.dumps(res_before["turns"]))
        say_turn = next(t for t in res_before["turns"] if t["role"] == "assistant")
        say_pos = say_turn["position"]
        page_gen = res_before["generation"]

        # Position read while authorized succeeds
        pos_ok = mcp_bridge.dispatch_mcp_call(
            auth_ctx,
            {"tool": "modot_read_conversation", "arguments": {"conversation_id": "self", "position": say_pos, "offset": 0, "generation": page_gen}},
            self.sv,
        )
        self.assertTrue(pos_ok["ok"], pos_ok)
        self.assertIn("REVOKED-DOC-CONTENT-SUMMARY", pos_ok["text"])

        # 3. Revoke the document resource from the thread -> reply MUST vanish and position read MUST 403!
        W.change_registry(lambda reg: reg["threads"]["conv-self"].__setitem__("resourceIds", []))
        res_after = mcp_bridge.dispatch_mcp_call(
            auth_ctx,
            {"tool": "modot_read_conversation", "arguments": {"conversation_id": "self"}},
            self.sv,
        )
        self.assertTrue(res_after["ok"], res_after)
        self.assertNotIn("REVOKED-DOC-CONTENT-SUMMARY", json.dumps(res_after["turns"]))
        self.assertEqual([t["role"] for t in res_after["turns"]], ["user"])

        pos_denied = mcp_bridge.dispatch_mcp_call(
            auth_ctx,
            {"tool": "modot_read_conversation", "arguments": {"conversation_id": "self", "position": say_pos, "offset": 0}},
            self.sv,
        )
        self.assertFalse(pos_denied["ok"])
        self.assertEqual(pos_denied["code"], "resource_denied")
        self.assertEqual(pos_denied["httpStatus"], 403)

    def test_self_read_cli_session_without_context_requests_supports_1000_char_paging_and_revocation(self) -> None:
        doc_dir = self.base / "cli-docs"
        doc_dir.mkdir(parents=True, exist_ok=True)
        proj_id = "proj-cli"
        res_id = "res-cli-doc"
        run_dir = self.make_thread("conv-cli-self", title="CLI Self", project_id=proj_id)
        W.change_registry(
            lambda reg: (
                reg.setdefault("projects", {}).__setitem__(
                    proj_id,
                    {
                        "id": proj_id,
                        "name": "CliProj",
                        "resources": {
                            res_id: {
                                "id": res_id,
                                "kind": "documents",
                                "name": "CliDocs",
                                "path": str(doc_dir),
                                "permission": "read",
                            }
                        },
                    },
                ),
                reg["threads"]["conv-cli-self"].update(
                    resourceIds=[res_id],
                    resourceSnapshot={
                        "resources": [
                            {"id": res_id, "kind": "documents", "path": str(doc_dir), "permission": "read"}
                        ]
                    },
                ),
            )
        )
        RT.register(run_dir, os.getpid(), policy="workspace")
        run_id = RT.read(run_dir)["run_id"]
        # External CLI run emits events directly without writing context-requests/*.json
        self.write_events(
            "conv-cli-self",
            {"seq": 1, "act": "user", "text": "Generate long reply", "run_id": run_id},
            {"seq": 2, "act": "say", "role": "executor", "text": "B" * 1200 + "CLI_TAIL_OK", "run_id": run_id},
        )
        auth_ctx = {"conversationId": "conv-cli-self", "runId": run_id, "groups": ["supervision"], "external": False}

        # 1. While resourceSnapshot is still covered, assistant turn is visible with nextOffset=1000
        page1 = mcp_bridge.dispatch_mcp_call(
            auth_ctx,
            {"tool": "modot_read_conversation", "arguments": {"conversation_id": "self"}},
            self.sv,
        )
        self.assertTrue(page1["ok"], page1)
        asst = next(t for t in page1["turns"] if t["role"] == "assistant")
        self.assertEqual(len(asst["text"]), 1000)
        self.assertEqual(asst["nextOffset"], 1000)

        # 2. Continuation with generation + position + offset=1000 returns tail
        page2 = mcp_bridge.dispatch_mcp_call(
            auth_ctx,
            {
                "tool": "modot_read_conversation",
                "arguments": {
                    "conversation_id": "conv-cli-self",
                    "generation": page1["generation"],
                    "position": asst["position"],
                    "offset": 1000,
                },
            },
            self.sv,
        )
        self.assertTrue(page2["ok"], page2)
        self.assertIn("CLI_TAIL_OK", page2["turns"][0]["text"])
        self.assertIsNone(page2["turns"][0]["nextOffset"])

        # 3. Malformed non-integer cursor returns clean 400 invalid_cursor (no ValueError)
        bad = mcp_bridge.dispatch_mcp_call(
            auth_ctx,
            {"tool": "modot_read_conversation", "arguments": {"conversation_id": "self", "before": "not-an-int"}},
            self.sv,
        )
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["code"], "invalid_cursor")

        # 4. Revoking resource from thread blocks CLI assistant reply fail-closed (both list and position)
        W.change_registry(lambda reg: reg["threads"]["conv-cli-self"].__setitem__("resourceIds", []))
        after_revoke = mcp_bridge.dispatch_mcp_call(
            auth_ctx,
            {"tool": "modot_read_conversation", "arguments": {"conversation_id": "self"}},
            self.sv,
        )
        self.assertTrue(after_revoke["ok"], after_revoke)
        self.assertEqual([t["role"] for t in after_revoke["turns"]], ["user"])
        pos_revoked = mcp_bridge.dispatch_mcp_call(
            auth_ctx,
            {
                "tool": "modot_read_conversation",
                "arguments": {
                    "conversation_id": "self",
                    "generation": page1["generation"],
                    "position": asst["position"],
                    "offset": 0,
                },
            },
            self.sv,
        )
        self.assertFalse(pos_revoked["ok"])
        self.assertEqual(pos_revoked["code"], "resource_denied")
        self.assertEqual(pos_revoked["httpStatus"], 403)


class TestP03McpValidateLiveAndWaitStop(_IsolatedHarnessCase):
    def test_validate_live_detects_stop_runtime_exit_and_token_revocation(self) -> None:
        run_dir = self.make_thread("conv-live", title="Parent")
        RT.register(run_dir, os.getpid(), policy="workspace")
        run_id = RT.read(run_dir)["run_id"]
        tok = engine_common.register_mcp_session_token("conv-live", run_id=run_id, groups=["supervision"])
        try:
            auth_ctx = engine_common.authorize_mcp_token(tok)
            assert auth_ctx is not None
            validate_live = mcp_bridge._make_validate_live(auth_ctx, "conv-live", run_id, self.sv)
            # Active & not stopped -> passes
            validate_live()

            # 1. StopWatch triggered -> raises expired_run 403
            CTRL.request_stop(run_dir, why="user clicked stop")
            with self.assertRaises(W.Problem) as e_stop:
                validate_live()
            self.assertEqual(e_stop.exception.code, "expired_run")
            self.assertEqual(e_stop.exception.status, 403)

            # Clear stop file, test runtime inactive -> raises expired_run 403
            CTRL.clear(CTRL.path(run_dir))
            validate_live()
            with mock.patch.object(W.RT, "status", return_value={"active": False, "state": "completed", "run_id": run_id}):
                with self.assertRaises(W.Problem) as e_dead:
                    validate_live()
            self.assertEqual(e_dead.exception.code, "expired_run")

            # 3. Token revoked -> raises expired_run 403
            engine_common.revoke_mcp_session_token(tok)
            with self.assertRaises(W.Problem) as e_tok:
                validate_live()
            self.assertEqual(e_tok.exception.code, "expired_run")
        finally:
            engine_common.revoke_mcp_session_token(tok)

    def test_mcp_approval_revoked_immediately_when_parent_stops(self) -> None:
        run_dir = self.make_thread("conv-parent-ap", title="Parent")
        RT.register(run_dir, os.getpid(), policy="ask")
        run_id = RT.read(run_dir)["run_id"]
        tok = engine_common.register_mcp_session_token("conv-parent-ap", run_id=run_id, groups=["supervision"])
        try:
            auth_ctx = engine_common.authorize_mcp_token(tok)
            assert auth_ctx is not None
            # Put parent in ask mode so modot_fork_conversation blocks on permissions.authorize()
            permissions.save_new_chat_profile(
                "conv-parent-ap",
                {"mode": "ask", "sandboxMode": "workspace-write", "sandboxDraft": False, "revision": 1},
            )

            def _stop_soon() -> None:
                time.sleep(0.25)
                CTRL.request_stop(run_dir, why="user stopped parent")

            t = threading.Thread(target=_stop_soon, daemon=True)
            t.start()
            t0 = time.monotonic()
            res = mcp_bridge.dispatch_mcp_call(
                auth_ctx,
                {
                    "tool": "modot_fork_conversation",
                    "arguments": {"title": "Child", "task": "Do work", "worktree": False},
                },
                self.sv,
            )
            elapsed = time.monotonic() - t0
            t.join(timeout=2)

            self.assertFalse(res["ok"])
            self.assertIn(res["code"], {"approval_revoked", "expired_run"})
            self.assertLess(elapsed, 3.0, "Stopped parent must revoke approval promptly instead of waiting 180s")
            # Approval record in DB must be marked revoked, not left pending
            rows = permissions.listing(session="conv-parent-ap")
            self.assertTrue(rows)
            self.assertEqual(rows[0]["state"], "revoked")
        finally:
            engine_common.revoke_mcp_session_token(tok)

    def test_wait_for_conversations_exits_early_when_parent_stops(self) -> None:
        parent_dir = self.make_thread("conv-p-wait", title="Parent")
        child_dir = self.make_thread(
            "conv-c-wait",
            title="Child",
            extra={"handoffFrom": {"conversationId": "conv-p-wait"}},
        )
        RT.register(parent_dir, os.getpid(), policy="workspace")
        RT.register(child_dir, os.getpid(), policy="workspace")
        parent_run = RT.read(parent_dir)["run_id"]
        tok = engine_common.register_mcp_session_token("conv-p-wait", run_id=parent_run, groups=["supervision"])
        try:
            auth_ctx = engine_common.authorize_mcp_token(tok)
            assert auth_ctx is not None

            def _stop_parent() -> None:
                time.sleep(0.25)
                CTRL.request_stop(parent_dir, why="parent interrupted")

            t = threading.Thread(target=_stop_parent, daemon=True)
            t.start()
            t0 = time.monotonic()
            res = mcp_bridge.dispatch_mcp_call(
                auth_ctx,
                {
                    "tool": "modot_wait_for_conversations",
                    "arguments": {"conversation_ids": ["conv-c-wait"], "timeout_ms": 150000, "wait_all": True},
                },
                self.sv,
            )
            elapsed = time.monotonic() - t0
            t.join(timeout=2)

            self.assertTrue(res["ok"], res)
            self.assertTrue(res.get("stopped"))
            self.assertFalse(res["timedOut"])
            self.assertLess(elapsed, 3.0, "Must wake early on parent stop instead of sleeping 150s")
        finally:
            engine_common.revoke_mcp_session_token(tok)


class TestP11WaitAndProgressOrchestration(_IsolatedHarnessCase):
    def test_wait_all_wakes_immediately_on_child_waiting_approval_with_summary_and_expires_at(self) -> None:
        self.make_thread("p1", title="Parent")
        c1_dir = self.make_thread("c1", title="Running Sibling", extra={"handoffFrom": {"conversationId": "p1"}})
        c2_dir = self.make_thread("c2", title="Blocked Child", extra={"handoffFrom": {"conversationId": "p1"}})
        RT.register(c1_dir, os.getpid(), policy="workspace")
        RT.register(c2_dir, os.getpid(), policy="ask")
        c2_run = RT.read(c2_dir)["run_id"]

        # Seed a real pending approval row for c2 in approvals.sqlite3
        permissions.freeze(c2_run, "c2")
        exp_ts = time.time() + 180.0
        req_row = {
            "id": "ap-1234",
            "runId": c2_run,
            "sessionId": "c2",
            "revision": 1,
            "mode": "ask",
            "action": {"kind": "conversation-create", "tool": "fork_conversation", "targetTitle": "Sub"},
            "state": "pending",
            "reason": "需要人工确认",
            "createdAt": time.time(),
            "expiresAt": exp_ts,
        }
        with permissions.database() as db:
            db.execute("INSERT INTO requests VALUES(?,?,?)", ("ap-1234", c2_run, json.dumps(req_row)))

        t0 = time.monotonic()
        res = SC.wait_for_conversations("p1", ["c1", "c2"], timeout_ms=30000, wait_all=True)
        elapsed = time.monotonic() - t0

        self.assertTrue(res["ok"])
        self.assertFalse(res["timedOut"])
        self.assertTrue(res.get("needsHumanAttention"))
        self.assertEqual(res.get("wakeReason"), "waiting_approval")
        self.assertLess(elapsed, 2.0)

        by_id = {s["conversationId"]: s for s in res["statuses"]}
        self.assertEqual(by_id["c1"]["livePhase"], "running")
        self.assertEqual(by_id["c2"]["livePhase"], "waiting_approval")
        self.assertIn("pendingApproval", by_id["c2"])
        self.assertEqual(by_id["c2"]["pendingApproval"]["id"], "ap-1234")
        self.assertAlmostEqual(by_id["c2"]["expiresAt"], exp_ts, places=2)
        self.assertIn("headline", by_id["c2"]["pendingApproval"])

    def test_queued_subtask_and_queued_followups_do_not_return_premature_idle(self) -> None:
        self.make_thread("p-q", title="Parent")
        # 1. Queued subtask whose child process hasn't started yet (runtime.status active=False)
        task_id = "a" * 32
        sub_dir = self.make_thread(
            "c-sub",
            title="Queued Subtask",
            extra={"subtaskOf": {"parentId": "p-q", "taskId": task_id, "runId": "r-p"}},
        )
        sub_meta_dir = subtasks.metadata_directory(W.home(), "p-q")
        sub_meta_dir.mkdir(parents=True, exist_ok=True)
        sub_record = {
            "id": task_id,
            "parentId": "p-q",
            "parentRunId": "r-p",
            "childId": "c-sub",
            "goal": "Check logs",
            "kind": "report",
            "state": "queued",
            "reason": "等待并发额度",
            "created": time.time(),
            "updated": time.time(),
        }
        atomic_json(sub_meta_dir / f"{task_id}.json", sub_record)

        # Wait with short timeout while queued -> must stay active/queued and time out instead of 1ms idle
        res_q = SC.wait_for_conversations("p-q", ["c-sub"], timeout_ms=500, wait_all=True)
        self.assertTrue(res_q["timedOut"])
        self.assertGreaterEqual(res_q["elapsedMs"], 400)
        st_sub = res_q["statuses"][0]
        self.assertEqual(st_sub["livePhase"], "queued")
        self.assertTrue(st_sub["active"])
        self.assertFalse(st_sub["settled"])
        self.assertEqual(st_sub["subtask"]["state"], "queued")
        self.assertIn("并发额度", st_sub["subtask"]["reason"])

        # 2. Conversation with unconsumed operations.waiting_inputs(d) (pending-after.json)
        f_dir = self.make_thread("c-followup", title="Followup Child", extra={"handoffFrom": {"conversationId": "p-q"}})
        atomic_json(f_dir / operations.PENDING_HEAD, {"request": {"text": "Turn 2"}, "at": time.time()})
        res_f = SC.wait_for_conversations("p-q", ["c-followup"], timeout_ms=500, wait_all=True)
        self.assertTrue(res_f["timedOut"])
        self.assertEqual(res_f["statuses"][0]["livePhase"], "queued")
        self.assertTrue(res_f["statuses"][0]["active"])
        self.assertFalse(res_f["statuses"][0]["settled"])

        # Cancelled pending file must NOT count as queued
        atomic_json(f_dir / operations.PENDING_HEAD, {"request": {"text": "Turn 2"}, "cancelled": True})
        res_fc = SC.wait_for_conversations("p-q", ["c-followup"], timeout_ms=500, wait_all=True)
        self.assertFalse(res_fc["timedOut"])
        self.assertTrue(res_fc["statuses"][0]["settled"])

        # 3. Unconfirmed pending-after.claimed.json (without pending-after.result.json) -> queued
        (f_dir / operations.PENDING_HEAD).unlink()
        atomic_json(f_dir / "pending-after.claimed.json", {"request": {"text": "In flight"}})
        res_cl = SC.wait_for_conversations("p-q", ["c-followup"], timeout_ms=500, wait_all=True)
        self.assertTrue(res_cl["timedOut"])
        self.assertEqual(res_cl["statuses"][0]["livePhase"], "queued")
        self.assertTrue(res_cl["statuses"][0]["active"])

        # Once pending-after.result.json exists, it settles
        atomic_json(f_dir / "pending-after.result.json", {"ok": True})
        res_done = SC.wait_for_conversations("p-q", ["c-followup"], timeout_ms=500, wait_all=True)
        self.assertFalse(res_done["timedOut"])
        self.assertTrue(res_done["statuses"][0]["settled"])

    def test_wait_and_read_progress_surface_why_error_outcome_elapsed_last_action_and_subtask(self) -> None:
        self.make_thread("p-diag", title="Parent")
        c_dir = self.make_thread("c-diag", title="Interrupted Child", extra={"handoffFrom": {"conversationId": "p-diag"}})
        now = time.time()
        atomic_json(
            c_dir / "runtime.json",
            {
                "run_id": "run-err-1",
                "state": "interrupted",
                "outcome": "interrupted",
                "started": now - 12.5,
                "finished_at": now,
                "updated": now,
            },
        )
        atomic_json(
            c_dir / "session.json",
            {
                "run_id": "run-err-1",
                "status": "interrupted",
                "why": "上游模型连接超时 408",
                "msgs": [],
            },
        )
        self.write_events(
            "c-diag",
            {"seq": 1, "act": "user", "text": "Run audit", "run_id": "run-err-1"},
            {
                "seq": 2,
                "act": "action",
                "tool": "read_file",
                "state": "completed",
                "at": 100,
                "run_id": "run-err-1",
                "args": {"path": "PRIVATE-PATH"},
                "error": "PRIVATE-ACTION-ERR",
            },
            {"seq": 3, "act": "error", "error": "upstream timeout after 20s", "run_id": "run-err-1"},
            {"seq": 4, "act": "end", "status": "interrupted", "why": "上游模型连接超时 408", "run_id": "run-err-1"},
        )

        wait_res = SC.wait_for_conversations("p-diag", ["c-diag"], timeout_ms=1000, wait_all=True)
        st = wait_res["statuses"][0]
        self.assertEqual(st["outcome"], "interrupted")
        self.assertEqual(st["why"], "上游模型连接超时 408")
        self.assertEqual(st["error"], "upstream timeout after 20s")
        self.assertAlmostEqual(st["elapsedSec"], 12.5, delta=0.5)
        self.assertEqual(st["lastAction"]["tool"], "read_file")
        self.assertNotIn("PRIVATE-", json.dumps(st))

        read_res = SC.read("p-diag", "c-diag")
        prog = read_res["progress"]
        self.assertEqual(prog["outcome"], "interrupted")
        self.assertEqual(prog["why"], "上游模型连接超时 408")
        self.assertEqual(prog["error"], "upstream timeout after 20s")
        self.assertAlmostEqual(prog["elapsedSec"], 12.5, delta=0.5)
        self.assertEqual(prog["lastAction"]["tool"], "read_file")
        self.assertNotIn("PRIVATE-", json.dumps(prog))


class TestP12AndP13EnginesProjectionAndWaitMs(unittest.TestCase):
    def test_modot_list_engines_auth_status_and_size_reduction(self) -> None:
        verbose_effort_desc = {
            tier: f"Very detailed description explaining reasoning effort level {tier} for complex tasks"
            for tier in ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
        }
        installed_engines = [
            {
                "id": "codex",
                "name": "Codex CLI",
                "installed": True,
                "version": "0.167.0",
                "authStatus": {"authenticated": True, "source": "codex_login_status", "detail": "Logged in"},
                "supportsEffort": True,
                "efforts": ["low", "medium", "high", "xhigh", "max"],
                "models": [
                    {
                        "id": f"gpt-6.{i}",
                        "label": f"GPT 6.{i}",
                        "efforts": ["low", "medium", "high", "xhigh", "max"],
                        "defaultEffort": "medium",
                        "effortDescriptions": verbose_effort_desc,
                    }
                    for i in range(10)
                ],
            },
            {
                "id": "agy",
                "name": "AGY CLI",
                "installed": True,
                "version": "1.6.4",
                "authStatus": {"authenticated": True, "source": "agy_login_status", "detail": "Signed in"},
                "supportsEffort": True,
                "efforts": ["low", "medium", "high", "xhigh"],
                "models": [
                    {
                        "id": f"gemini-4-neon-{tier}",
                        "label": f"Gemini Neon ({tier.title()})",
                        "effortEmbedded": True,
                        "embeddedEffort": tier,
                        "efforts": ["low", "medium", "high", "xhigh"],
                        "effortTierMap": {t: f"gemini-4-neon-{t}" for t in ("low", "medium", "high", "xhigh")},
                    }
                    for tier in ("low", "medium", "high", "xhigh")
                ] + [
                    {
                        "id": f"gemini-4-carbon-{tier}",
                        "label": f"Gemini Carbon ({tier.title()})",
                        "effortEmbedded": True,
                        "embeddedEffort": tier,
                        "efforts": ["low", "medium", "high"],
                        "effortTierMap": {t: f"gemini-4-carbon-{t}" for t in ("low", "medium", "high")},
                    }
                    for tier in ("low", "medium", "high")
                ],
            },
            {
                "id": "workbuddy",
                "name": "WorkBuddy CLI",
                "installed": True,
                "version": "2.0.0",
                "authStatus": {
                    "authenticated": False,
                    "source": "workbuddy_runtime_401",
                    "detail": "登录态已失效（401），请重新登录",
                },
                "models": [{"id": f"wb-model-{i}", "label": f"WB {i}"} for i in range(8)],
            },
        ]
        uninstalled_engines = [
            {
                "id": eid,
                "name": eid.title(),
                "installed": False,
                "efforts": ["low", "medium", "high"],
                "models": [{"id": f"{eid}-m{i}", "label": f"{eid} Model {i}"} for i in range(6)],
            }
            for eid in ("claude", "cursor", "gemini", "copilot", "kimi", "qwen", "opencode", "qoder")
        ]
        full = {
            "ok": True,
            "engines": installed_engines + uninstalled_engines,
            "apiProfiles": [{"id": "p1", "name": "DeepSeek", "model": "deepseek-chat", "isMain": True}],
            "mcpGroups": [{"id": g, "label": g, "description": "x" * 180, "enabled": True} for g in MCP.CAPABILITY_GROUPS],
            "dispatchPolicy": {"maxConcurrentChildren": 8},
            "externalMcp": {"enabled": True, "mcpJson": "mmcp_ext_secret_1234567890abcdef" * 5},
            "rosterPresets": [{"id": "r1", "members": [{"a": "b"}] * 30}],
        }
        full_size = len(json.dumps(full, ensure_ascii=False).encode("utf-8"))
        self.assertGreater(full_size, 15000)

        with mock.patch.object(cli_engines, "list_all_engines_summary", return_value=full):
            out = mcp_bridge.dispatch_mcp_call(
                {"conversationId": "", "groups": ["supervision"]},
                {"tool": "modot_list_engines", "arguments": {}},
                None,
            )

        self.assertTrue(out["ok"])
        self.assertNotIn("mcpGroups", out)
        self.assertNotIn("externalMcp", out)
        self.assertNotIn("rosterPresets", out)
        lean_bytes = len(json.dumps(out, ensure_ascii=False).encode("utf-8"))
        self.assertLess(lean_bytes, 3500, f"Expected lean payload ~2-3KB, got {lean_bytes}B")

        by_id = {e["id"]: e for e in out["engines"]}
        self.assertEqual(by_id["codex"]["authStatus"], {"loggedIn": True, "reason": "Logged in"})
        self.assertEqual(by_id["workbuddy"]["authStatus"]["loggedIn"], False)
        self.assertIn("401", by_id["workbuddy"]["authStatus"]["reason"])
        for m in by_id["codex"]["models"]:
            self.assertNotIn("effortDescriptions", m)
        for uid in ("claude", "cursor", "gemini", "copilot", "kimi", "qwen", "opencode", "qoder"):
            self.assertFalse(by_id[uid]["installed"])
            self.assertNotIn("models", by_id[uid])
            self.assertNotIn("efforts", by_id[uid])

    def test_read_conversation_wait_ms_schema_and_clamping(self) -> None:
        spec = next(t for t in MCP.TOOL_CATALOG if t["name"] == "modot_read_conversation")
        self.assertEqual(spec["inputSchema"]["properties"]["wait_ms"]["maximum"], 30000)

        seen: list[dict] = []
        srv = MCP.ModotMcpServer(
            groups=["supervision"],
            call_handler=lambda _name, args: (seen.append(dict(args)) or {"ok": True}),
        )
        srv.invoke_tool("modot_read_conversation", {"conversation_id": "c-other", "wait_ms": 45000})
        srv.invoke_tool("modot_read_conversation", {"conversation_id": "c-other", "wait_ms": -500})
        self.assertEqual(seen[0]["wait_ms"], 30000)
        self.assertEqual(seen[1]["wait_ms"], 0)

        # Bridge-level clamping: passing 45000 clamps cleanly to 30000 instead of 400
        captured_kwargs: dict = {}

        def _fake_read(conv_id, **kwargs):
            captured_kwargs.update(kwargs)
            return {"ok": True, "turns": []}

        with mock.patch.object(SC, "read", side_effect=_fake_read), \
             mock.patch.object(permissions, "effective_mode", return_value="full"):
            out = mcp_bridge.dispatch_mcp_call(
                {"conversationId": "c-parent", "runId": "r1", "groups": ["supervision"], "external": True},
                {"tool": "modot_read_conversation", "arguments": {"conversation_id": "c-other", "wait_ms": 45000}},
                None,
            )
        self.assertTrue(out["ok"])
        self.assertEqual(captured_kwargs["wait_ms"], 30000)


class TestP17AndP25SubtasksWarmPoolAndPosixEnv(_IsolatedHarnessCase):
    def test_cancel_all_and_finish_task_clean_warm_pool_safely(self) -> None:
        self.make_thread("p-sub", title="Parent")
        c_act_dir = self.make_thread("c-sub-act", title="Active Sub")
        self.make_thread("c-sub-done", title="Done Sub")
        RT.register(c_act_dir, os.getpid(), policy="workspace")

        meta_dir = subtasks.metadata_directory(W.home(), "p-sub")
        meta_dir.mkdir(parents=True, exist_ok=True)
        budget_file = self.runs_root / "p-sub" / "execution-runs" / "r1.json"
        budget_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(budget_file, {"runId": "r1", "config": {"purpose": "execute", "modelCalls": 10}, "spent": 0, "reservations": {}})

        tid1 = "1" * 32
        tid2 = "2" * 32
        atomic_json(
            meta_dir / f"{tid1}.json",
            {
                "id": tid1,
                "parentId": "p-sub",
                "parentRunId": "r1",
                "childId": "c-sub-act",
                "rootBudget": str(budget_file),
                "state": "running",
                "reason": "running",
                "goal": "g1",
                "kind": "report",
            },
        )
        atomic_json(
            meta_dir / f"{tid2}.json",
            {
                "id": tid2,
                "parentId": "p-sub",
                "parentRunId": "r1",
                "childId": "c-sub-done",
                "rootBudget": str(budget_file),
                "state": "completed",
                "reason": "ok",
                "goal": "g2",
                "kind": "report",
            },
        )

        with mock.patch("loop.cli_warm_pool.abort_conversation_everywhere") as m_abort, \
             mock.patch("loop.cli_warm_pool.close_conversation_everywhere") as m_close:
            subtasks.cancel_all("p-sub", self.sv)
            m_abort.assert_called_with("c-sub-act")
            m_close.assert_called_with("c-sub-done", graceful=True)

        # Safe degradation when cli_warm_pool cannot be imported
        real_import = builtins.__import__

        def _deny_warm_pool(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "cli_warm_pool" or "cli_warm_pool" in (fromlist or ()):
                raise ImportError("no cli hub")
            return real_import(name, globals, locals, fromlist, level)

        with mock.patch.object(builtins, "__import__", side_effect=_deny_warm_pool):
            subtasks._abort_child_warm_pool("c-sub-act")
            subtasks._close_child_warm_pool("c-sub-done")

    def test_command_environment_preserves_posix_vars_on_non_windows(self) -> None:
        sample_env = {
            "PATH": "/usr/bin:/bin",
            "TMPDIR": "/var/folders/tmp",
            "LANG": "en_US.UTF-8",
            "LC_ALL": "en_US.UTF-8",
            "LC_CTYPE": "UTF-8",
            "USER": "devuser",
            "LOGNAME": "devuser",
            "SHELL": "/bin/zsh",
            "MODOT_MCP_TOKEN": "mmcp_ext_do_not_leak_1234567890",
            "HARNESS_AGENT_TOKEN": "secret-agent-token",
            "OPENAI_API_KEY": "sk-secret1234567890abcdef",
        }
        with mock.patch.dict(os.environ, sample_env, clear=True), \
             mock.patch.object(subtasks.os, "name", "posix"):
            env = subtasks.command_environment("task-posix-1")

        for k in ("PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "USER", "LOGNAME", "SHELL"):
            self.assertEqual(env.get(k), sample_env[k], f"Expected POSIX var {k} to be preserved")
        for secret_k in ("MODOT_MCP_TOKEN", "HARNESS_AGENT_TOKEN", "OPENAI_API_KEY"):
            self.assertNotIn(secret_k, env)


class TestP24SqliteWalAndHumanActionsLeak(_IsolatedHarnessCase):
    def test_three_sqlite_databases_enable_wal_and_busy_timeout(self) -> None:
        with human_actions.database() as db:
            jm = db.execute("PRAGMA journal_mode").fetchone()[0]
            bt = db.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(str(jm).lower(), "wal")
            self.assertEqual(int(bt), 10000)

        with permissions.database() as db:
            jm = db.execute("PRAGMA journal_mode").fetchone()[0]
            bt = db.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(str(jm).lower(), "wal")
            self.assertEqual(int(bt), 10000)

        with scheduled_tasks._database() as db:
            jm = db.execute("PRAGMA journal_mode").fetchone()[0]
            bt = db.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(str(jm).lower(), "wal")
            self.assertEqual(int(bt), 10000)

    def test_human_actions_perform_finishes_record_on_problem(self) -> None:
        def _boom():
            raise W.Problem("writer_busy", "工作区正在写入，请稍后重试", 409)

        with mock.patch("loop.legacy_migration.ensure_compatible"):
            with self.assertRaises(W.Problem) as ctx:
                human_actions.perform("/api/v2/conversations/threads/c1/send", {"text": "hi"}, self.sv, _boom)
        self.assertEqual(ctx.exception.code, "writer_busy")
        self.assertEqual(ctx.exception.status, 409)

        with human_actions.database() as db:
            rows = db.execute("SELECT data FROM actions ORDER BY seq DESC").fetchall()
        self.assertEqual(len(rows), 1)
        row = json.loads(rows[0][0])
        self.assertIsNotNone(row.get("finished"), "W.Problem must finalize action row instead of leaving finished=None")
        self.assertEqual(row.get("httpStatus"), 409)
        self.assertEqual(row.get("resultCode"), "writer_busy")


if __name__ == "__main__":
    unittest.main()
