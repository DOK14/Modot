#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0-03 回归与全矩阵验收测试：暖池已执行提示后断流/丢首帧严禁自动回退重复拉起单次进程。

覆盖范围（每项标明协议替身 vs 真实本地子进程）：
  1. test_01_repro_warm_written_drop_before_first_frame_no_oneshot_retry
     [HTTP 协议替身 + 真实本地 oneshot 子进程（验证 0 次启动）]
     复现核心反例：warm-turn 写 warm 后在首帧前断流，warm-stop 返回 stopped=false。
  2. test_02_presubmit_explicit_reject_and_init_failures_fallback_single_oneshot
     [建连失败 / HTTP 400&503 / 真实 StreamJsonWarmPool pool_full & spawn 失败 / 真实 CodexAppServerPool 握手前初始化失败 + 真实本地 oneshot 子进程]
     确证未提交时正常回退单次执行，单次只启动 1 次，副作用计数 = 1。
  3. test_03_warm_written_drop_before_ready_all_four_stop_variants
     [HTTP 协议替身 + 真实本地 oneshot 子进程（0 次启动）]
     首帧前断流 + warm-stop 分别返回 false / true / timeout / connection_error，
     同时验证上层 classify_cli_transient_failure 拒绝自动重试。
  4. test_04_http_headers_lost_after_submit_no_resend_and_recovery
     [变体 A: HTTP 协议替身丢头无法核实; 变体 B: 真实 StreamJsonWarmPool 暖子进程 + WarmDispatchManager 丢头后 /warm-attach 续接恢复]
  5. test_05_midstream_drops_preserve_output_reuse_terminal_and_never_resend
     [HTTP 协议替身 + 真实工作区文件改动 + 真实本地 oneshot 子进程（0 次启动）]
     覆盖：收到 ready 后断流、正文后缺 end（保留已收文本与工作区改动）、非暖池协议错误帧、已有终态后断连（复用终态）。
  6. test_06_stale_warm_stop_cannot_kill_new_dispatch_generic_and_codex
     [真实本地暖子进程：通用 StreamJsonWarmPool(AGY) + CodexAppServerPool(Codex) + WarmDispatchManager]
     旧 dispatchId / 旧 runId 的迟到 warm-stop 绝不终止新派发，也不误杀已恢复空闲的暖进程。
  7. test_07_normal_slow_handshake_long_reply_user_stop_and_network_recovery
     [真实本地暖子进程：CodexAppServerPool 慢握手与长回复 + <3s 用户停止不回退 + 通用池与 Codex 池强制断流后 /warm-attach 恢复 + 主动重连/重复提交同 dispatchId 复查计数=1]
  8. test_08_subsequent_genuine_turns_real_server_routes_and_oneshot_entry
     [真实 bin/server.py H 路由 + 真实 StreamJsonWarmPool 暖子进程 + 真实 CodexAppServerPool 暖子进程 + 真实正常 oneshot 入口]
     验证真实服务端路由 /warm-turn /warm-attach /warm-status /warm-stop、新一轮真正用户请求不被吞掉，以及原有单次执行入口正常。
"""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import cli_engines as CE  # noqa: E402
from loop import cli_warm_pool as CWP  # noqa: E402
from loop import codex_app_server_pool as CSP  # noqa: E402


def _make_py_shim(root: Path, name: str, script_body: str) -> Path:
    py_file = root / f"{name}.py"
    py_file.write_text(script_body, encoding="utf-8")
    if sys.platform == "win32":
        shim = root / f"{name}.cmd"
        shim.write_text(f'@echo off\r\n"{sys.executable}" -u "{py_file}" %*\r\n', encoding="utf-8")
        return shim
    shim = root / f"{name}.sh"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -u "{py_file}" "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return shim


def _post_json(host: str, port: int, path: str, body: dict, token: str, timeout: float = 5.0) -> tuple[int, dict]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(
            "POST",
            path,
            body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "X-Modot-Mcp-Token": token,
            },
        )
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        except ValueError:
            data = {"raw": raw.decode("utf-8", errors="replace")}
        return resp.status, data
    finally:
        conn.close()


def _post_ndjson_lines(host: str, port: int, path: str, body: dict, token: str, timeout: float = 10.0) -> tuple[int, list[dict]]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(
            "POST",
            path,
            body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "X-Modot-Mcp-Token": token,
            },
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        rows: list[dict] = []
        for ln in raw.splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                rows.append(json.loads(s))
            except ValueError:
                rows.append({"raw": s})
        return resp.status, rows
    finally:
        conn.close()


def _make_agy_oneshot_shim(root: Path, counter_file: Path, name: str = "fake_agy_oneshot", tag: str = "oneshot") -> Path:
    return _make_py_shim(
        root,
        name,
        textwrap.dedent(f"""\
            import json
            with open({str(counter_file)!r}, "a", encoding="utf-8") as f:
                f.write({(tag + "\n")!r})
                f.flush()
            print(json.dumps({{
                "event": "result",
                "result": {{
                    "status": "SUCCESS",
                    "response": "ONESHOT_DONE",
                    "conversation_id": "agy-oneshot-1",
                }},
            }}), flush=True)
        """),
    )


def _make_codex_oneshot_shim(root: Path, counter_file: Path, name: str = "fake_codex_oneshot", tag: str = "oneshot") -> Path:
    return _make_py_shim(
        root,
        name,
        textwrap.dedent(f"""\
            import json
            with open({str(counter_file)!r}, "a", encoding="utf-8") as f:
                f.write({(tag + "\n")!r})
                f.flush()
            print(json.dumps({{"type": "thread.started", "thread_id": "cx-oneshot-1"}}), flush=True)
            print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "CODEX_ONESHOT_OK"}}}}), flush=True)
            print(json.dumps({{"type": "turn.completed"}}), flush=True)
        """),
    )


def _make_agy_warm_shim(
    root: Path,
    counter_file: Path,
    *,
    name: str = "fake_agy_warm",
    chunks: list[str] | None = None,
    chunk_delay: float = 0.0,
    gate_file: Path | None = None,
    gate_turn_index: int = 0,
    ready_marker_file: Path | None = None,
) -> Path:
    """真实本地 AGY stream-json 常驻暖子进程替身：从 stdin 读取每轮 NDJSON，追加计数并输出标准 AGY 事件。"""
    chunks_val = chunks if chunks is not None else ["WARM_CHUNK_1 ", "WARM_CHUNK_2"]
    return _make_py_shim(
        root,
        name,
        textwrap.dedent(f"""\
            import json, os, sys, time
            from pathlib import Path

            counter = Path({str(counter_file)!r})
            gate = Path({str(gate_file)!r}) if {gate_file is not None!r} else None
            marker = Path({str(ready_marker_file)!r}) if {ready_marker_file is not None!r} else None
            chunks = {chunks_val!r}
            chunk_delay = {float(chunk_delay)!r}
            gate_turn = {int(gate_turn_index)!r}
            turn_n = 0

            for raw in sys.stdin:
                s = raw.strip()
                if not s:
                    continue
                turn_n += 1
                with open(counter, "a", encoding="utf-8") as fh:
                    fh.write(f"warm:agy:{{turn_n}}:{{os.getpid()}}\\n")
                    fh.flush()
                print(json.dumps({{"event": "init", "conversation_id": f"agy-warm-sid-{{os.getpid()}}"}}), flush=True)
                if marker is not None and (gate_turn == 0 or turn_n == gate_turn):
                    marker.write_text(f"{{turn_n}}:{{os.getpid()}}", encoding="utf-8")
                if gate is not None and (gate_turn == 0 or turn_n == gate_turn):
                    dl = time.monotonic() + 10.0
                    while time.monotonic() < dl and not gate.is_file():
                        time.sleep(0.02)
                full_parts = []
                for idx, ch in enumerate(chunks):
                    if chunk_delay > 0:
                        time.sleep(chunk_delay)
                    full_parts.append(ch)
                    print(json.dumps({{
                        "event": "step_update",
                        "step_update": {{
                            "conversation_id": f"agy-warm-sid-{{os.getpid()}}",
                            "step_type": "agent_response",
                            "step_index": idx,
                            "state": "RUNNING",
                            "text_delta": ch,
                        }},
                    }}), flush=True)
                final_txt = "".join(full_parts) + f"[t{{turn_n}}]"
                print(json.dumps({{
                    "event": "result",
                    "result": {{
                        "status": "SUCCESS",
                        "response": final_txt,
                        "conversation_id": f"agy-warm-sid-{{os.getpid()}}",
                    }},
                }}), flush=True)
        """),
    )


def _make_codex_app_server_shim(
    root: Path,
    counter_file: Path,
    *,
    name: str = "fake_codex_app_server",
    init_delay: float = 0.0,
    init_error: str = "",
    chunks: list[str] | None = None,
    chunk_delay: float = 0.0,
    gate_file: Path | None = None,
    gate_turn_index: int = 0,
    ready_marker_file: Path | None = None,
) -> Path:
    """真实本地 Codex `app-server --stdio` JSON-RPC 常驻子进程替身。"""
    chunks_val = chunks if chunks is not None else ["CX_PART_1 ", "CX_PART_2"]
    return _make_py_shim(
        root,
        name,
        textwrap.dedent(f"""\
            import json, os, sys, time
            from pathlib import Path

            counter = Path({str(counter_file)!r})
            gate = Path({str(gate_file)!r}) if {gate_file is not None!r} else None
            marker = Path({str(ready_marker_file)!r}) if {ready_marker_file is not None!r} else None
            init_delay = {float(init_delay)!r}
            init_error = {str(init_error)!r}
            chunks = {chunks_val!r}
            chunk_delay = {float(chunk_delay)!r}
            gate_turn = {int(gate_turn_index)!r}
            thread_id = f"cx-thread-{{os.getpid()}}"
            turn_n = 0

            for raw in sys.stdin:
                s = raw.strip()
                if not s:
                    continue
                msg = json.loads(s)
                meth = msg.get("method")
                mid = msg.get("id")
                if meth == "initialize":
                    if init_delay > 0:
                        time.sleep(init_delay)
                    if init_error:
                        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32000, "message": init_error}}}}), flush=True)
                        break
                    print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"serverInfo": {{"name": "fake-codex"}}}}}}), flush=True)
                elif meth == "initialized":
                    continue
                elif meth in ("thread/start", "thread/resume"):
                    req_tid = (msg.get("params") or {{}}).get("threadId")
                    if req_tid:
                        thread_id = str(req_tid)
                    print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"thread": {{"id": thread_id}}}}}}), flush=True)
                elif meth == "turn/start":
                    turn_n += 1
                    tid = f"cx-turn-{{turn_n}}"
                    with open(counter, "a", encoding="utf-8") as fh:
                        fh.write(f"warm:codex:{{turn_n}}:{{os.getpid()}}\\n")
                        fh.flush()
                    print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"turn": {{"id": tid}}}}}}), flush=True)
                    print(json.dumps({{"jsonrpc": "2.0", "method": "turn/started", "params": {{"threadId": thread_id, "turn": {{"id": tid}}}}}}), flush=True)
                    if marker is not None and (gate_turn == 0 or turn_n == gate_turn):
                        marker.write_text(f"{{turn_n}}:{{os.getpid()}}", encoding="utf-8")
                    if gate is not None and (gate_turn == 0 or turn_n == gate_turn):
                        dl = time.monotonic() + 10.0
                        while time.monotonic() < dl and not gate.is_file():
                            time.sleep(0.02)
                    full_parts = []
                    for ch in chunks:
                        if chunk_delay > 0:
                            time.sleep(chunk_delay)
                        full_parts.append(ch)
                        print(json.dumps({{
                            "jsonrpc": "2.0",
                            "method": "item/agentMessage/delta",
                            "params": {{"threadId": thread_id, "itemId": f"msg-{{turn_n}}", "delta": ch}},
                        }}), flush=True)
                    final_txt = "".join(full_parts) + f"[t{{turn_n}}]"
                    print(json.dumps({{
                        "jsonrpc": "2.0",
                        "method": "item/completed",
                        "params": {{"threadId": thread_id, "item": {{"type": "agentMessage", "id": f"msg-{{turn_n}}", "text": final_txt}}}},
                    }}), flush=True)
                    print(json.dumps({{
                        "jsonrpc": "2.0",
                        "method": "turn/completed",
                        "params": {{"threadId": thread_id, "turn": {{"id": tid, "status": "completed"}}}},
                    }}), flush=True)
                elif meth == "turn/interrupt":
                    print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{}}}}), flush=True)
                    print(json.dumps({{
                        "jsonrpc": "2.0",
                        "method": "turn/completed",
                        "params": {{"threadId": thread_id, "turn": {{"id": "interrupted", "status": "interrupted"}}}},
                    }}), flush=True)
        """),
    )


def _start_dispatch_http_server(
    *,
    pools: dict[str, object],
    dispatch_mgr: CWP.WarmDispatchManager,
    exe_by_engine: dict[str, str],
    drop_policy: dict[str, object] | None = None,
) -> tuple[ThreadingHTTPServer, int, threading.Thread, dict]:
    """启动支持真实 WarmDispatchManager 的本地 HTTP 服务（可按需注入断流/丢头时机以验证 /warm-attach 恢复）。"""
    policy = drop_policy if drop_policy is not None else {}
    telemetry: dict[str, list] = {
        "warm_turn_reqs": [],
        "warm_attach_reqs": [],
        "warm_status_reqs": [],
        "warm_stop_reqs": [],
        "warm_stop_resps": [],
    }
    t_lock = threading.Lock()

    class _DispatchHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send_json(self, obj: dict, code: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            body = json.loads(raw.decode("utf-8"))

            if self.path == "/api/v2/cli-engines/warm-turn":
                with t_lock:
                    telemetry["warm_turn_reqs"].append(dict(body))
                eid = str(body.get("engineId") or "agy").strip().lower()
                cid = str(body.get("conversationId") or "").strip()
                rid = str(body.get("runId") or "")
                did = str(body.get("dispatchId") or "").strip()
                pool = pools.get(eid)
                if pool is None:
                    return self._send_json({"ok": False, "code": "warm_pool_unsupported", "submitted": False, "safeFallback": True}, 400)
                rec, _ = dispatch_mgr.start_or_get_dispatch(
                    pool=pool,
                    dispatch_id=did,
                    conversation_id=cid,
                    engine_id=eid,
                    run_id=rid,
                    turn_kwargs={
                        "conversation_id": cid,
                        "run_id": rid,
                        "prompt": str(body.get("prompt") or ""),
                        "cwd": str(body.get("cwd") or ""),
                        "exe": exe_by_engine[eid],
                        "model": str(body.get("model") or ""),
                        "effort": str(body.get("effort") or ""),
                        "permission_mode": str(body.get("permissionMode") or "workspace"),
                        "resume_session_id": str(body.get("resumeSessionId") or ""),
                        "mcp_endpoint": "",
                        "mcp_groups": [],
                        "extra_read_dirs": [],
                    },
                )

                # 可选注入：提交后丢失 HTTP 响应头（等待后台提交完成后直接断开连接）
                if policy.get("drop_headers_once"):
                    policy["drop_headers_once"] = False
                    dl = time.monotonic() + 5.0
                    while time.monotonic() < dl:
                        snap = rec.snapshot()
                        if snap["submitted"] or snap["done"]:
                            break
                        time.sleep(0.01)
                    self.close_connection = True
                    return

                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

                # 可选注入：首帧前断开连接（等待后台已提交写入后立刻断流，不发出 ready/正文/end）
                if policy.get("drop_before_ready_once"):
                    policy["drop_before_ready_once"] = False
                    dl = time.monotonic() + 5.0
                    while time.monotonic() < dl:
                        snap = rec.snapshot()
                        if snap["submitted"] or snap["done"]:
                            break
                        time.sleep(0.01)
                    return

                drop_after_n = policy.get("drop_after_frames_once")
                sent = 0
                try:
                    for ln in dispatch_mgr.stream_dispatch(rec, from_seq=0, include_attach_header=False):
                        if drop_after_n is not None and sent >= int(drop_after_n):
                            policy["drop_after_frames_once"] = None
                            return
                        self.wfile.write((ln + "\n").encode("utf-8"))
                        self.wfile.flush()
                        sent += 1
                except OSError:
                    pass
                return

            if self.path == "/api/v2/cli-engines/warm-attach":
                with t_lock:
                    telemetry["warm_attach_reqs"].append(dict(body))
                rec = dispatch_mgr.get_dispatch(
                    str(body.get("dispatchId") or ""),
                    conversation_id=str(body.get("conversationId") or ""),
                    engine_id=str(body.get("engineId") or ""),
                )
                if rec is None:
                    return self._send_json({"ok": False, "found": False, "code": "dispatch_not_found"}, 404)
                from_seq = max(0, int(body.get("fromSeq") or 0))
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                try:
                    for ln in dispatch_mgr.stream_dispatch(rec, from_seq=from_seq, include_attach_header=True):
                        self.wfile.write((ln + "\n").encode("utf-8"))
                        self.wfile.flush()
                except OSError:
                    pass
                return

            if self.path == "/api/v2/cli-engines/warm-status":
                with t_lock:
                    telemetry["warm_status_reqs"].append(dict(body))
                snap = dispatch_mgr.status_snapshot(
                    str(body.get("dispatchId") or ""),
                    conversation_id=str(body.get("conversationId") or ""),
                    engine_id=str(body.get("engineId") or ""),
                    from_seq=max(0, int(body.get("fromSeq") or 0)),
                    include_frames=bool(body.get("includeFrames")),
                )
                if snap is None:
                    return self._send_json({"ok": False, "found": False, "code": "dispatch_not_found"}, 404)
                return self._send_json(snap, 200)

            if self.path == "/api/v2/cli-engines/warm-stop":
                with t_lock:
                    telemetry["warm_stop_reqs"].append(dict(body))
                res = dispatch_mgr.abort_dispatch(
                    str(body.get("conversationId") or ""),
                    engine_id=str(body.get("engineId") or ""),
                    dispatch_id=str(body.get("dispatchId") or ""),
                    run_id=str(body.get("runId") or ""),
                    pool_resolver=lambda eid: pools.get(eid),
                )
                resp_obj = {"ok": True, **res}
                with t_lock:
                    telemetry["warm_stop_resps"].append(resp_obj)
                return self._send_json(resp_obj, 200)

            self._send_json({"ok": False, "error": "not_found"}, 404)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _DispatchHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port, t, telemetry


class TestP0WarmTurnDedup(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="modot-p0-03-warm-dedup-")
        self.tmp = Path(self._tmp.name)
        self.work = self.tmp / "workspace"
        self.work.mkdir()
        # 计数文件放到被测检出目录以外，避免干扰工作区 diff
        self.counter_dir = self.tmp / "external_counter"
        self.counter_dir.mkdir()
        self.counter_file = self.counter_dir / "exec_log.txt"
        self.cfg_path = self.tmp / "cli_engines.json"
        self._env = mock.patch.dict(
            os.environ,
            {
                "HARNESS_CLI_ENGINES": str(self.cfg_path),
                "MODOT_CLI_WARM_DISABLED": "0",
                "MODOT_AGY_WARM": "1",
                "MODOT_CODEX_WARM": "1",
                "MODOT_WORKBUDDY_WARM": "1",
            },
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _reset_counter(self, name: str = "exec_log.txt") -> Path:
        p = self.counter_dir / name
        if p.exists():
            p.unlink()
        return p

    def _read_lines(self, path: Path | None = None) -> list[str]:
        p = path or self.counter_file
        if not p.is_file():
            return []
        return [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    # ── 1. 核心反例回归（P0-03 spec 可重复本地复现） ──

    def test_cancelling_warm_config_wait_does_not_start_oneshot(self) -> None:
        from dataclasses import replace
        from loop.engines import agy

        def cancel_while_preparing(*args, **kwargs):
            pool.abort_session("conv")
            agy.prepare_workspace_json_overlay(self.work, ".mcp.json", {"test": "A"})
            self.fail("expected the active reservation cancellation to interrupt the overlay")

        pool = CWP.StreamJsonWarmPool(replace(CWP.AGY_WARM_SPEC, build_command=cancel_while_preparing))
        try:
            with mock.patch.object(agy, "_overlay_state_dir", return_value=self.tmp):
                frames = list(pool.run_turn_stream(
                    conversation_id="conv", run_id="run", prompt="hi", cwd=str(self.work), exe="fake",
                ))
            self.assertEqual([json.loads(f) for f in frames], [{"_modot_warm_end": True, "aborted": True}])
            self.assertFalse((self.work / ".mcp.json").exists())
        finally:
            pool.shutdown_all()

    def test_late_abort_does_not_kill_successor_at_pool_lookup(self) -> None:
        manager = CWP.WarmDispatchManager()
        running = {name: threading.Event() for name in ("A", "B")}
        release = {name: threading.Event() for name in running}
        lookup = threading.Event()
        killed = []

        class Pool:
            def run_turn_stream(self, name):
                self.active = name
                yield '{"_modot_warm":true,"submitted":true}'
                running[name].set()
                release[name].wait(5)
                yield '{"_modot_warm_end":true,"ok":true}'

            def abort_session(self, cid):
                killed.append(self.active)
                release[self.active].set()
                return True

        pool = Pool()

        def start(name):
            return manager.start_or_get_dispatch(
                pool=pool, dispatch_id=name, conversation_id="conv", engine_id="codex",
                run_id=name, turn_kwargs={"name": name},
            )[0]

        def resolve(eid):
            lookup.set()
            running["B"].wait(5)
            return pool

        receipts = []
        a = start("A")
        self.assertTrue(running["A"].wait(3))
        stop = threading.Thread(target=lambda: receipts.append(manager.abort_dispatch(
            "conv", engine_id="codex", dispatch_id="A", run_id="A", pool_resolver=resolve,
        )), daemon=True)
        stop.start()
        self.assertTrue(lookup.wait(3))
        release["A"].set()
        a.worker.join(3)
        b = start("B")
        try:
            self.assertTrue(running["B"].wait(3))
            stop.join(3)
            self.assertEqual(killed, [])
            self.assertTrue(receipts[0]["stale"])
            self.assertFalse(receipts[0]["stopped"])
            self.assertFalse(b.done)
        finally:
            release["B"].set()
            b.worker.join(3)
        self.assertEqual(b.state, "completed")

    def test_eof_worker_failure_and_evicted_replay_are_not_success_or_retries(self) -> None:
        for case in ("exit_zero", "connection_reset", "worker_error", "evicted"):
            with self.subTest(case=case):
                manager = CWP.WarmDispatchManager(max_frames=64)
                writes = []

                class Pool:
                    def run_turn_stream(self, **kwargs):
                        writes.append(kwargs["prompt"])
                        yield '{"_modot_warm":true,"submitted":true}'
                        if case == "worker_error":
                            raise BrokenPipeError("broken pipe")
                        if case == "evicted":
                            yield '{"type":"assistant","message":{"id":"a","content":[{"type":"text","text":"lost"}]}}'
                            for _ in range(63):
                                yield '{"type":"system"}'
                            yield '{"_modot_warm_end":true,"ok":true}'
                            return
                        yield json.dumps({
                            "_modot_warm_end": True, "eof": True, "exitCode": int(case != "exit_zero"),
                            "stderr": ["connection reset"] if case == "connection_reset" else [],
                        })

                srv, port, thread, telemetry = _start_dispatch_http_server(
                    pools={"workbuddy": Pool()}, dispatch_mgr=manager,
                    exe_by_engine={"workbuddy": "fake"},
                    drop_policy={"drop_headers_once": case == "evicted"},
                )
                try:
                    with mock.patch.object(CE, "detect_executable", return_value=("fake", True)):
                        result = CE.run_cli_turn(
                            engine_id="workbuddy", prompt="one request", cwd=self.work,
                            conversation_id="conv", run_id="run", dispatch_id=case,
                            mcp_endpoint=f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call",
                            mcp_token="fake", timeout_sec=5,
                        )
                    self.assertEqual(len(writes), 1)
                    self.assertEqual(len(telemetry["warm_turn_reqs"]), 1)
                    self.assertEqual({r["dispatchId"] for r in telemetry["warm_attach_reqs"]}, {case})
                    self.assertFalse(result["ok"])
                    self.assertFalse(CE.classify_cli_transient_failure(result)[0])
                    if case == "evicted":
                        self.assertTrue(result["incomplete"])
                        self.assertEqual(result["code"], "incomplete_stream")
                    else:
                        self.assertTrue(result["unverified"])
                        self.assertEqual(result["code"], "warm_result_unverified")
                        # The EOF/error frame counts once. A completed dispatch with
                        # no remaining frames needs no further attach attempts.
                        self.assertEqual([r["fromSeq"] for r in telemetry["warm_attach_reqs"]], [2])
                finally:
                    srv.shutdown()
                    srv.server_close()
                    thread.join(2)

    def test_01_repro_warm_written_drop_before_first_frame_no_oneshot_retry(self) -> None:
        """[协议替身 + 真实 oneshot 替身] 暖池已写 warm 后首帧前断流，warm-stop 返回 stopped=false，绝不拉起 oneshot。"""
        counter_file = self._reset_counter("t01.txt")
        warm_requests: list[dict] = []
        stop_requests: list[dict] = []
        oneshot_shim = _make_agy_oneshot_shim(self.tmp, counter_file, name="t01_agy_oneshot")

        class _DropBeforeReadyHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads((self.rfile.read(length) if length > 0 else b"{}").decode("utf-8"))
                if self.path == "/api/v2/cli-engines/warm-turn":
                    warm_requests.append(body)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    with open(counter_file, "a", encoding="utf-8") as fh:
                        fh.write("warm\n")
                        fh.flush()
                    return
                if self.path == "/api/v2/cli-engines/warm-stop":
                    stop_requests.append(body)
                    resp = json.dumps({"ok": True, "stopped": False}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                self.send_response(404)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _DropBeforeReadyHandler)
        port = srv.server_address[1]
        t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
        t_srv.start()
        try:
            ep = f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call"
            with mock.patch.object(CE, "detect_executable", return_value=(str(oneshot_shim), True)):
                res = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="execute once only",
                    cwd=self.work,
                    conversation_id="conv-p0-03-repro",
                    run_id="run-p0-03-repro-1",
                    mcp_endpoint=ep,
                    mcp_token="fake-token-p0-03",
                    timeout_sec=10.0,
                )
        finally:
            srv.shutdown()
            srv.server_close()
            t_srv.join(timeout=2.0)

        lines = self._read_lines(counter_file)
        self.assertEqual(len(warm_requests), 1)
        self.assertEqual(warm_requests[0].get("runId"), "run-p0-03-repro-1")
        self.assertTrue(warm_requests[0].get("dispatchId"))
        self.assertEqual(len(stop_requests), 1)
        self.assertEqual(stop_requests[0].get("dispatchId"), warm_requests[0].get("dispatchId"))
        self.assertEqual(lines, ["warm"])
        self.assertFalse(res.get("ok"), res)
        self.assertFalse(res.get("stopped"), res)
        self.assertTrue(res.get("unverified"), res)
        self.assertEqual(res.get("code"), "warm_result_unverified", res)
        self.assertEqual((res.get("metrics") or {}).get("mode"), "warm", res)
        self.assertIn("结果待确认", str(res.get("error") or ""))
        self.assertEqual(CE.classify_cli_transient_failure(res), (False, ""))

    # ── 2. 验收表第 1 行：接单前明确拒绝 / 提交前初始化失败 -> 正常回退单次执行 ──

    def test_02_presubmit_explicit_reject_and_init_failures_fallback_single_oneshot(self) -> None:
        """[真实本地 oneshot 子进程 + 真实通用池与 Codex 池] 确证未提交时正常回退单次执行，副作用计数严格等于 1。"""
        # 2a. 端口拒绝连接（建连前失败，确证零字节发出）
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()
        c_2a = self._reset_counter("t02a.txt")
        shim_2a = _make_agy_oneshot_shim(self.tmp, c_2a, name="t02a_oneshot")
        with mock.patch.object(CE, "detect_executable", return_value=(str(shim_2a), True)):
            res_2a = CE.run_cli_turn(
                engine_id="agy",
                prompt="connect refused fallback",
                cwd=self.work,
                conversation_id="conv-2a",
                run_id="run-2a",
                mcp_endpoint=f"http://127.0.0.1:{closed_port}/api/v2/cli-engines/mcp-call",
                mcp_token="tok-2a",
                timeout_sec=10.0,
            )
        self.assertTrue(res_2a.get("ok"), res_2a)
        self.assertEqual((res_2a.get("metrics") or {}).get("mode"), "oneshot")
        self.assertEqual(self._read_lines(c_2a), ["oneshot"])

        # 2b. HTTP 400 / 503 接单前明确拒绝
        for http_code in (400, 503):
            c_2b = self._reset_counter(f"t02b_{http_code}.txt")
            shim_2b = _make_agy_oneshot_shim(self.tmp, c_2b, name=f"t02b_oneshot_{http_code}")

            class _RejectHandler(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or 0)
                    if length > 0:
                        self.rfile.read(length)
                    raw = json.dumps({"ok": False, "code": "pre_submit_reject", "submitted": False, "safeFallback": True}).encode("utf-8")
                    self.send_response(http_code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), _RejectHandler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with mock.patch.object(CE, "detect_executable", return_value=(str(shim_2b), True)):
                    res_2b = CE.run_cli_turn(
                        engine_id="agy",
                        prompt=f"reject {http_code}",
                        cwd=self.work,
                        conversation_id=f"conv-2b-{http_code}",
                        run_id=f"run-2b-{http_code}",
                        mcp_endpoint=f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call",
                        mcp_token="tok-2b",
                        timeout_sec=10.0,
                    )
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2.0)
            self.assertTrue(res_2b.get("ok"), res_2b)
            self.assertEqual((res_2b.get("metrics") or {}).get("mode"), "oneshot")
            self.assertEqual(self._read_lines(c_2b), ["oneshot"])

        # 2c. 真实 StreamJsonWarmPool spawn 失败（启动前失败未写入提示）-> 安全回退单次
        c_2c = self._reset_counter("t02c.txt")
        shim_2c_oneshot = _make_agy_oneshot_shim(self.tmp, c_2c, name="t02c_oneshot")
        agy_pool = CWP.StreamJsonWarmPool(CWP.AGY_WARM_SPEC, ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
        dm_2c = CWP.WarmDispatchManager()
        # 指向不存在的可执行文件触发 Popen FileNotFoundError（提交前失败）
        missing_exe = str(self.tmp / "nonexistent_agy_bin_12345.exe")
        srv_2c, port_2c, t_2c, _ = _start_dispatch_http_server(
            pools={"agy": agy_pool},
            dispatch_mgr=dm_2c,
            exe_by_engine={"agy": missing_exe},
        )
        try:
            with mock.patch.object(CE, "detect_executable", return_value=(str(shim_2c_oneshot), True)):
                res_2c = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="spawn init fail fallback",
                    cwd=self.work,
                    conversation_id="conv-2c",
                    run_id="run-2c",
                    mcp_endpoint=f"http://127.0.0.1:{port_2c}/api/v2/cli-engines/mcp-call",
                    mcp_token="tok-2c",
                    timeout_sec=10.0,
                )
        finally:
            srv_2c.shutdown()
            srv_2c.server_close()
            t_2c.join(timeout=2.0)
            dm_2c.shutdown_all()
            agy_pool.shutdown_all()
        self.assertTrue(res_2c.get("ok"), res_2c)
        self.assertEqual((res_2c.get("metrics") or {}).get("mode"), "oneshot")
        self.assertEqual(self._read_lines(c_2c), ["oneshot"])

        # 2d. 真实 CodexAppServerPool 握手 initialize 失败（turn/start 从未发送）-> 安全回退单次
        c_2d = self._reset_counter("t02d.txt")
        shim_2d_warm_fail = _make_codex_app_server_shim(
            self.tmp, c_2d, name="t02d_codex_init_fail", init_error="simulated init fail before submit"
        )
        shim_2d_oneshot = _make_codex_oneshot_shim(self.tmp, c_2d, name="t02d_codex_oneshot")
        cx_pool = CSP.CodexAppServerPool(ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
        dm_2d = CWP.WarmDispatchManager()
        srv_2d, port_2d, t_2d, tel_2d = _start_dispatch_http_server(
            pools={"codex": cx_pool},
            dispatch_mgr=dm_2d,
            exe_by_engine={"codex": str(shim_2d_warm_fail)},
        )
        try:
            with mock.patch.object(CE, "detect_executable", return_value=(str(shim_2d_oneshot), True)):
                res_2d = CE.run_cli_turn(
                    engine_id="codex",
                    prompt="codex init fail fallback",
                    cwd=self.work,
                    conversation_id="conv-2d",
                    run_id="run-2d",
                    mcp_endpoint=f"http://127.0.0.1:{port_2d}/api/v2/cli-engines/mcp-call",
                    mcp_token="tok-2d",
                    timeout_sec=10.0,
                )
        finally:
            srv_2d.shutdown()
            srv_2d.server_close()
            t_2d.join(timeout=2.0)
            dm_2d.shutdown_all()
            cx_pool.shutdown_all()
        self.assertTrue(res_2d.get("ok"), res_2d)
        self.assertEqual((res_2d.get("metrics") or {}).get("mode"), "oneshot")
        self.assertEqual(self._read_lines(c_2d), ["oneshot"])
        self.assertEqual(len(tel_2d["warm_stop_reqs"]), 1)

        # 2e. 真实 StreamJsonWarmPool `cwd_busy` 接单前明确拒绝 -> 安全回退单次，副作用计数 = 1
        c_2e = self._reset_counter("t02e.txt")
        shim_2e_oneshot = _make_agy_oneshot_shim(self.tmp, c_2e, name="t02e_oneshot")
        agy_pool_2e = CWP.StreamJsonWarmPool(CWP.AGY_WARM_SPEC, ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
        busy_resv = CWP._WarmSlotReservation(
            engine_id="agy",
            conversation_id="other-busy-conv",
            cwd=str(self.work),
            norm_cwd=CE._norm_dir(CE._canonical_cwd(self.work)),
            model="",
        )
        agy_pool_2e._sessions["other-busy-conv"] = busy_resv
        dm_2e = CWP.WarmDispatchManager()
        srv_2e, port_2e, t_2e, _ = _start_dispatch_http_server(
            pools={"agy": agy_pool_2e},
            dispatch_mgr=dm_2e,
            exe_by_engine={"agy": str(shim_2e_oneshot)},
        )
        try:
            with mock.patch.object(CE, "detect_executable", return_value=(str(shim_2e_oneshot), True)):
                res_2e = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="cwd busy fallback",
                    cwd=self.work,
                    conversation_id="conv-2e",
                    run_id="run-2e",
                    mcp_endpoint=f"http://127.0.0.1:{port_2e}/api/v2/cli-engines/mcp-call",
                    mcp_token="tok-2e",
                    timeout_sec=10.0,
                )
        finally:
            agy_pool_2e._sessions.pop("other-busy-conv", None)
            srv_2e.shutdown()
            srv_2e.server_close()
            t_2e.join(timeout=2.0)
            dm_2e.shutdown_all()
            agy_pool_2e.shutdown_all()
        self.assertTrue(res_2e.get("ok"), res_2e)
        self.assertEqual((res_2e.get("metrics") or {}).get("mode"), "oneshot")
        self.assertEqual(self._read_lines(c_2e), ["oneshot"])

    # ── 3. 验收表第 2 行：已写 warm，首帧前断开，warm-stop 四种变体均无 oneshot 且不报成功 ──

    def test_03_warm_written_drop_before_ready_all_four_stop_variants(self) -> None:
        """[协议替身 + 真实 oneshot 替身] warm-stop 分别返回 false / true / timeout / connection_error，4 变体均 0 次 oneshot。"""
        for variant in ("false", "true", "timeout", "connection_error"):
            with self.subTest(stop_variant=variant):
                c_file = self._reset_counter(f"t03_{variant}.txt")
                oneshot_shim = _make_agy_oneshot_shim(self.tmp, c_file, name=f"t03_oneshot_{variant}")
                stop_hits: list[dict] = []
                stop_release = threading.Event()

                class _VariantHandler(BaseHTTPRequestHandler):
                    def log_message(self, *a):
                        pass

                    def do_POST(self):
                        length = int(self.headers.get("Content-Length") or 0)
                        body = json.loads((self.rfile.read(length) if length > 0 else b"{}").decode("utf-8"))
                        if self.path == "/api/v2/cli-engines/warm-turn":
                            self.send_response(200)
                            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.close_connection = True
                            with open(c_file, "a", encoding="utf-8") as fh:
                                fh.write("warm\n")
                                fh.flush()
                            return
                        if self.path == "/api/v2/cli-engines/warm-stop":
                            stop_hits.append(body)
                            if variant == "timeout":
                                # 阻塞超过客户端 2.0s warm-stop 超时
                                stop_release.wait(timeout=3.5)
                                return
                            if variant == "connection_error":
                                # 模拟连接重置/丢失无响应
                                self.close_connection = True
                                return
                            stopped_val = (variant == "true")
                            raw = json.dumps({"ok": True, "stopped": stopped_val}).encode("utf-8")
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(raw)))
                            self.end_headers()
                            self.wfile.write(raw)
                            return
                        self.send_response(404)
                        self.end_headers()

                srv = ThreadingHTTPServer(("127.0.0.1", 0), _VariantHandler)
                port = srv.server_address[1]
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    with mock.patch.object(CE, "detect_executable", return_value=(str(oneshot_shim), True)):
                        res = CE.run_cli_turn(
                            engine_id="agy",
                            prompt=f"drop before ready ({variant})",
                            cwd=self.work,
                            conversation_id=f"conv-t03-{variant}",
                            run_id=f"run-t03-{variant}",
                            mcp_endpoint=f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call",
                            mcp_token="tok-t03",
                            timeout_sec=10.0,
                        )
                finally:
                    stop_release.set()
                    srv.shutdown()
                    srv.server_close()
                    t.join(timeout=2.0)

                self.assertEqual(self._read_lines(c_file), ["warm"], f"variant={variant} 绝不可拉起 oneshot")
                self.assertEqual(len(stop_hits), 1, f"variant={variant} 应尝试止损 1 次")
                self.assertFalse(res.get("ok"), f"variant={variant} 无法核实时绝不可报 ok=True: {res}")
                self.assertFalse(res.get("stopped"), f"variant={variant} 绝不可把未知伪装为已取消: {res}")
                self.assertTrue(res.get("unverified"), f"variant={variant}: {res}")
                self.assertEqual(res.get("code"), "warm_result_unverified")
                self.assertEqual((res.get("metrics") or {}).get("mode"), "warm")
                self.assertIn("结果待确认", str(res.get("error") or ""))
                # 上层 run-task.py 自动重试判定必须返回 False
                self.assertEqual(CE.classify_cli_transient_failure(res), (False, ""))

    # ── 4. 验收表第 3 行（提交后 HTTP 头丢失）：无法核实时不重发；服务端存活时经 /warm-attach 恢复 ──

    def test_04_http_headers_lost_after_submit_no_resend_and_recovery(self) -> None:
        """[变体 A 协议替身 + 变体 B 真实 AGY 暖子进程] 提交后 HTTP 头丢失不重发且可续接恢复。"""
        # 变体 A：服务端读完请求、写 warm 后在发任何 HTTP 状态行之前直接断开（且无 /warm-attach）
        c_a = self._reset_counter("t04a.txt")
        oneshot_a = _make_agy_oneshot_shim(self.tmp, c_a, name="t04a_oneshot")

        class _DropHeadersHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 0:
                    self.rfile.read(length)
                if self.path == "/api/v2/cli-engines/warm-turn":
                    with open(c_a, "a", encoding="utf-8") as fh:
                        fh.write("warm\n")
                        fh.flush()
                    # 不发任何 HTTP 头直接断开
                    self.close_connection = True
                    return
                if self.path == "/api/v2/cli-engines/warm-stop":
                    raw = b'{"ok": true, "stopped": false}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        srv_a = ThreadingHTTPServer(("127.0.0.1", 0), _DropHeadersHandler)
        port_a = srv_a.server_address[1]
        t_a = threading.Thread(target=srv_a.serve_forever, daemon=True)
        t_a.start()
        try:
            with mock.patch.object(CE, "detect_executable", return_value=(str(oneshot_a), True)):
                res_a = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="headers lost unverifiable",
                    cwd=self.work,
                    conversation_id="conv-t04a",
                    run_id="run-t04a",
                    mcp_endpoint=f"http://127.0.0.1:{port_a}/api/v2/cli-engines/mcp-call",
                    mcp_token="tok-t04a",
                    timeout_sec=10.0,
                )
        finally:
            srv_a.shutdown()
            srv_a.server_close()
            t_a.join(timeout=2.0)

        self.assertEqual(self._read_lines(c_a), ["warm"])
        self.assertFalse(res_a.get("ok"), res_a)
        self.assertTrue(res_a.get("unverified"), res_a)
        self.assertEqual((res_a.get("metrics") or {}).get("mode"), "warm")

        # 变体 B：真实 AGY 暖子进程 + WarmDispatchManager，首次 /warm-turn 在提交后丢 HTTP 头，客户端凭 /warm-attach 接回结果
        c_b = self._reset_counter("t04b.txt")
        warm_b = _make_agy_warm_shim(self.tmp, c_b, name="t04b_warm", chunks=["HDR_RECOVER_", "OK"], chunk_delay=0.05)
        oneshot_b = _make_agy_oneshot_shim(self.tmp, c_b, name="t04b_oneshot")
        agy_pool = CWP.StreamJsonWarmPool(CWP.AGY_WARM_SPEC, ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
        dm_b = CWP.WarmDispatchManager()
        srv_b, port_b, t_b, tel_b = _start_dispatch_http_server(
            pools={"agy": agy_pool},
            dispatch_mgr=dm_b,
            exe_by_engine={"agy": str(warm_b)},
            drop_policy={"drop_headers_once": True},
        )
        try:
            with mock.patch.object(CE, "detect_executable", return_value=(str(oneshot_b), True)):
                res_b = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="headers lost recoverable",
                    cwd=self.work,
                    conversation_id="conv-t04b",
                    run_id="run-t04b",
                    mcp_endpoint=f"http://127.0.0.1:{port_b}/api/v2/cli-engines/mcp-call",
                    mcp_token="tok-t04b",
                    timeout_sec=10.0,
                )
        finally:
            srv_b.shutdown()
            srv_b.server_close()
            t_b.join(timeout=2.0)
            dm_b.shutdown_all()
            agy_pool.shutdown_all()

        lines_b = self._read_lines(c_b)
        self.assertEqual(len(lines_b), 1, f"重连恢复后仅应执行 1 次暖进程: {lines_b}")
        self.assertTrue(lines_b[0].startswith("warm:agy:1:"), lines_b)
        self.assertGreaterEqual(len(tel_b["warm_attach_reqs"]), 1)
        self.assertEqual(len(tel_b["warm_turn_reqs"]), 1)
        self.assertTrue(res_b.get("ok"), res_b)
        self.assertEqual((res_b.get("metrics") or {}).get("mode"), "warm")
        self.assertIn("HDR_RECOVER_OK", str(res_b.get("text") or ""))

    # ── 5. 验收表第 3 行（ready 后断流 / 正文缺 end / 协议错误 / 已有终态后断连） ──

    def test_05_midstream_drops_preserve_output_reuse_terminal_and_never_resend(self) -> None:
        """[协议替身 + 工作区真实文件 + 真实 oneshot 替身] 验证四种中途异常均不重发、保留输出与文件并复用终态。"""
        # 5a. 收到 ready 后断流
        # 5b. 正文后缺 end（且写入工作区文件，验证已有输出与文件变更均保留）
        # 5c. 200 后收到非法非暖池协议文本（bad_protocol，绝不可回退 oneshot）
        # 5d. 收到适配器结构化终态 result 后、_modot_warm_end 前断开（复用已确认终态，ok=True）
        cases = ("after_ready", "text_without_end", "bad_protocol", "after_terminal_result")
        for case in cases:
            with self.subTest(midstream_case=case):
                c_file = self._reset_counter(f"t05_{case}.txt")
                oneshot_shim = _make_agy_oneshot_shim(self.tmp, c_file, name=f"t05_oneshot_{case}")
                ws_dir = self.tmp / f"ws_t05_{case}"
                ws_dir.mkdir(exist_ok=True)
                artifact_file = ws_dir / "partial_output.txt"

                class _MidDropHandler(BaseHTTPRequestHandler):
                    def log_message(self, *a):
                        pass

                    def do_POST(self):
                        length = int(self.headers.get("Content-Length") or 0)
                        if length > 0:
                            self.rfile.read(length)
                        if self.path == "/api/v2/cli-engines/warm-turn":
                            self.send_response(200)
                            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.close_connection = True
                            with open(c_file, "a", encoding="utf-8") as fh:
                                fh.write("warm\n")
                                fh.flush()
                            if case == "bad_protocol":
                                self.wfile.write(b"NOT_WARM_PROTOCOL_GARBAGE\n")
                                self.wfile.flush()
                                return
                            frames = [
                                json.dumps({"_modot_warm": True, "engineId": "agy", "warmHit": False, "pid": 4321, "submitted": True}),
                            ]
                            if case == "text_without_end":
                                artifact_file.write_text("KEEP_MY_WORK\n", encoding="utf-8")
                                frames.append(json.dumps({
                                    "event": "step_update",
                                    "step_update": {
                                        "conversation_id": "agy-mid-1",
                                        "step_type": "agent_response",
                                        "step_index": 0,
                                        "state": "RUNNING",
                                        "text_delta": "PARTIAL_TEXT_BEFORE_DROP",
                                    },
                                }))
                            elif case == "after_terminal_result":
                                frames.append(json.dumps({
                                    "event": "result",
                                    "result": {
                                        "status": "SUCCESS",
                                        "response": "CONFIRMED_TERMINAL_ANSWER",
                                        "conversation_id": "agy-term-1",
                                    },
                                }))
                            for f in frames:
                                self.wfile.write((f + "\n").encode("utf-8"))
                                self.wfile.flush()
                            return
                        if self.path == "/api/v2/cli-engines/warm-stop":
                            raw = b'{"ok": true, "stopped": true}'
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(raw)))
                            self.end_headers()
                            self.wfile.write(raw)
                            return
                        self.send_response(404)
                        self.end_headers()

                srv = ThreadingHTTPServer(("127.0.0.1", 0), _MidDropHandler)
                port = srv.server_address[1]
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    with mock.patch.object(CE, "detect_executable", return_value=(str(oneshot_shim), True)):
                        res = CE.run_cli_turn(
                            engine_id="agy",
                            prompt=f"midstream case {case}",
                            cwd=ws_dir,
                            conversation_id=f"conv-t05-{case}",
                            run_id=f"run-t05-{case}",
                            mcp_endpoint=f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call",
                            mcp_token="tok-t05",
                            timeout_sec=10.0,
                        )
                finally:
                    srv.shutdown()
                    srv.server_close()
                    t.join(timeout=2.0)

                self.assertEqual(self._read_lines(c_file), ["warm"], f"case={case} 绝不可触发 oneshot")
                self.assertEqual((res.get("metrics") or {}).get("mode"), "warm")
                if case == "after_terminal_result":
                    self.assertTrue(res.get("ok"), res)
                    self.assertEqual(res.get("text"), "CONFIRMED_TERMINAL_ANSWER")
                    self.assertEqual(res.get("externalSessionId"), "agy-term-1")
                else:
                    self.assertFalse(res.get("ok"), res)
                    self.assertTrue(res.get("unverified"), res)
                    self.assertEqual(res.get("code"), "warm_result_unverified")
                    if case == "text_without_end":
                        self.assertEqual(res.get("text"), "PARTIAL_TEXT_BEFORE_DROP")
                        self.assertTrue(artifact_file.is_file())
                        self.assertEqual(artifact_file.read_text(encoding="utf-8"), "KEEP_MY_WORK\n")
                        changed_paths = [c.get("path") for c in (res.get("turnChanges") or [])]
                        self.assertIn("partial_output.txt", changed_paths, res.get("turnChanges"))

    # ── 6. 验收表第 3 行（旧回执不终止新派发）：通用暖池 + Codex 专用池真实子进程双覆盖 ──

    def test_06_stale_warm_stop_cannot_kill_new_dispatch_generic_and_codex(self) -> None:
        """[真实本地暖子进程：AGY 通用池 + Codex 专用池] 迟到的旧 dispatchId/runId warm-stop 绝不误杀新一轮或健康暖进程。"""
        for eid in ("agy", "codex"):
            with self.subTest(engine=eid):
                c_file = self._reset_counter(f"t06_{eid}.txt")
                gate_file = self.tmp / f"gate_t06_{eid}.flag"
                marker_file = self.tmp / f"marker_t06_{eid}.txt"
                if eid == "agy":
                    warm_shim = _make_agy_warm_shim(
                        self.tmp, c_file, name="t06_agy_warm",
                        gate_file=gate_file, gate_turn_index=2, ready_marker_file=marker_file,
                    )
                    oneshot_shim = _make_agy_oneshot_shim(self.tmp, c_file, name="t06_agy_oneshot")
                    pool = CWP.StreamJsonWarmPool(CWP.AGY_WARM_SPEC, ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
                else:
                    warm_shim = _make_codex_app_server_shim(
                        self.tmp, c_file, name="t06_codex_warm",
                        gate_file=gate_file, gate_turn_index=2, ready_marker_file=marker_file,
                    )
                    oneshot_shim = _make_codex_oneshot_shim(self.tmp, c_file, name="t06_codex_oneshot")
                    pool = CSP.CodexAppServerPool(ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)

                dm = CWP.WarmDispatchManager()
                srv, port, t_srv, _ = _start_dispatch_http_server(
                    pools={eid: pool},
                    dispatch_mgr=dm,
                    exe_by_engine={eid: str(warm_shim)},
                )
                try:
                    ep = f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call"
                    cid = f"conv-t06-{eid}"
                    with mock.patch.object(CE, "detect_executable", return_value=(str(oneshot_shim), True)):
                        # Turn 1：正常完成
                        res1 = CE.run_cli_turn(
                            engine_id=eid,
                            prompt="turn 1",
                            cwd=self.work,
                            conversation_id=cid,
                            run_id="run-1",
                            dispatch_id="disp-1",
                            mcp_endpoint=ep,
                            mcp_token="tok-t06",
                            timeout_sec=15.0,
                        )
                        self.assertTrue(res1.get("ok"), res1)
                        sid1 = res1.get("externalSessionId") or ""

                        # Turn 2：后台运行并停在 gate 上
                        res2_box: list[dict] = []

                        def _run_t2() -> None:
                            r = CE.run_cli_turn(
                                engine_id=eid,
                                prompt="turn 2",
                                cwd=self.work,
                                conversation_id=cid,
                                run_id="run-2",
                                dispatch_id="disp-2",
                                resume_session_id=sid1,
                                mcp_endpoint=ep,
                                mcp_token="tok-t06",
                                timeout_sec=15.0,
                            )
                            res2_box.append(r)

                        t2 = threading.Thread(target=_run_t2, daemon=True)
                        t2.start()

                        # 等待 Turn 2 真正进入暖进程执行
                        dl = time.monotonic() + 8.0
                        while time.monotonic() < dl and not marker_file.is_file():
                            time.sleep(0.02)
                        self.assertTrue(marker_file.is_file(), f"{eid} Turn 2 未进入暖进程")

                        # 发送三条迟到/过期 warm-stop（旧 dispatchId、未知 dispatchId、旧 runId），均不得中止 Turn 2！
                        st_a, body_a = _post_json(
                            "127.0.0.1", port, "/api/v2/cli-engines/warm-stop",
                            {"conversationId": cid, "engineId": eid, "runId": "run-1", "dispatchId": "disp-1"},
                            "tok-t06",
                        )
                        st_b, body_b = _post_json(
                            "127.0.0.1", port, "/api/v2/cli-engines/warm-stop",
                            {"conversationId": cid, "engineId": eid, "runId": "run-old", "dispatchId": "disp-unknown-old"},
                            "tok-t06",
                        )
                        st_c, body_c = _post_json(
                            "127.0.0.1", port, "/api/v2/cli-engines/warm-stop",
                            {"conversationId": cid, "engineId": eid, "runId": "run-1"},
                            "tok-t06",
                        )
                        for code_x, body_x in ((st_a, body_a), (st_b, body_b), (st_c, body_c)):
                            self.assertEqual(code_x, 200)
                            self.assertFalse(body_x.get("stopped"), body_x)
                            self.assertTrue(body_x.get("stale"), body_x)

                        # 放行 Turn 2，必须完整成功且 warmHit=True（同一常驻暖进程未被杀死）
                        gate_file.write_text("go", encoding="utf-8")
                        t2.join(timeout=10.0)
                        self.assertEqual(len(res2_box), 1)
                        res2 = res2_box[0]
                        self.assertTrue(res2.get("ok"), res2)
                        self.assertTrue((res2.get("metrics") or {}).get("warmHit"), res2)
                        self.assertIn("[t2]", str(res2.get("text") or ""))

                        # Turn 2 完成后对 disp-2 再发一次迟到 warm-stop：不得杀死空闲暖进程，Turn 3 依旧 warmHit=True
                        st_d, body_d = _post_json(
                            "127.0.0.1", port, "/api/v2/cli-engines/warm-stop",
                            {"conversationId": cid, "engineId": eid, "runId": "run-2", "dispatchId": "disp-2"},
                            "tok-t06",
                        )
                        self.assertEqual(st_d, 200)
                        self.assertFalse(body_d.get("stopped"), body_d)
                        self.assertTrue(body_d.get("stale"), body_d)

                        res3 = CE.run_cli_turn(
                            engine_id=eid,
                            prompt="turn 3",
                            cwd=self.work,
                            conversation_id=cid,
                            run_id="run-3",
                            dispatch_id="disp-3",
                            resume_session_id=sid1,
                            mcp_endpoint=ep,
                            mcp_token="tok-t06",
                            timeout_sec=15.0,
                        )
                        self.assertTrue(res3.get("ok"), res3)
                        self.assertTrue((res3.get("metrics") or {}).get("warmHit"), res3)
                        self.assertIn("[t3]", str(res3.get("text") or ""))

                    lines = self._read_lines(c_file)
                    self.assertEqual(len(lines), 3, lines)
                    pids = {ln.split(":")[-1] for ln in lines}
                    self.assertEqual(len(pids), 1, f"{eid} 三轮应共用同一暖进程 PID: {lines}")
                finally:
                    srv.shutdown()
                    srv.server_close()
                    t_srv.join(timeout=2.0)
                    dm.shutdown_all()
                    pool.shutdown_all()

    # ── 7. 验收表第 4 行：慢握手、长回复、用户停止(<3s不回退)、网络恢复及重连后计数复核 ──

    def test_07_normal_slow_handshake_long_reply_user_stop_and_network_recovery(self) -> None:
        """[真实本地暖子进程：Codex + AGY] 覆盖慢握手、多段长回复、用户主动停止(<3s)、断流自动重连及主动重连后计数复核。"""
        # 7a. Codex 慢握手（0.45s initialize）+ 多段流式长回复
        c_7a = self._reset_counter("t07a.txt")
        long_chunks = [f"SEGMENT_{i:02d}|" for i in range(12)]
        cx_slow_shim = _make_codex_app_server_shim(
            self.tmp, c_7a, name="t07a_codex_slow", init_delay=0.45, chunks=long_chunks, chunk_delay=0.04
        )
        cx_oneshot = _make_codex_oneshot_shim(self.tmp, c_7a, name="t07a_codex_oneshot")
        cx_pool = CSP.CodexAppServerPool(ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
        dm_7a = CWP.WarmDispatchManager()
        srv_7a, port_7a, t_7a, _ = _start_dispatch_http_server(
            pools={"codex": cx_pool},
            dispatch_mgr=dm_7a,
            exe_by_engine={"codex": str(cx_slow_shim)},
        )
        try:
            ep = f"http://127.0.0.1:{port_7a}/api/v2/cli-engines/mcp-call"
            with mock.patch.object(CE, "detect_executable", return_value=(str(cx_oneshot), True)):
                res_7a = CE.run_cli_turn(
                    engine_id="codex",
                    prompt="slow handshake + long reply",
                    cwd=self.work,
                    conversation_id="conv-7a",
                    run_id="run-7a",
                    mcp_endpoint=ep,
                    mcp_token="tok-7a",
                    timeout_sec=15.0,
                )
        finally:
            srv_7a.shutdown()
            srv_7a.server_close()
            t_7a.join(timeout=2.0)
            dm_7a.shutdown_all()
            cx_pool.shutdown_all()

        self.assertTrue(res_7a.get("ok"), res_7a)
        self.assertEqual((res_7a.get("metrics") or {}).get("mode"), "warm")
        self.assertEqual(len(self._read_lines(c_7a)), 1)
        for seg in long_chunks:
            self.assertIn(seg, str(res_7a.get("text") or ""))

        # 7b. Codex 慢握手期间用户主动停止：<3s 快速返回 stopped=True 且绝不回退 oneshot
        c_7b = self._reset_counter("t07b.txt")
        cx_hang_shim = _make_codex_app_server_shim(self.tmp, c_7b, name="t07b_codex_hang", init_delay=12.0)
        cx_oneshot_7b = _make_codex_oneshot_shim(self.tmp, c_7b, name="t07b_codex_oneshot")
        cx_pool_7b = CSP.CodexAppServerPool(ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
        dm_7b = CWP.WarmDispatchManager()
        srv_7b, port_7b, t_7b, tel_7b = _start_dispatch_http_server(
            pools={"codex": cx_pool_7b},
            dispatch_mgr=dm_7b,
            exe_by_engine={"codex": str(cx_hang_shim)},
        )
        try:
            ep = f"http://127.0.0.1:{port_7b}/api/v2/cli-engines/mcp-call"
            stop_flag = [False]
            threading.Timer(0.25, lambda: stop_flag.__setitem__(0, True)).start()
            t0 = time.monotonic()
            with mock.patch.object(CE, "detect_executable", return_value=(str(cx_oneshot_7b), True)):
                res_7b = CE.run_cli_turn(
                    engine_id="codex",
                    prompt="user cancel slow handshake",
                    cwd=self.work,
                    conversation_id="conv-7b",
                    run_id="run-7b",
                    mcp_endpoint=ep,
                    mcp_token="tok-7b",
                    should_stop=lambda: stop_flag[0],
                    timeout_sec=15.0,
                )
            elapsed_7b = time.monotonic() - t0
        finally:
            srv_7b.shutdown()
            srv_7b.server_close()
            t_7b.join(timeout=2.0)
            dm_7b.shutdown_all()
            cx_pool_7b.shutdown_all()

        self.assertTrue(res_7b.get("stopped"), res_7b)
        self.assertFalse(res_7b.get("ok"), res_7b)
        self.assertLess(elapsed_7b, 3.5 * max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0"))), f"慢握手停止耗时过长: {elapsed_7b:.2f}s")
        self.assertEqual(self._read_lines(c_7b), [], "握手期间用户停止绝不应执行 warm 或回退 oneshot")
        self.assertEqual(len(tel_7b["warm_stop_reqs"]), 1)

        # 7c. 网络断流恢复（通用 AGY 池首帧前断流 + Codex 池正文中断流），随后主动重连与重复投递同 dispatchId 复查计数恒等于 1
        for eid, drop_cfg in (
            ("agy", {"drop_before_ready_once": True}),
            ("codex", {"drop_after_frames_once": 3}),
        ):
            with self.subTest(recover_engine=eid):
                c_rec = self._reset_counter(f"t07c_{eid}.txt")
                if eid == "agy":
                    warm_s = _make_agy_warm_shim(
                        self.tmp, c_rec, name="t07c_agy_warm",
                        chunks=["AGY_NET_", "RECOVERED_OK"], chunk_delay=0.05,
                    )
                    one_s = _make_agy_oneshot_shim(self.tmp, c_rec, name="t07c_agy_one")
                    pool_r = CWP.StreamJsonWarmPool(CWP.AGY_WARM_SPEC, ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
                else:
                    warm_s = _make_codex_app_server_shim(
                        self.tmp, c_rec, name="t07c_cx_warm",
                        chunks=["CX_NET_", "RECOVERED_OK"], chunk_delay=0.05,
                    )
                    one_s = _make_codex_oneshot_shim(self.tmp, c_rec, name="t07c_cx_one")
                    pool_r = CSP.CodexAppServerPool(ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)

                dm_r = CWP.WarmDispatchManager()
                srv_r, port_r, t_r, tel_r = _start_dispatch_http_server(
                    pools={eid: pool_r},
                    dispatch_mgr=dm_r,
                    exe_by_engine={eid: str(warm_s)},
                    drop_policy=dict(drop_cfg),
                )
                try:
                    ep = f"http://127.0.0.1:{port_r}/api/v2/cli-engines/mcp-call"
                    did = f"disp-rec-{eid}"
                    with mock.patch.object(CE, "detect_executable", return_value=(str(one_s), True)):
                        res_r = CE.run_cli_turn(
                            engine_id=eid,
                            prompt="network recovery test",
                            cwd=self.work,
                            conversation_id=f"conv-7c-{eid}",
                            run_id=f"run-7c-{eid}",
                            dispatch_id=did,
                            mcp_endpoint=ep,
                            mcp_token="tok-7c",
                            timeout_sec=15.0,
                        )
                    self.assertTrue(res_r.get("ok"), res_r)
                    self.assertEqual((res_r.get("metrics") or {}).get("mode"), "warm")
                    self.assertIn("RECOVERED_OK", str(res_r.get("text") or ""))
                    self.assertGreaterEqual(len(tel_r["warm_attach_reqs"]), 1, "应通过 /warm-attach 接回流")
                    self.assertEqual(len(self._read_lines(c_rec)), 1)

                    # 主动再次调用 /warm-attach、/warm-status 以及携带同一 dispatchId 的 /warm-turn，复核结果复用且计数仍等于 1
                    st_stat, snap = _post_json(
                        "127.0.0.1", port_r, "/api/v2/cli-engines/warm-status",
                        {"conversationId": f"conv-7c-{eid}", "engineId": eid, "dispatchId": did},
                        "tok-7c",
                    )
                    self.assertEqual(st_stat, 200)
                    self.assertEqual(snap.get("state"), "completed")
                    self.assertTrue(snap.get("submitted"))
                    self.assertTrue(snap.get("done"))

                    st_att, att_rows = _post_ndjson_lines(
                        "127.0.0.1", port_r, "/api/v2/cli-engines/warm-attach",
                        {"conversationId": f"conv-7c-{eid}", "engineId": eid, "dispatchId": did, "fromSeq": 0},
                        "tok-7c",
                    )
                    self.assertEqual(st_att, 200)
                    self.assertTrue(any(r.get("_modot_warm_end") and r.get("ok") is True for r in att_rows), att_rows)

                    st_dup, dup_rows = _post_ndjson_lines(
                        "127.0.0.1", port_r, "/api/v2/cli-engines/warm-turn",
                        {
                            "conversationId": f"conv-7c-{eid}",
                            "engineId": eid,
                            "runId": f"run-7c-{eid}",
                            "dispatchId": did,
                            "prompt": "network recovery test",
                            "cwd": str(self.work),
                        },
                        "tok-7c",
                    )
                    self.assertEqual(st_dup, 200)
                    self.assertTrue(any(r.get("_modot_warm_end") and r.get("ok") is True for r in dup_rows), dup_rows)
                    # 主动重连 + 重复同 dispatchId 投递后再次核对副作用计数：严格等于 1！
                    self.assertEqual(len(self._read_lines(c_rec)), 1, self._read_lines(c_rec))
                finally:
                    srv_r.shutdown()
                    srv_r.server_close()
                    t_r.join(timeout=2.0)
                    dm_r.shutdown_all()
                    pool_r.shutdown_all()

    # ── 8. 验收表第 5 行 + 真实 bin/server.py 路由集成 + 原有单次执行入口 ──

    def test_08_subsequent_genuine_turns_real_server_routes_and_oneshot_entry(self) -> None:
        """[真实 bin/server.py H 路由 + 真实 AGY 暖子进程 + 真实 oneshot 子进程] 新一轮用户请求不被吞掉，单次入口正常。"""
        data_dir = self.tmp / "server_data"
        data_dir.mkdir()
        c_file = self._reset_counter("t08_real_server.txt")
        warm_shim = _make_agy_warm_shim(self.tmp, c_file, name="t08_agy_warm", chunks=["REAL_SRV_"])
        oneshot_shim = _make_agy_oneshot_shim(self.tmp, c_file, name="t08_agy_oneshot", tag="oneshot_direct")

        # 动态加载当前工作树 bin/server.py，记录真实加载路径避免误测已安装旧后台
        server_path = ROOT / "bin" / "server.py"
        with mock.patch.dict(os.environ, {"HARNESS_DATA": str(data_dir)}):
            spec = importlib.util.spec_from_file_location("modot_p0_03_server_under_test", server_path)
            assert spec and spec.loader
            srv_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(srv_mod)

        self.assertEqual(Path(srv_mod.__file__).resolve(), server_path.resolve())

        class _QuietServerH(srv_mod.H):
            def log_message(self, *args):
                pass

        agy_pool = CWP.StreamJsonWarmPool(CWP.AGY_WARM_SPEC, ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
        cx_pool = CSP.CodexAppServerPool(ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
        cx_warm_shim = _make_codex_app_server_shim(self.tmp, c_file, name="t08_codex_warm", chunks=["REAL_SRV_CX_"])
        local_dm = CWP.WarmDispatchManager()
        cid = "conv-t08-real-srv"
        tok = CE.issue_run_mcp_token(cid, run_id="run-t08-1", groups=[], permission_mode="workspace", persistent=True)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _QuietServerH)
        port = httpd.server_address[1]
        t_http = threading.Thread(target=httpd.serve_forever, daemon=True)
        t_http.start()
        try:
            ep = f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call"
            pool_map = {"agy": agy_pool, "codex": cx_pool}
            exe_map = {"agy": (str(warm_shim), True), "codex": (str(cx_warm_shim), True)}
            with mock.patch.object(CWP, "DISPATCH_MANAGER", local_dm), \
                 mock.patch.object(CWP, "get_pool", side_effect=lambda e: pool_map.get(e)), \
                 mock.patch.object(CE, "detect_executable", side_effect=lambda eid, **kw: exe_map.get(eid, (str(warm_shim), True))):
                # 第 1 轮真实用户请求（走真实 bin/server.py /warm-turn 鉴权与分发）
                r1 = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="same user prompt text",
                    cwd=self.work,
                    conversation_id=cid,
                    run_id="run-t08-1",
                    mcp_endpoint=ep,
                    mcp_token=tok,
                    timeout_sec=15.0,
                )
                self.assertTrue(r1.get("ok"), r1)
                self.assertEqual((r1.get("metrics") or {}).get("mode"), "warm")
                self.assertFalse((r1.get("metrics") or {}).get("warmHit"))
                d1 = (r1.get("metrics") or {}).get("dispatchId") or ""
                self.assertTrue(d1)

                # 第 2 轮真正的新用户请求（即便同 conversationId、同提示词文本，也不得被上轮去重吞掉！）
                r2 = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="same user prompt text",
                    cwd=self.work,
                    conversation_id=cid,
                    run_id="run-t08-2",
                    resume_session_id=r1.get("externalSessionId") or "",
                    mcp_endpoint=ep,
                    mcp_token=tok,
                    timeout_sec=15.0,
                )
                self.assertTrue(r2.get("ok"), r2)
                self.assertEqual((r2.get("metrics") or {}).get("mode"), "warm")
                self.assertTrue((r2.get("metrics") or {}).get("warmHit"), r2)
                d2 = (r2.get("metrics") or {}).get("dispatchId") or ""
                self.assertTrue(d2)
                self.assertNotEqual(d1, d2)
                self.assertIn("[t2]", str(r2.get("text") or ""))

                # 通过真实 bin/server.py /warm-status 与 /warm-stop（旧 d1 必须被判 stale）核对状态
                st_s1, snap1 = _post_json(
                    "127.0.0.1", port, "/api/v2/cli-engines/warm-status",
                    {"conversationId": cid, "engineId": "agy", "dispatchId": d1},
                    tok,
                )
                self.assertEqual(st_s1, 200)
                self.assertEqual(snap1.get("state"), "completed")
                self.assertTrue(snap1.get("submitted"))

                st_stale, stale_res = _post_json(
                    "127.0.0.1", port, "/api/v2/cli-engines/warm-stop",
                    {"conversationId": cid, "engineId": "agy", "dispatchId": d1, "runId": "run-t08-1"},
                    tok,
                )
                self.assertEqual(st_stale, 200)
                self.assertFalse(stale_res.get("stopped"), stale_res)
                self.assertTrue(stale_res.get("stale"), stale_res)

                # 通过真实 bin/server.py 路由再验证 Codex 专用池一轮真实暖子进程执行与 /warm-status
                r_cx = CE.run_cli_turn(
                    engine_id="codex",
                    prompt="real server codex turn",
                    cwd=self.work,
                    conversation_id=cid,
                    run_id="run-t08-cx",
                    mcp_endpoint=ep,
                    mcp_token=tok,
                    timeout_sec=15.0,
                )
                self.assertTrue(r_cx.get("ok"), r_cx)
                self.assertEqual((r_cx.get("metrics") or {}).get("mode"), "warm")
                self.assertIn("REAL_SRV_CX_", str(r_cx.get("text") or ""))
                d_cx = (r_cx.get("metrics") or {}).get("dispatchId") or ""
                st_scx, snap_cx = _post_json(
                    "127.0.0.1", port, "/api/v2/cli-engines/warm-status",
                    {"conversationId": cid, "engineId": "codex", "dispatchId": d_cx},
                    tok,
                )
                self.assertEqual(st_scx, 200)
                self.assertEqual(snap_cx.get("state"), "completed")

                # 验证 /warm-attach 404 边界与未鉴权 401 边界
                st_404, _ = _post_json(
                    "127.0.0.1", port, "/api/v2/cli-engines/warm-attach",
                    {"conversationId": cid, "engineId": "agy", "dispatchId": "nonexistent-did"},
                    tok,
                )
                self.assertEqual(st_404, 404)
                st_401, _ = _post_json(
                    "127.0.0.1", port, "/api/v2/cli-engines/warm-status",
                    {"conversationId": cid, "engineId": "agy", "dispatchId": d1},
                    "invalid-token",
                )
                self.assertEqual(st_401, 401)

            # 原有单次执行入口（不走暖池：未传 mcp_endpoint）正常运行
            with mock.patch.object(CE, "detect_executable", return_value=(str(oneshot_shim), True)):
                r_one = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="direct oneshot turn",
                    cwd=self.work,
                    conversation_id="conv-t08-oneshot",
                    run_id="run-t08-oneshot",
                    timeout_sec=15.0,
                )
            self.assertTrue(r_one.get("ok"), r_one)
            self.assertEqual((r_one.get("metrics") or {}).get("mode"), "oneshot")
            self.assertEqual(r_one.get("text"), "ONESHOT_DONE")

            lines = self._read_lines(c_file)
            self.assertEqual(len(lines), 4, lines)
            self.assertTrue(lines[0].startswith("warm:agy:1:"))
            self.assertTrue(lines[1].startswith("warm:agy:2:"))
            self.assertTrue(lines[2].startswith("warm:codex:1:"))
            self.assertEqual(lines[3], "oneshot_direct")
        finally:
            CE.revoke_mcp_session_token(tok)
            httpd.shutdown()
            httpd.server_close()
            t_http.join(timeout=2.0)
            local_dm.shutdown_all()
            agy_pool.shutdown_all()
            cx_pool.shutdown_all()


if __name__ == "__main__":
    unittest.main()
