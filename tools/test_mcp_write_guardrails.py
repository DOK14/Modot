#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Deterministic runtime MCP call ledger, write guardrails, and headless cold-start tests."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.test_conversations import ConversationFixture  # noqa: E402
from loop import (  # noqa: E402
    host_mcp,
    permissions,
    plugin_runtime,
    plugins,
    projects,
    runtime as RT,
    workbench as W,
)
from loop.filelock import atomic_json  # noqa: E402
from loop.tools import reset_call, set_call  # noqa: E402


def _generic_tools() -> list[dict]:
    return [
        {
            "name": "mock_status",
            "title": "Mock Status",
            "description": "Read current target availability and queue state.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "scope": {
                        "type": "string",
                        "description": "Optional status scope filter.",
                        "default": "all",
                    }
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "mock_alerts",
            "title": "Mock Alerts",
            "description": "List recent read-only alerts.",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "mock_failures",
            "title": "Mock Failures",
            "description": "List recent read-only execution failures.",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "mock_catalog",
            "title": "Mock Catalog",
            "description": "List registered catalog targets.",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "mock_quarantine",
            "title": "Mock Quarantine",
            "description": "Inspect quarantined items.",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "mock_dispatch",
            "title": "Mock Dispatch",
            "description": "Dispatch a batch job to the target worker queue.",
            "inputSchema": {
                "type": "object",
                "required": ["targetName", "batchLimit", "requestKey"],
                "properties": {
                    "targetName": {
                        "type": "string",
                        "description": "Registered catalog target name to dispatch.",
                    },
                    "batchLimit": {
                        "type": "integer",
                        "description": "Explicit maximum items per dispatched batch.",
                        "default": 200,
                    },
                    "requestKey": {
                        "type": "string",
                        "description": "Caller idempotency key for deduplication.",
                    },
                    "idempotencyKey": {
                        "type": "string",
                        "description": "Alternative caller idempotency key.",
                    },
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "mock_other_write",
            "title": "Mock Other Write",
            "description": "Independent mutating tool for verifying per-tool backpressure scoping.",
            "inputSchema": {
                "type": "object",
                "properties": {"note": {"type": "string"}},
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "mock_alert_ack",
            "title": "Mock Alert Ack",
            "description": "Idempotently acknowledge an alert without dispatching a batch.",
            "inputSchema": {
                "type": "object",
                "properties": {"alertId": {"type": "string"}},
            },
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
            },
        },
    ]


class MockGuardrailMcpServer:
    """Real loopback streamable-HTTP MCP server for deterministic write-guardrail tests."""

    def __init__(self) -> None:
        self.tools = _generic_tools()
        self.status_available = True
        self.status_nested_only = False
        self.dispatch_handler = None
        self.tool_calls: dict[str, list[dict]] = {}
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_DELETE(self):
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                req = json.loads(raw.decode("utf-8"))
                method = req.get("method")
                req_id = req.get("id")
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "initialize":
                    self._send_json({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "mock-guardrail", "version": "1.0"},
                        },
                    })
                    return
                if method == "tools/list":
                    self._send_json({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"tools": parent.tools},
                    })
                    return
                if method == "tools/call":
                    params = req.get("params") or {}
                    tname = str(params.get("name") or "")
                    targs = dict(params.get("arguments") or {})
                    with parent._lock:
                        parent.tool_calls.setdefault(tname, []).append(targs)
                    res_obj = parent._handle_tool_call(tname, targs)
                    self._send_json({"jsonrpc": "2.0", "id": req_id, "result": res_obj})
                    return
                self._send_json({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": "unknown"},
                })

            def _send_json(self, obj: dict) -> None:
                data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "sess-guard")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def _handle_tool_call(self, tname: str, targs: dict) -> dict:
        if tname == "mock_status":
            if self.status_nested_only:
                payload = {"ok": True, "station": {"available": self.status_available}}
            else:
                payload = {"ok": True, "available": self.status_available, "unclosed": 0}
            return {"isError": False, "content": [{"type": "text", "text": json.dumps(payload)}]}
        if tname in {"mock_alerts", "mock_failures", "mock_catalog", "mock_quarantine"}:
            payload = {"ok": True, "tool": tname, "items": ["catalog-item-a", "valid-beta"]}
            return {"isError": False, "content": [{"type": "text", "text": json.dumps(payload)}]}
        if tname == "mock_dispatch":
            if callable(self.dispatch_handler):
                return self.dispatch_handler(targs)
            payload = {"ok": True, "batchId": "batch-demo-1", "jobId": "job-demo-1"}
            return {"isError": False, "content": [{"type": "text", "text": json.dumps(payload)}]}
        if tname == "mock_other_write":
            payload = {"ok": True, "id": "note-1", "note": targs.get("note", "")}
            return {"isError": False, "content": [{"type": "text", "text": json.dumps(payload)}]}
        if tname == "mock_alert_ack":
            payload = {"ok": True, "acknowledged": True, "alertId": targs.get("alertId", "a-1")}
            return {"isError": False, "content": [{"type": "text", "text": json.dumps(payload)}]}
        return {"isError": True, "content": [{"type": "text", "text": "unknown tool"}]}

    def call_count(self, tool_name: str) -> int:
        with self._lock:
            return len(self.tool_calls.get(tool_name, []))

    def reset_counts(self) -> None:
        with self._lock:
            self.tool_calls.clear()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


class McpWriteGuardrailsTests(ConversationFixture, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        host_mcp.clear_all()
        self._orig_env_cfg = os.environ.pop("MODOT_HOST_MCP_CONFIG", None)
        self.mcp = MockGuardrailMcpServer()
        host_mcp.route(
            "POST",
            "/api/v2/host/mcp-servers",
            {},
            {
                "id": "guard-svc",
                "name": "Guard Service",
                "server": "mock",
                "url": self.mcp.url,
                "allowWrite": True,
                "trustedLoopback": True,
            },
        )

    def tearDown(self) -> None:
        self.mcp.close()
        host_mcp.clear_all()
        if self._orig_env_cfg is not None:
            os.environ["MODOT_HOST_MCP_CONFIG"] = self._orig_env_cfg
        else:
            os.environ.pop("MODOT_HOST_MCP_CONFIG", None)
        super().tearDown()

    def _new_run(self, mode: str = "full") -> tuple[str, Path, str]:
        _, thread = self.call("POST")
        cid = thread["id"]
        projects.snapshot(cid)
        sandbox = "danger-full-access" if mode == "full" else "workspace-write"
        permissions.save_new_chat_profile(
            cid,
            {"mode": mode, "sandboxMode": sandbox, "sandboxDraft": False, "revision": 1},
        )
        run_dir = W.P.data_root() / "runs" / cid
        run_dir.mkdir(parents=True, exist_ok=True)
        run_id = uuid.uuid4().hex
        self._switch_run(cid, run_dir, run_id)
        return cid, run_dir, run_id

    def _switch_run(self, cid: str, run_dir: Path, run_id: str) -> None:
        atomic_json(
            run_dir / "runtime.json",
            {
                "run_id": run_id,
                "pid": os.getpid(),
                "identity": RT.identity(os.getpid()),
                "phase": "running",
                "policy": "workspace",
                "started_at": time.time(),
                "state": "running",
            },
        )
        permissions.freeze(run_id, cid)

    def _inspect_map(self, cid: str) -> dict[str, dict]:
        insp = plugin_runtime.invoke(cid, "inspect", {"plugin_id": "host:guard-svc", "server": "mock"})
        self.assertTrue(insp["ok"])
        return {t["spec"]["name"]: t for t in insp["tools"]}

    def _call_tool(self, cid: str, run_id: str, tools: dict[str, dict], name: str, arguments: dict) -> dict:
        tok = set_call({
            "sessionId": cid,
            "runId": run_id,
            "actionId": uuid.uuid4().hex,
            "tool": "call_plugin_tool",
        })
        try:
            return plugin_runtime.invoke(
                cid,
                "call",
                {
                    "plugin_id": "host:guard-svc",
                    "server": "mock",
                    "tool": name,
                    "schema_hash": tools[name]["schemaHash"],
                    "arguments": arguments,
                },
            )
        finally:
            reset_call(tok)

    def _read_ledger(self, run_dir: Path) -> dict:
        return json.loads((run_dir / "mcp-call-ledger.json").read_text(encoding="utf-8"))

    def _write_event_ctx(self, run_dir: Path, **fields) -> None:
        payload = {
            "version": 1,
            "scheduledRunId": "sched-1",
            "event": "batch.failed",
            "eventId": "evt-1",
            "writtenAt": time.time(),
        }
        payload.update(fields)
        atomic_json(run_dir / "event-guard-context.json", payload)

    # ── Acceptance 1: Per-run backpressure / non-retryable rejection guard ──

    def test_acceptance1_backpressure_blocks_rotated_request_key_and_resets_on_new_run(self) -> None:
        cid, run_dir, run1 = self._new_run("full")
        tools = self._inspect_map(cid)

        self.mcp.dispatch_handler = lambda _args: {
            "isError": True,
            "content": [{"type": "text", "text": "两个独立批次仍在制，等下一空位"}],
        }

        r1 = self._call_tool(
            cid,
            run1,
            tools,
            "mock_dispatch",
            {"targetName": "catalog-item-a", "batchLimit": 200, "requestKey": "req-1"},
        )
        self.assertFalse(r1["ok"])
        self.assertEqual(r1.get("retryable"), False)
        self.assertEqual(r1.get("rejectionKind"), "concurrency_rejected")
        self.assertEqual(self.mcp.call_count("mock_dispatch"), 1)

        # Second call in SAME run with rotated requestKey MUST be blocked BEFORE hitting MCP server
        r2 = self._call_tool(
            cid,
            run1,
            tools,
            "mock_dispatch",
            {"targetName": "catalog-item-a", "batchLimit": 200, "requestKey": "req-2"},
        )
        self.assertFalse(r2["ok"])
        self.assertTrue(r2["blocked"])
        self.assertEqual(r2["code"], "mutating_tool_backpressure_blocked")
        self.assertIs(r2["retryable"], False)
        self.assertEqual(r2["pluginId"], "host:guard-svc")
        self.assertEqual(r2["server"], "mock")
        self.assertEqual(r2["tool"], "mock_dispatch")
        self.assertTrue(r2["result"]["isError"])
        self.assertEqual(
            r2["result"]["structuredContent"]["code"],
            "mutating_tool_backpressure_blocked",
        )
        self.assertEqual(
            r2["result"]["structuredContent"]["previousRejection"]["kind"],
            "concurrency_rejected",
        )
        self.assertEqual(
            r2["result"]["structuredContent"]["previousRejection"]["idempotencyKey"],
            "req-1",
        )
        self.assertEqual(self.mcp.call_count("mock_dispatch"), 1)

        # Third call rotating idempotencyKey is also blocked
        r3 = self._call_tool(
            cid,
            run1,
            tools,
            "mock_dispatch",
            {"targetName": "catalog-item-a", "batchLimit": 200, "idempotencyKey": "idem-3"},
        )
        self.assertTrue(r3["blocked"])
        self.assertEqual(self.mcp.call_count("mock_dispatch"), 1)

        # Different mutating tool in the SAME run is NOT falsely blocked by Rule A
        other = self._call_tool(cid, run1, tools, "mock_other_write", {"note": "summary"})
        self.assertTrue(other["ok"])
        self.assertEqual(self.mcp.call_count("mock_other_write"), 1)

        # Verify ledger content for run1
        ledger1 = self._read_ledger(run_dir)
        self.assertEqual(ledger1["runId"], run1)
        self.assertIn("mock:mock_dispatch", ledger1["blockedBackpressure"])
        self.assertEqual(ledger1["blockedBackpressure"]["mock:mock_dispatch"]["kind"], "concurrency_rejected")
        blocked_entries = [c for c in ledger1["calls"] if c.get("blocked") is True]
        self.assertEqual(len(blocked_entries), 2)
        self.assertEqual(blocked_entries[0]["idempotencyKey"], "req-2")
        self.assertEqual(blocked_entries[1]["idempotencyKey"], "idem-3")

        # NEW run_id resets ledger cleanly and allows dispatch to succeed
        run2 = uuid.uuid4().hex
        self._switch_run(cid, run_dir, run2)
        self.mcp.dispatch_handler = lambda _args: {
            "isError": False,
            "content": [{"type": "text", "text": json.dumps({"ok": True, "batchId": "batch-new-run"})}],
        }
        r4 = self._call_tool(
            cid,
            run2,
            tools,
            "mock_dispatch",
            {"targetName": "catalog-item-a", "batchLimit": 200, "requestKey": "req-new-1"},
        )
        self.assertTrue(r4["ok"])
        self.assertEqual(self.mcp.call_count("mock_dispatch"), 2)
        ledger2 = self._read_ledger(run_dir)
        self.assertEqual(ledger2["runId"], run2)
        self.assertEqual(ledger2["blockedBackpressure"], {})
        self.assertEqual(ledger2["calls"][0]["extractedBatchIds"], ["batch-new-run"])

    def test_structured_non_error_rejection_and_normal_multicall_success(self) -> None:
        cid, run_dir, run1 = self._new_run("full")
        tools = self._inspect_map(cid)

        # 1. Healthy multi-call mutating tool succeeds multiple times in same run without false block
        seq = iter(["batch-1", "batch-2"])
        self.mcp.dispatch_handler = lambda _args: {
            "isError": False,
            "content": [{"type": "text", "text": json.dumps({"ok": True, "batchId": next(seq)})}],
        }
        a = self._call_tool(cid, run1, tools, "mock_dispatch", {"targetName": "t1", "batchLimit": 200, "requestKey": "k1"})
        b = self._call_tool(cid, run1, tools, "mock_dispatch", {"targetName": "t2", "batchLimit": 200, "requestKey": "k2"})
        self.assertTrue(a["ok"])
        self.assertTrue(b["ok"])
        self.assertEqual(self.mcp.call_count("mock_dispatch"), 2)
        self.assertEqual(self._read_ledger(run_dir)["blockedBackpressure"], {})

        # 2. Recoverable error (no rejection code, no backpressure text, retryable!=False) does NOT block retry
        self.mcp.dispatch_handler = lambda _args: {
            "isError": False,
            "content": [{"type": "text", "text": json.dumps({"ok": False, "error": "typo in optional label"})}],
        }
        err_res = self._call_tool(cid, run1, tools, "mock_dispatch", {"targetName": "t3", "batchLimit": 200, "requestKey": "k3"})
        self.assertFalse(err_res["ok"])
        self.assertEqual(self._read_ledger(run_dir)["blockedBackpressure"], {})

        # 3. Structured rejection with isError=False & code="concurrency_rejected" DOES block retry
        self.mcp.dispatch_handler = lambda _args: {
            "isError": False,
            "structuredContent": {"ok": False, "code": "concurrency_rejected", "retryable": False},
            "content": [{"type": "text", "text": json.dumps({"ok": False, "code": "concurrency_rejected"})}],
        }
        rej = self._call_tool(cid, run1, tools, "mock_dispatch", {"targetName": "t3", "batchLimit": 200, "requestKey": "k4"})
        self.assertFalse(rej["ok"])
        self.assertEqual(rej.get("rejectionKind"), "concurrency_rejected")
        before_count = self.mcp.call_count("mock_dispatch")
        blocked = self._call_tool(cid, run1, tools, "mock_dispatch", {"targetName": "t3", "batchLimit": 200, "requestKey": "k5"})
        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["code"], "mutating_tool_backpressure_blocked")
        self.assertEqual(self.mcp.call_count("mock_dispatch"), before_count)

    # ── Acceptance 2: Unavailable status degraded guard + recovery on available:true ──

    def test_acceptance2_unavailable_status_keeps_readonly_open_and_blocks_dispatch_until_recovered(self) -> None:
        cid, run_dir, run_id = self._new_run("full")
        tools = self._inspect_map(cid)

        self.mcp.status_available = False
        self.mcp.status_nested_only = True
        st = self._call_tool(cid, run_id, tools, "mock_status", {})
        self.assertTrue(st["ok"])
        self.assertIs(self._read_ledger(run_dir)["lastStatusAvailable"], False)

        # ALL read-only diagnostic tools execute freely
        for ro_tool in ("mock_alerts", "mock_failures", "mock_catalog", "mock_quarantine"):
            res = self._call_tool(cid, run_id, tools, ro_tool, {})
            self.assertTrue(res["ok"], f"{ro_tool} should stay open when unavailable")
            self.assertEqual(self.mcp.call_count(ro_tool), 1)

        # Mutating dispatch is deterministically blocked before hitting MCP server
        blocked = self._call_tool(
            cid,
            run_id,
            tools,
            "mock_dispatch",
            {"targetName": "catalog-item-a", "batchLimit": 200, "requestKey": "req-down-1"},
        )
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["code"], "target_unavailable_write_blocked")
        self.assertIs(blocked["retryable"], False)
        self.assertEqual(self.mcp.call_count("mock_dispatch"), 0)

        # Once status recovers to available: true, writes unlock automatically
        self.mcp.status_available = True
        self.mcp.status_nested_only = False
        st2 = self._call_tool(cid, run_id, tools, "mock_status", {})
        self.assertTrue(st2["ok"])
        self.assertIs(self._read_ledger(run_dir)["lastStatusAvailable"], True)

        ok_dispatch = self._call_tool(
            cid,
            run_id,
            tools,
            "mock_dispatch",
            {"targetName": "catalog-item-a", "batchLimit": 200, "requestKey": "req-up-1"},
        )
        self.assertTrue(ok_dispatch["ok"])
        self.assertEqual(self.mcp.call_count("mock_dispatch"), 1)

    # ── Acceptance 3: Explicit parameter schema visibility & generic ID extraction ──

    def test_acceptance3_schema_visibility_and_generic_id_extraction(self) -> None:
        cid, run_dir, run_id = self._new_run("full")
        tools = self._inspect_map(cid)

        # Rule D: inspect preserves full parameter description, default, required, annotations
        dispatch_spec = tools["mock_dispatch"]["spec"]
        schema = dispatch_spec["inputSchema"]
        self.assertEqual(schema["required"], ["targetName", "batchLimit", "requestKey"])
        self.assertEqual(schema["properties"]["batchLimit"]["default"], 200)
        self.assertIn("maximum items", schema["properties"]["batchLimit"]["description"])
        self.assertEqual(dispatch_spec["annotations"]["readOnlyHint"], False)
        self.assertEqual(tools["mock_alert_ack"]["spec"]["annotations"]["idempotentHint"], True)

        # Rule C: generic batchId & id/jobId extracted cleanly; secret/URL strings rejected
        self.mcp.dispatch_handler = lambda _args: {
            "isError": False,
            "content": [{
                "type": "text",
                "text": json.dumps({
                    "ok": True,
                    "batchId": "batch-demo-1",
                    "jobId": "job-demo-7",
                    "id": "https://secret.example/token?api_key=leak",
                }),
            }],
        }
        res = self._call_tool(
            cid,
            run_id,
            tools,
            "mock_dispatch",
            {"targetName": "catalog-item-a", "batchLimit": 200, "requestKey": "req-formal-1"},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(self.mcp.tool_calls["mock_dispatch"][0]["batchLimit"], 200)

        ledger = self._read_ledger(run_dir)
        call_row = ledger["calls"][-1]
        self.assertTrue(call_row["ok"])
        self.assertEqual(call_row["extractedBatchIds"], ["batch-demo-1"])
        self.assertEqual(call_row["extractedIds"], ["job-demo-7"])
        self.assertNotIn("leak", json.dumps(ledger))

    # ── Event-Context Pre-Guards (event-guard-context.json contract) ──

    def test_event_context_pre_guards_matrix(self) -> None:
        # 1. Pre-blocked severe failure causes keep read-only open and block dispatch
        for cause in ("concurrency_rejected", "network_nas_outage", "disk_pressure"):
            with self.subTest(cause=cause):
                self.mcp.reset_counts()
                cid, run_dir, run_id = self._new_run("full")
                tools = self._inspect_map(cid)
                self._write_event_ctx(run_dir, runId=run_id, failureCause=cause, stationAvailable=True)

                ro = self._call_tool(cid, run_id, tools, "mock_alerts", {})
                self.assertTrue(ro["ok"])

                blocked = self._call_tool(
                    cid,
                    run_id,
                    tools,
                    "mock_dispatch",
                    {"targetName": "catalog-item-a", "batchLimit": 200, "requestKey": "req-c"},
                )
                self.assertFalse(blocked["ok"])
                self.assertTrue(blocked["blocked"])
                self.assertEqual(blocked["code"], "event_failure_cause_write_blocked")
                self.assertEqual(self.mcp.call_count("mock_dispatch"), 0)

        # 2. product_unregistered blocks matching targetName, keeps read-only & other valid catalog target open
        self.mcp.reset_counts()
        cid, run_dir, run_id = self._new_run("full")
        tools = self._inspect_map(cid)
        self._write_event_ctx(
            run_dir,
            runId=run_id,
            failureCause="product_unregistered",
            stationAvailable=True,
            targetName="unregistered-alpha",
        )
        cat = self._call_tool(cid, run_id, tools, "mock_catalog", {})
        self.assertTrue(cat["ok"])
        blocked_bad = self._call_tool(
            cid,
            run_id,
            tools,
            "mock_dispatch",
            {"targetName": "Unregistered-Alpha", "batchLimit": 200, "requestKey": "req-u1"},
        )
        self.assertTrue(blocked_bad["blocked"])
        self.assertEqual(blocked_bad["code"], "unregistered_target_write_blocked")
        self.assertEqual(self.mcp.call_count("mock_dispatch"), 0)

        ok_valid = self._call_tool(
            cid,
            run_id,
            tools,
            "mock_dispatch",
            {"targetName": "valid-beta", "batchLimit": 200, "requestKey": "req-u2"},
        )
        self.assertTrue(ok_valid["ok"])
        self.assertEqual(self.mcp.call_count("mock_dispatch"), 1)

        # 3. worker_exit + stationAvailable=False blocks dispatch, allows idempotent alert-ack, unlocks on available=True
        self.mcp.reset_counts()
        cid, run_dir, run_id = self._new_run("full")
        tools = self._inspect_map(cid)
        self._write_event_ctx(
            run_dir,
            runId=run_id,
            failureCause="worker_exit",
            stationAvailable=False,
        )
        ack = self._call_tool(cid, run_id, tools, "mock_alert_ack", {"alertId": "alert-1"})
        self.assertTrue(ack["ok"])
        self.assertEqual(self.mcp.call_count("mock_alert_ack"), 1)

        blocked_down = self._call_tool(
            cid,
            run_id,
            tools,
            "mock_dispatch",
            {"targetName": "catalog-item-a", "batchLimit": 200, "requestKey": "req-w1"},
        )
        self.assertTrue(blocked_down["blocked"])
        self.assertEqual(blocked_down["code"], "target_unavailable_write_blocked")
        self.assertEqual(self.mcp.call_count("mock_dispatch"), 0)

        self.mcp.status_available = True
        self._call_tool(cid, run_id, tools, "mock_status", {})
        unlocked = self._call_tool(
            cid,
            run_id,
            tools,
            "mock_dispatch",
            {"targetName": "catalog-item-a", "batchLimit": 200, "requestKey": "req-w2"},
        )
        self.assertTrue(unlocked["ok"])
        self.assertEqual(self.mcp.call_count("mock_dispatch"), 1)

        # 4. no_recipe / worker_exit / delivery_stall / unknown do NOT pre-block when available, while Rule A stays active
        for cause in ("no_recipe", "worker_exit", "delivery_stall", "unknown"):
            with self.subTest(allowed_cause=cause):
                self.mcp.reset_counts()
                self.mcp.dispatch_handler = lambda _args: {
                    "isError": True,
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "code": "slot_full"})}],
                }
                cid, run_dir, run_id = self._new_run("full")
                tools = self._inspect_map(cid)
                self._write_event_ctx(run_dir, runId=run_id, failureCause=cause, stationAvailable=True)

                first = self._call_tool(
                    cid,
                    run_id,
                    tools,
                    "mock_dispatch",
                    {"targetName": "catalog-item-a", "batchLimit": 200, "requestKey": "req-a1"},
                )
                self.assertFalse(first["ok"])
                self.assertFalse(first.get("blocked", False))
                self.assertEqual(self.mcp.call_count("mock_dispatch"), 1)

                second = self._call_tool(
                    cid,
                    run_id,
                    tools,
                    "mock_dispatch",
                    {"targetName": "catalog-item-a", "batchLimit": 200, "requestKey": "req-a2"},
                )
                self.assertTrue(second["blocked"])
                self.assertEqual(second["code"], "mutating_tool_backpressure_blocked")
                self.assertEqual(self.mcp.call_count("mock_dispatch"), 1)

        # 5. Stale event-guard-context.json from another runId does NOT block a fresh run
        self.mcp.reset_counts()
        self.mcp.dispatch_handler = None
        cid, run_dir, run_old = self._new_run("full")
        tools = self._inspect_map(cid)
        self._write_event_ctx(run_dir, runId=run_old, failureCause="concurrency_rejected", stationAvailable=False)
        run_fresh = uuid.uuid4().hex
        self._switch_run(cid, run_dir, run_fresh)
        fresh_ok = self._call_tool(
            cid,
            run_fresh,
            tools,
            "mock_dispatch",
            {"targetName": "catalog-item-a", "batchLimit": 200, "requestKey": "req-fresh"},
        )
        self.assertTrue(fresh_ok["ok"])
        self.assertEqual(self.mcp.call_count("mock_dispatch"), 1)

    # ── Host MCP zero installed.json write invariant ──

    def test_host_mcp_never_writes_installed_json(self) -> None:
        cid, run_dir, run_id = self._new_run("full")
        tools = self._inspect_map(cid)
        res = self._call_tool(
            cid,
            run_id,
            tools,
            "mock_dispatch",
            {"targetName": "catalog-item-a", "batchLimit": 200, "requestKey": "req-clean"},
        )
        self.assertTrue(res["ok"])
        self.assertTrue((run_dir / "mcp-call-ledger.json").is_file())
        installed_path = plugins.directory() / "installed.json"
        self.assertFalse(installed_path.exists())
        self.assertEqual(plugins.state()["plugins"], {})

    # ── Headless cold-start zero Keychain/CLI-prewarm/subprocess audit regression ──

    def test_headless_cold_start_avoids_keychain_cli_prewarm_and_subprocesses_before_ready(self) -> None:
        probe_code = """
import json, os, pathlib, subprocess, sys, tempfile, threading, time
sys.path.insert(0, sys.argv[1])
sp_calls = []
orig_popen = subprocess.Popen
class _TracePopen(orig_popen):
    def __init__(self, *a, **kw):
        sp_calls.append(a[:1])
        super().__init__(*a, **kw)
subprocess.Popen = _TracePopen
orig_run = subprocess.run
def _trace_run(*a, **kw):
    sp_calls.append(a[:1])
    return orig_run(*a, **kw)
subprocess.run = _trace_run
with tempfile.TemporaryDirectory() as td:
    td_path = pathlib.Path(td)
    ready_file = td_path / "ready.json"
    os.environ["HARNESS_DATA"] = str(td_path / "data")
    os.environ["HARNESS_SANDBOX_LIFECYCLE_ROOT"] = str(td_path / "sb")
    import bin.server as S
    snap = {}
    orig_write = S._write_ready_file
    def _wrap(*a, **kw):
        snap["mods"] = sorted(m for m in sys.modules if m.startswith("loop"))
        snap["sp"] = len(sp_calls)
        snap["disable_prewarm"] = os.environ.get("MODOT_DISABLE_CLI_PREWARM")
        return orig_write(*a, **kw)
    S._write_ready_file = _wrap
    def _stop():
        for _ in range(300):
            if ready_file.exists():
                time.sleep(0.05)
                S._request_shutdown(delay=0.0)
                return
            time.sleep(0.02)
        S._request_shutdown(delay=0.0)
    th = threading.Thread(target=_stop, daemon=True)
    th.start()
    rc = S.main(["--port", "0", "--data-dir", str(td_path / "data"), "--headless", "--ready-file", str(ready_file)])
    th.join(timeout=3)
    print("AUDIT_JSON:" + json.dumps({"rc": rc, **snap}))
"""
        proc = subprocess.run(
            [sys.executable, "-c", probe_code, str(ROOT)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        audit_line = next(
            (line[len("AUDIT_JSON:"):] for line in proc.stdout.splitlines() if line.startswith("AUDIT_JSON:")),
            "",
        )
        self.assertTrue(audit_line, msg=proc.stdout + "\n" + proc.stderr)
        audit = json.loads(audit_line)
        self.assertEqual(audit["rc"], 0)
        self.assertEqual(audit["disable_prewarm"], "1")
        self.assertEqual(audit["sp"], 0)
        loaded_mods = set(audit["mods"])
        self.assertNotIn("loop.plugin_connections", loaded_mods)
        self.assertNotIn("loop.cli_engines", loaded_mods)
        self.assertNotIn("loop.atlas_sidecar", loaded_mods)


if __name__ == "__main__":
    unittest.main()
