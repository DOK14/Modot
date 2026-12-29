#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Batch B (P1-11, P1-12, P1-13) 全面验收与 P0-03 防重复派发回归测试。

覆盖范围：
  - P1-11: 暖池静默时停止延迟（首帧前 / 就绪后 / 半行 / 响应头前静默，多档静默时长证明非阻塞且不线性增长，
           正常结束与取消竞态单次幂等清理，无读线程泄漏，停止回执延迟/丢失报告不确定状态且不影响下一轮，
           回放 P0-03 慢握手 <3s 停止、正常慢答、/warm-attach 断网恢复、提交前拒绝降级单次）。
  - P1-12: ACP `session/set_model` 校验（AGY 与 WorkBuddy 双覆盖：拒绝 / 取消 / 超时 / 断流 / 响应 ID 不匹配 /
           回显模型不一致时均 0 次 session/prompt、0 次 warm-turn、0 次 oneshot；区分失败与取消；
           区分 requestedModel 与 confirmedModel，未知时不虚报；修正模型后正常重试一次；
           默认模型、已在目标模型快捷路径 0 次 set_model；显示名映射、session/load 续聊、审批与工具回调保留）。
  - P1-13: 多消息正文选择与断流保留（直接函数用例、长度无关性：长->短 / 短->长 / 等长 / 中文多字节 / 空尾帧；
           同消息 delta 累计 + 重传去重 + 累计快照 + 最终全文去重；消息间工具步骤保留；旧无 ID 协议保守兼容；
           增量适配器 Codex 与快照适配器 WorkBuddy 分别回放暖池与单次入口，覆盖正常 / 停止 / 断流 / 重连，
           证明断流不伪装 ok=True、实时与持久化视图一致、事件重放/重连 0 次重复业务执行）。
"""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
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

_TIME_SCALE = max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0")))

from loop import cli_engines as CE  # noqa: E402
from loop import cli_warm_pool as CWP  # noqa: E402
from loop import codex_app_server_pool as CSP  # noqa: E402
from loop.engines import acp_turn as ACP_TURN  # noqa: E402
from loop.engines.common import CliEngineAdapter, ir_message  # noqa: E402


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


def _make_oneshot_counter_shim(root: Path, counter_file: Path, name: str, engine: str = "agy") -> Path:
    if engine == "codex":
        body = textwrap.dedent(f"""\
            import json
            with open({str(counter_file)!r}, "a", encoding="utf-8") as fh:
                fh.write("oneshot\\n")
                fh.flush()
            print(json.dumps({{"type": "thread.started", "thread_id": "cx-os-1"}}), flush=True)
            print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "id": "m-os", "text": "ONESHOT_OK"}}}}), flush=True)
            print(json.dumps({{"type": "turn.completed"}}), flush=True)
        """)
    elif engine in {"workbuddy", "claude"}:
        body = textwrap.dedent(f"""\
            import json
            with open({str(counter_file)!r}, "a", encoding="utf-8") as fh:
                fh.write("oneshot\\n")
                fh.flush()
            print(json.dumps({{"type": "assistant", "message": {{"id": "m-os", "stop_reason": "end_turn", "content": [{{"type": "text", "text": "ONESHOT_OK"}}]}}}}, flush=True))
            print(json.dumps({{"type": "result", "subtype": "success", "result": "ONESHOT_OK"}}), flush=True)
        """)
    else:
        body = textwrap.dedent(f"""\
            import json
            with open({str(counter_file)!r}, "a", encoding="utf-8") as fh:
                fh.write("oneshot\\n")
                fh.flush()
            print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": "ONESHOT_OK", "conversation_id": "agy-os-1"}}}}), flush=True)
        """)
    return _make_py_shim(root, name, body)


def _read_lines(p: Path) -> list[str]:
    if not p.is_file():
        return []
    return [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _live_warm_stream_threads(prefix: str = "warm-stream-") -> list[str]:
    return [t.name for t in threading.enumerate() if t.is_alive() and t.name.startswith(prefix)]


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
        data = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        return resp.status, data
    finally:
        conn.close()


def _start_dispatch_http_server(
    *,
    pools: dict[str, object],
    dispatch_mgr: CWP.WarmDispatchManager,
    exe_by_engine: dict[str, str],
    drop_policy: dict[str, object] | None = None,
) -> tuple[ThreadingHTTPServer, int, threading.Thread, dict]:
    policy = drop_policy if drop_policy is not None else {}
    telemetry: dict[str, list] = {
        "warm_turn_reqs": [],
        "warm_attach_reqs": [],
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
            body = json.loads((self.rfile.read(length) if length > 0 else b"{}").decode("utf-8"))

            if self.path == "/api/v2/cli-engines/warm-turn":
                with t_lock:
                    telemetry["warm_turn_reqs"].append(dict(body))
                eid = str(body.get("engineId") or "agy").strip().lower()
                cid = str(body.get("conversationId") or "").strip()
                rid = str(body.get("runId") or "")
                did = str(body.get("dispatchId") or "").strip()
                pool = pools.get(eid)
                if pool is None:
                    return self._send_json({"ok": False, "code": "unsupported", "submitted": False, "safeFallback": True}, 400)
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
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

                drop_after_n = policy.get("drop_after_frames_once")
                drop_after_substr = policy.get("drop_after_substr_once")
                sent = 0
                try:
                    for ln in dispatch_mgr.stream_dispatch(rec, from_seq=0, include_attach_header=False):
                        if drop_after_n is not None and sent >= int(drop_after_n):
                            policy["drop_after_frames_once"] = None
                            return
                        self.wfile.write((ln + "\n").encode("utf-8"))
                        self.wfile.flush()
                        sent += 1
                        if drop_after_substr and str(drop_after_substr) in ln:
                            policy["drop_after_substr_once"] = None
                            return
                except OSError:
                    pass
                return

            if self.path == "/api/v2/cli-engines/warm-attach":
                with t_lock:
                    telemetry["warm_attach_reqs"].append(dict(body))
                if policy.get("attach_404"):
                    return self._send_json({"ok": False, "found": False}, 404)
                rec = dispatch_mgr.get_dispatch(
                    str(body.get("dispatchId") or ""),
                    conversation_id=str(body.get("conversationId") or ""),
                    engine_id=str(body.get("engineId") or ""),
                )
                if rec is None:
                    return self._send_json({"ok": False, "found": False}, 404)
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


# ═══════════════════════════════════════════════════════════════════════════
# P1-11: 暖池静默时停止延迟与可中止底层传输
# ═══════════════════════════════════════════════════════════════════════════


class TestP111WarmPoolSilentStop(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="modot-p1-11-")
        self.tmp = Path(self._tmp.name)
        self.work = self.tmp / "workspace"
        self.work.mkdir()
        self.counter_dir = self.tmp / "counters"
        self.counter_dir.mkdir()
        self._env = mock.patch.dict(
            os.environ,
            {
                "HARNESS_CLI_ENGINES": str(self.tmp / "cli_engines.json"),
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

    def _run_silent_stop_case(self, mode: str, hold_sec: float) -> dict:
        c_file = self.counter_dir / f"oneshot_{mode}_{int(hold_sec * 100)}.txt"
        oneshot_shim = _make_oneshot_counter_shim(self.tmp, c_file, f"os_{mode}_{int(hold_sec * 100)}", "agy")
        t0 = time.monotonic()
        ts: dict[str, float | None] = {
            "read_entered": None,
            "should_stop_fired": None,
            "stop_receipt": None,
            "run_cli_turn_returned": None,
            "server_released": None,
        }
        entered_ev = threading.Event()
        release_ev = threading.Event()
        stop_flag = [False]
        stop_reqs: list[dict] = []
        ir_events: list[dict] = []
        did = f"wd-p111-{mode}-{int(hold_sec * 100)}"

        class _SilentHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads((self.rfile.read(length) if length > 0 else b"{}").decode("utf-8"))
                if self.path == "/api/v2/cli-engines/warm-turn":
                    if mode == "pre_headers":
                        ts["read_entered"] = round(time.monotonic() - t0, 4)
                        entered_ev.set()
                        release_ev.wait(timeout=hold_sec)
                        ts["server_released"] = round(time.monotonic() - t0, 4)
                        self.close_connection = True
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.flush()
                    self.close_connection = True
                    if mode in {"post_ready", "half_line"}:
                        self.wfile.write((json.dumps({"_modot_warm": True, "warmHit": True, "pid": 43210, "submitted": True}) + "\n").encode("utf-8"))
                        self.wfile.write((json.dumps({
                            "event": "step_update",
                            "step_update": {
                                "conversation_id": "agy-p111-sid",
                                "step_type": "agent_response",
                                "step_index": 0,
                                "state": "RUNNING",
                                "text_delta": "VISIBLE_BEFORE_SILENCE",
                            },
                        }) + "\n").encode("utf-8"))
                    if mode == "half_line":
                        self.wfile.write(b'{"event":"step_update","partial_without_newline":')
                    self.wfile.flush()
                    ts["read_entered"] = round(time.monotonic() - t0, 4)
                    entered_ev.set()
                    release_ev.wait(timeout=hold_sec)
                    ts["server_released"] = round(time.monotonic() - t0, 4)
                    return
                if self.path == "/api/v2/cli-engines/warm-stop":
                    stop_reqs.append(body)
                    raw = json.dumps({"ok": True, "stopped": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    self.wfile.flush()
                    ts["stop_receipt"] = round(time.monotonic() - t0, 4)
                    return
                self.send_response(404)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _SilentHandler)
        port = srv.server_address[1]
        t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
        t_srv.start()

        def _trigger_stop():
            entered_ev.wait(timeout=3.0)
            time.sleep(0.08)
            ts["should_stop_fired"] = round(time.monotonic() - t0, 4)
            stop_flag[0] = True

        t_stop = threading.Thread(target=_trigger_stop, daemon=True)
        t_stop.start()
        try:
            ep = f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call"
            with mock.patch.object(CE, "detect_executable", return_value=(str(oneshot_shim), True)):
                res = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="silent stream cancel",
                    cwd=self.work,
                    conversation_id=f"conv-p111-{mode}",
                    run_id=f"run-p111-{mode}",
                    dispatch_id=did,
                    mcp_endpoint=ep,
                    mcp_token="tok-p111",
                    on_ir=lambda ev: ir_events.append(ev),
                    should_stop=lambda: stop_flag[0],
                    timeout_sec=10.0,
                )
            ts["run_cli_turn_returned"] = round(time.monotonic() - t0, 4)
            # 在服务端屏障仍保持阻塞期间检查：无残留读线程、服务端尚未放行！
            server_still_held = ts["server_released"] is None
            leaked_threads = _live_warm_stream_threads(f"warm-stream-agy-{did[:10]}")
            time.sleep(0.05)
        finally:
            release_ev.set()
            t_stop.join(timeout=2.0)
            srv.shutdown()
            srv.server_close()
            t_srv.join(timeout=3.0)

        return {
            "res": res,
            "ts": ts,
            "stop_to_return": round((ts["run_cli_turn_returned"] or 0.0) - (ts["should_stop_fired"] or 0.0), 4),
            "server_still_held": server_still_held,
            "leaked_threads": leaked_threads,
            "oneshot_cnt": len(_read_lines(c_file)),
            "stop_reqs": stop_reqs,
            "ir_events": ir_events,
            "dispatch_id": did,
        }

    def test_01_silent_stop_all_points_and_non_linear_scaling(self) -> None:
        """首帧前、响应头前、就绪后、半行静默均在服务端放行前返回，无读线程残留且不随静默时长线性增长。"""
        for mode in ("pre_headers", "pre_first_frame", "post_ready", "half_line"):
            with self.subTest(silence_mode=mode):
                out = self._run_silent_stop_case(mode, hold_sec=2.0)
                res = out["res"]
                self.assertTrue(out["server_still_held"], f"mode={mode} 必须先于服务端放行返回: {out['ts']}")
                self.assertLess(out["ts"]["run_cli_turn_returned"], out["ts"]["server_released"], out["ts"])
                self.assertLess(out["stop_to_return"], 0.85 * _TIME_SCALE, f"mode={mode} 停止耗时过长: {out['ts']}")
                self.assertEqual(out["leaked_threads"], [], f"mode={mode} 残留阻塞读线程: {out['leaked_threads']}")
                self.assertTrue(res.get("stopped"), res)
                self.assertFalse(res.get("ok"), res)
                self.assertFalse(res.get("unverified"), res)
                self.assertTrue(res.get("stopConfirmed"), res)
                self.assertEqual(out["oneshot_cnt"], 0, "暖池已接单停止绝不可回退 oneshot")
                self.assertEqual(len(out["stop_reqs"]), 1)
                self.assertEqual(out["stop_reqs"][0].get("dispatchId"), out["dispatch_id"])
                if mode in {"post_ready", "half_line"}:
                    self.assertIn("VISIBLE_BEFORE_SILENCE", str(res.get("text") or ""))
                    self.assertTrue(
                        any(e.get("type") == "message" and "VISIBLE_BEFORE_SILENCE" in str(e.get("text") or "") for e in out["ir_events"])
                    )

        # 改变静默时长（0.8s vs 2.5s vs 4.0s）：返回时间保持常量级，不随静默时长线性增加
        latencies: list[float] = []
        for hold in (0.8, 2.5, 4.0):
            out = self._run_silent_stop_case("post_ready", hold_sec=hold)
            self.assertTrue(out["server_still_held"], f"hold={hold}s: {out['ts']}")
            self.assertLess(out["stop_to_return"], 0.85 * _TIME_SCALE, f"hold={hold}s: {out['ts']}")
            latencies.append(out["stop_to_return"])
        self.assertLess(max(latencies) - min(latencies), 0.65 * _TIME_SCALE, f"返回耗时不应随静默时长线性增加: {latencies}")

    def test_02_race_normal_completion_and_cancel_idempotent_cleanup(self) -> None:
        """正常终态与用户取消同时到达时，只清理一次，无异常、无阻塞读线程、0 次 oneshot。"""
        c_file = self.counter_dir / "oneshot_race.txt"
        oneshot_shim = _make_oneshot_counter_shim(self.tmp, c_file, "os_race", "agy")

        for i in range(4):
            stop_flag = [False]
            did = f"wd-race-{i}"

            class _RaceHandler(BaseHTTPRequestHandler):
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
                        frames = [
                            json.dumps({"_modot_warm": True, "warmHit": True, "pid": 9999, "submitted": True}),
                            json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "RACE_DONE", "conversation_id": "agy-race"}}),
                            json.dumps({"_modot_warm_end": True, "ok": True}),
                        ]
                        for idx, f in enumerate(frames):
                            if idx == 1:
                                stop_flag[0] = True
                            try:
                                self.wfile.write((f + "\n").encode("utf-8"))
                                self.wfile.flush()
                            except OSError:
                                break
                        return
                    if self.path == "/api/v2/cli-engines/warm-stop":
                        raw = json.dumps({"ok": True, "stopped": False, "stale": True}).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                    self.send_response(404)
                    self.end_headers()

            srv = ThreadingHTTPServer(("127.0.0.1", 0), _RaceHandler)
            port = srv.server_address[1]
            t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
            t_srv.start()
            try:
                with mock.patch.object(CE, "detect_executable", return_value=(str(oneshot_shim), True)):
                    res = CE.run_cli_turn(
                        engine_id="agy",
                        prompt="race test",
                        cwd=self.work,
                        conversation_id=f"conv-race-{i}",
                        run_id=f"run-race-{i}",
                        dispatch_id=did,
                        mcp_endpoint=f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call",
                        mcp_token="tok-race",
                        should_stop=lambda: stop_flag[0],
                        timeout_sec=10.0,
                    )
                self.assertEqual(_live_warm_stream_threads(f"warm-stream-agy-{did[:10]}"), [])
                self.assertEqual(len(_read_lines(c_file)), 0)
                self.assertEqual((res.get("metrics") or {}).get("mode"), "warm")
            finally:
                srv.shutdown()
                srv.server_close()
                t_srv.join(timeout=2.0)

    def test_03_delayed_and_lost_stop_receipt_uncertain_status_and_next_turn_isolation(self) -> None:
        """停止回执延迟/超时/丢失/未确认时，按契约报告不确定状态且旧请求不影响新一轮。"""
        # Part A: delayed within timeout (0.2s) vs timeout (>0.35s) vs connection_reset vs unconfirmed
        for variant in ("delayed_ok", "timeout", "connection_reset", "unconfirmed"):
            with self.subTest(stop_receipt_variant=variant):
                c_file = self.counter_dir / f"os_rcpt_{variant}.txt"
                oneshot_shim = _make_oneshot_counter_shim(self.tmp, c_file, f"os_rcpt_{variant}", "agy")
                entered_ev = threading.Event()
                release_ev = threading.Event()
                stop_release_ev = threading.Event()
                stop_flag = [False]
                did = f"wd-rcpt-{variant}"

                class _RcptHandler(BaseHTTPRequestHandler):
                    def log_message(self, *a):
                        pass

                    def do_POST(self):
                        length = int(self.headers.get("Content-Length") or 0)
                        if length > 0:
                            self.rfile.read(length)
                        if self.path == "/api/v2/cli-engines/warm-turn":
                            self.send_response(200)
                            self.send_header("Content-Type", "application/x-ndjson")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write((json.dumps({"_modot_warm": True, "warmHit": True, "pid": 7777, "submitted": True}) + "\n").encode("utf-8"))
                            self.wfile.flush()
                            self.close_connection = True
                            entered_ev.set()
                            release_ev.wait(timeout=3.0)
                            return
                        if self.path == "/api/v2/cli-engines/warm-stop":
                            if variant == "delayed_ok":
                                time.sleep(0.20)
                                raw = json.dumps({"ok": True, "stopped": True}).encode("utf-8")
                            elif variant == "timeout":
                                stop_release_ev.wait(timeout=2.5)
                                return
                            elif variant == "connection_reset":
                                self.close_connection = True
                                return
                            else:
                                raw = json.dumps({"ok": True, "stopped": False}).encode("utf-8")
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(raw)))
                            self.end_headers()
                            self.wfile.write(raw)
                            return
                        self.send_response(404)
                        self.end_headers()

                srv = ThreadingHTTPServer(("127.0.0.1", 0), _RcptHandler)
                port = srv.server_address[1]
                t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
                t_srv.start()

                def _fire():
                    entered_ev.wait(timeout=2.0)
                    time.sleep(0.05)
                    stop_flag[0] = True

                t_fire = threading.Thread(target=_fire, daemon=True)
                t_fire.start()
                try:
                    with mock.patch.object(CE, "detect_executable", return_value=(str(oneshot_shim), True)), \
                         mock.patch.object(CE, "_WARM_STOP_TIMEOUT_SEC", 0.35, create=True):
                        t0 = time.monotonic()
                        res = CE.run_cli_turn(
                            engine_id="agy",
                            prompt="stop receipt check",
                            cwd=self.work,
                            conversation_id=f"conv-rcpt-{variant}",
                            run_id=f"run-rcpt-{variant}",
                            dispatch_id=did,
                            mcp_endpoint=f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call",
                            mcp_token="tok-rcpt",
                            should_stop=lambda: stop_flag[0],
                            timeout_sec=10.0,
                        )
                        dt = time.monotonic() - t0
                    self.assertEqual(_live_warm_stream_threads(f"warm-stream-agy-{did[:10]}"), [])
                finally:
                    release_ev.set()
                    stop_release_ev.set()
                    t_fire.join(timeout=2.0)
                    srv.shutdown()
                    srv.server_close()
                    t_srv.join(timeout=2.0)

                self.assertLess(dt, 2.0 * _TIME_SCALE, f"variant={variant} 不应等待服务端静默流: {dt:.2f}s")
                self.assertEqual(len(_read_lines(c_file)), 0)
                self.assertTrue(res.get("stopped"), res)
                self.assertFalse(res.get("ok"), res)
                self.assertEqual(CE.classify_cli_transient_failure(res), (False, ""))
                if variant == "delayed_ok":
                    self.assertTrue(res.get("stopConfirmed"), res)
                    self.assertFalse(res.get("unverified"), res)
                    self.assertEqual(res.get("stopReceiptStatus"), "confirmed")
                else:
                    self.assertFalse(res.get("stopConfirmed"), res)
                    self.assertTrue(res.get("unverified"), res)
                    self.assertTrue(res.get("stopUncertain"), res)
                    self.assertEqual((res.get("metrics") or {}).get("deliveryStatus"), "unverified")
                    self.assertIn("待确认", str(res.get("error") or ""))

        # Part B: 真实 WarmDispatchManager + StreamJsonWarmPool：旧请求迟到 warm-stop 绝不影响新一轮
        c_next = self.counter_dir / "next_turn.txt"
        warm_shim = _make_py_shim(
            self.tmp,
            "fake_agy_warm_next",
            textwrap.dedent(f"""\
                import json, os, sys
                n = 0
                for raw in sys.stdin:
                    if not raw.strip(): continue
                    n += 1
                    with open({str(c_next)!r}, "a", encoding="utf-8") as fh:
                        fh.write(f"warm:{{n}}:{{os.getpid()}}\\n")
                        fh.flush()
                    print(json.dumps({{"event": "init", "conversation_id": "agy-next-sid"}}), flush=True)
                    print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": f"NEXT_OK_{{n}}", "conversation_id": "agy-next-sid"}}}}), flush=True)
            """),
        )
        oneshot_next = _make_oneshot_counter_shim(self.tmp, c_next, "os_next", "agy")
        pool = CWP.StreamJsonWarmPool(CWP.AGY_WARM_SPEC, ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
        dm = CWP.WarmDispatchManager()
        srv, port, t_srv, _ = _start_dispatch_http_server(
            pools={"agy": pool},
            dispatch_mgr=dm,
            exe_by_engine={"agy": str(warm_shim)},
        )
        try:
            ep = f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call"
            with mock.patch.object(CE, "detect_executable", return_value=(str(oneshot_next), True)):
                r1 = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="turn 1",
                    cwd=self.work,
                    conversation_id="conv-next-iso",
                    run_id="run-1",
                    dispatch_id="disp-old-1",
                    mcp_endpoint=ep,
                    mcp_token="tok-next",
                    timeout_sec=10.0,
                )
                self.assertTrue(r1.get("ok"), r1)
                # 模拟迟到的旧 warm-stop 到达
                st_old, body_old = _post_json(
                    "127.0.0.1", port, "/api/v2/cli-engines/warm-stop",
                    {"conversationId": "conv-next-iso", "engineId": "agy", "runId": "run-1", "dispatchId": "disp-old-1"},
                    "tok-next",
                )
                self.assertEqual(st_old, 200)
                self.assertTrue(body_old.get("stale"), body_old)
                self.assertFalse(body_old.get("stopped"), body_old)

                r2 = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="turn 2",
                    cwd=self.work,
                    conversation_id="conv-next-iso",
                    run_id="run-2",
                    dispatch_id="disp-new-2",
                    resume_session_id=r1.get("externalSessionId") or "",
                    mcp_endpoint=ep,
                    mcp_token="tok-next",
                    timeout_sec=10.0,
                )
                self.assertTrue(r2.get("ok"), r2)
                self.assertEqual(r2.get("text"), "NEXT_OK_2")
                self.assertTrue((r2.get("metrics") or {}).get("warmHit"), r2)
        finally:
            srv.shutdown()
            srv.server_close()
            t_srv.join(timeout=2.0)
            dm.shutdown_all()
            pool.shutdown_all()
        self.assertEqual(len(_read_lines(c_next)), 2)

    def test_04_slow_handshake_stop_normal_slow_reply_recovery_and_presubmit_fallback(self) -> None:
        """回放 P0-03 核心场景：慢握手 <3s 停止、正常慢答不点停、断流 /warm-attach 恢复、提交前拒绝降级单次。"""
        # 4a. 正常慢答（不点停止）
        c_slow = self.counter_dir / "slow_reply.txt"
        warm_slow = _make_py_shim(
            self.tmp,
            "fake_agy_slow_reply",
            textwrap.dedent(f"""\
                import json, sys, time
                for raw in sys.stdin:
                    if not raw.strip(): continue
                    with open({str(c_slow)!r}, "a", encoding="utf-8") as fh:
                        fh.write("warm\\n")
                        fh.flush()
                    print(json.dumps({{"event": "init", "conversation_id": "agy-slow-1"}}), flush=True)
                    time.sleep(0.35)
                    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "agy-slow-1", "step_type": "agent_response", "step_index": 0, "state": "RUNNING", "text_delta": "SLOW_PART_1 "}}}}), flush=True)
                    time.sleep(0.35)
                    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "agy-slow-1", "step_type": "agent_response", "step_index": 1, "state": "RUNNING", "text_delta": "SLOW_PART_2"}}}}), flush=True)
                    print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": "SLOW_PART_1 SLOW_PART_2", "conversation_id": "agy-slow-1"}}}}), flush=True)
            """),
        )
        os_slow = _make_oneshot_counter_shim(self.tmp, c_slow, "os_slow", "agy")
        pool_s = CWP.StreamJsonWarmPool(CWP.AGY_WARM_SPEC, ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
        dm_s = CWP.WarmDispatchManager()
        srv_s, port_s, t_s, tel_s = _start_dispatch_http_server(
            pools={"agy": pool_s},
            dispatch_mgr=dm_s,
            exe_by_engine={"agy": str(warm_slow)},
            drop_policy={"drop_after_frames_once": 2},  # 同时验证断网 /warm-attach 恢复！
        )
        try:
            with mock.patch.object(CE, "detect_executable", return_value=(str(os_slow), True)):
                res_s = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="slow reply with reconnect",
                    cwd=self.work,
                    conversation_id="conv-slow-rec",
                    run_id="run-slow-rec",
                    mcp_endpoint=f"http://127.0.0.1:{port_s}/api/v2/cli-engines/mcp-call",
                    mcp_token="tok-slow",
                    timeout_sec=10.0,
                )
        finally:
            srv_s.shutdown()
            srv_s.server_close()
            t_s.join(timeout=2.0)
            dm_s.shutdown_all()
            pool_s.shutdown_all()
        self.assertTrue(res_s.get("ok"), res_s)
        self.assertEqual(res_s.get("text"), "SLOW_PART_1 SLOW_PART_2")
        self.assertEqual(_read_lines(c_slow), ["warm"])
        self.assertGreaterEqual(len(tel_s["warm_attach_reqs"]), 1)

        # 4b. Codex 慢握手期间点击停止：<3s 快速返回，0 次 warm 执行，0 次 oneshot
        c_hs = self.counter_dir / "slow_hs.txt"
        cx_hang = _make_py_shim(
            self.tmp,
            "fake_cx_hang_hs",
            textwrap.dedent("""\
                import json, sys, time
                for raw in sys.stdin:
                    s = raw.strip()
                    if not s: continue
                    msg = json.loads(s)
                    if msg.get("method") == "initialize":
                        time.sleep(10.0)
                        break
            """),
        )
        os_cx = _make_oneshot_counter_shim(self.tmp, c_hs, "os_cx_hs", "codex")
        cx_pool = CSP.CodexAppServerPool(ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
        dm_hs = CWP.WarmDispatchManager()
        srv_hs, port_hs, t_hs, _ = _start_dispatch_http_server(
            pools={"codex": cx_pool},
            dispatch_mgr=dm_hs,
            exe_by_engine={"codex": str(cx_hang)},
        )
        try:
            stop_f = [False]
            threading.Timer(0.2, lambda: stop_f.__setitem__(0, True)).start()
            t0 = time.monotonic()
            with mock.patch.object(CE, "detect_executable", return_value=(str(os_cx), True)):
                res_hs = CE.run_cli_turn(
                    engine_id="codex",
                    prompt="stop during slow handshake",
                    cwd=self.work,
                    conversation_id="conv-cx-hs",
                    run_id="run-cx-hs",
                    mcp_endpoint=f"http://127.0.0.1:{port_hs}/api/v2/cli-engines/mcp-call",
                    mcp_token="tok-hs",
                    should_stop=lambda: stop_f[0],
                    timeout_sec=12.0,
                )
            dt_hs = time.monotonic() - t0
        finally:
            srv_hs.shutdown()
            srv_hs.server_close()
            t_hs.join(timeout=2.0)
            dm_hs.shutdown_all()
            cx_pool.shutdown_all()
        self.assertTrue(res_hs.get("stopped"), res_hs)
        self.assertLess(dt_hs, 3.5 * _TIME_SCALE, f"慢握手停止超时: {dt_hs:.2f}s")
        self.assertEqual(_read_lines(c_hs), [])

        # 4c. 明确未执行（HTTP 503 pre-submit reject）保留降级单次能力
        c_fb = self.counter_dir / "presubmit_fb.txt"
        os_fb = _make_oneshot_counter_shim(self.tmp, c_fb, "os_fb", "agy")

        class _Reject503(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 0:
                    self.rfile.read(length)
                raw = json.dumps({"ok": False, "submitted": False, "safeFallback": True}).encode("utf-8")
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv_fb = ThreadingHTTPServer(("127.0.0.1", 0), _Reject503)
        port_fb = srv_fb.server_address[1]
        t_fb = threading.Thread(target=srv_fb.serve_forever, daemon=True)
        t_fb.start()
        try:
            with mock.patch.object(CE, "detect_executable", return_value=(str(os_fb), True)):
                res_fb = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="fallback when rejected pre-submit",
                    cwd=self.work,
                    conversation_id="conv-fb-503",
                    run_id="run-fb-503",
                    mcp_endpoint=f"http://127.0.0.1:{port_fb}/api/v2/cli-engines/mcp-call",
                    mcp_token="tok-fb",
                    timeout_sec=10.0,
                )
        finally:
            srv_fb.shutdown()
            srv_fb.server_close()
            t_fb.join(timeout=2.0)
        self.assertTrue(res_fb.get("ok"), res_fb)
        self.assertEqual((res_fb.get("metrics") or {}).get("mode"), "oneshot")
        self.assertEqual(_read_lines(c_fb), ["oneshot"])


# ═══════════════════════════════════════════════════════════════════════════
# P1-12: ACP `session/set_model` 校验与模型归属
# ═══════════════════════════════════════════════════════════════════════════


def _make_acp_shim(
    root: Path,
    name: str,
    rpc_log: Path,
    *,
    current_model: str = "base",
    available_models: list[dict] | None = None,
    set_model_behavior: str = "reject",
    load_behavior: str = "ok",
    with_approval_and_tool: bool = False,
    omit_models_obj: bool = False,
    set_model_echo_model: str = "",
    set_model_marker: Path | None = None,
) -> Path:
    avail = available_models if available_models is not None else [
        {"modelId": "base", "name": "Base Display"},
        {"modelId": "wanted", "name": "Wanted Display"},
        {"modelId": "good-v2", "name": "Good V2"},
    ]
    return _make_py_shim(
        root,
        name,
        textwrap.dedent(f"""\
            import json, sys, time
            from pathlib import Path

            log_path = {str(rpc_log)!r}
            current_model = {current_model!r}
            available_models = {avail!r}
            set_model_behavior = {set_model_behavior!r}
            load_behavior = {load_behavior!r}
            with_approval_and_tool = {bool(with_approval_and_tool)!r}
            omit_models_obj = {bool(omit_models_obj)!r}
            set_model_echo_model = {set_model_echo_model!r}
            set_model_marker = Path({str(set_model_marker)!r}) if {set_model_marker is not None!r} else None

            def rec(entry):
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\\n")
                    fh.flush()

            def send(obj):
                print(json.dumps(obj, ensure_ascii=False), flush=True)

            active_model = current_model
            perm_id_next = 5000

            for raw in sys.stdin:
                s = raw.strip()
                if not s:
                    continue
                msg = json.loads(s)
                if "method" not in msg:
                    rec({{"kind": "client_response", "id": msg.get("id"), "result": msg.get("result")}})
                    continue
                m = msg.get("method")
                rid = msg.get("id")
                params = msg.get("params") or {{}}
                rec({{"method": m, "id": rid, "sessionId": params.get("sessionId"), "modelId": params.get("modelId")}})

                if m == "initialize":
                    send({{"jsonrpc": "2.0", "id": rid, "result": {{"protocolVersion": 1}}}})
                elif m == "session/load":
                    if load_behavior == "error":
                        send({{"jsonrpc": "2.0", "id": rid, "error": {{"code": -32004, "message": "session not found"}}}})
                    else:
                        res = {{"sessionId": params.get("sessionId") or "acp-loaded-1"}}
                        if not omit_models_obj:
                            res["models"] = {{"currentModelId": active_model, "availableModels": available_models}}
                        send({{"jsonrpc": "2.0", "id": rid, "result": res}})
                elif m == "session/new":
                    res = {{"sessionId": "acp-sid-new-1"}}
                    if not omit_models_obj:
                        res["models"] = {{"currentModelId": active_model, "availableModels": available_models}}
                    send({{"jsonrpc": "2.0", "id": rid, "result": res}})
                elif m == "session/set_model":
                    if set_model_marker is not None:
                        set_model_marker.write_text("entered", encoding="utf-8")
                    req_m = str(params.get("modelId") or "")
                    if set_model_behavior == "reject":
                        send({{"jsonrpc": "2.0", "id": rid, "error": {{"code": -32000, "message": "model switch rejected"}}}})
                    elif set_model_behavior == "false":
                        send({{"jsonrpc": "2.0", "id": rid, "result": False}})
                    elif set_model_behavior == "invalid":
                        send({{"jsonrpc": "2.0", "id": rid, "result": "unknown"}})
                    elif set_model_behavior == "ok":
                        active_model = req_m
                        res_sm = {{"modelId": active_model}} if not set_model_echo_model else {{"currentModelId": set_model_echo_model}}
                        send({{"jsonrpc": "2.0", "id": rid, "result": res_sm}})
                    elif set_model_behavior == "ok_empty":
                        active_model = req_m
                        send({{"jsonrpc": "2.0", "id": rid, "result": {{}}}})
                    elif set_model_behavior == "timeout":
                        time.sleep(5.0)
                    elif set_model_behavior == "disconnect":
                        sys.exit(2)
                    elif set_model_behavior == "id_mismatch":
                        send({{"jsonrpc": "2.0", "id": 99999, "result": {{}}}})
                        time.sleep(1.0)
                    elif set_model_behavior == "echo_mismatch":
                        send({{"jsonrpc": "2.0", "id": rid, "result": {{"currentModelId": active_model}}}})
                    elif set_model_behavior == "slow_for_cancel":
                        time.sleep(5.0)
                elif m == "session/prompt":
                    sid = params.get("sessionId")
                    if with_approval_and_tool:
                        # 1) Modot MCP tool -> auto allowed without modal
                        perm_id_next += 1
                        send({{
                            "jsonrpc": "2.0",
                            "id": perm_id_next,
                            "method": "session/request_permission",
                            "params": {{
                                "sessionId": sid,
                                "toolCall": {{"name": "mcp__modot__modot_list_engines", "kind": "tool", "rawInput": {{}}}},
                                "options": [{{"optionId": "opt_allow", "kind": "allow_once"}}],
                            }},
                        }})
                        # wait for client response
                        for r2 in sys.stdin:
                            if r2.strip():
                                rec({{"kind": "perm_reply_mcp", "raw": json.loads(r2)}})
                                break
                        # 2) Native tool -> bridged to Modot approval card
                        perm_id_next += 1
                        send({{
                            "jsonrpc": "2.0",
                            "id": perm_id_next,
                            "method": "session/request_permission",
                            "params": {{
                                "sessionId": sid,
                                "toolCall": {{"name": "run_command", "kind": "command", "title": "echo hi", "rawInput": {{"command": "echo hi"}}}},
                                "options": [
                                    {{"optionId": "opt_once", "kind": "allow_once"}},
                                    {{"optionId": "opt_always", "kind": "allow_always"}},
                                    {{"optionId": "opt_deny", "kind": "reject_once"}},
                                ],
                            }},
                        }})
                        for r3 in sys.stdin:
                            if r3.strip():
                                rec({{"kind": "perm_reply_native", "raw": json.loads(r3)}})
                                break
                        send({{
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {{"update": {{"sessionUpdate": "tool_call", "toolCallId": "tc-1", "name": "run_command", "status": "running", "rawInput": {{"command": "echo hi"}}}}}},
                        }})
                        send({{
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {{"update": {{"sessionUpdate": "tool_call_update", "toolCallId": "tc-1", "name": "run_command", "status": "completed", "rawOutput": {{"text": "hi"}}}}}},
                        }})
                    send({{
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {{"update": {{"sessionUpdate": "agent_message_chunk", "messageId": "acp-m1", "content": {{"text": f"RAN_ON:{{active_model}}"}}}}}},
                    }})
                    send({{"jsonrpc": "2.0", "id": rid, "result": {{"usage": {{"inputTokens": 12, "outputTokens": 4}}}}}})
                elif m == "session/cancel":
                    break
        """),
    )


class TestP112AcpSetModelValidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="modot-p1-12-")
        self.tmp = Path(self._tmp.name)
        self.work = self.tmp / "workspace"
        self.work.mkdir()
        self.logs_dir = self.tmp / "logs"
        self.logs_dir.mkdir()
        self._env = mock.patch.dict(
            os.environ,
            {
                "HARNESS_CLI_ENGINES": str(self.tmp / "cli_engines.json"),
                "MODOT_CLI_ACP_ASK_DISABLED": "0",
                "MODOT_CLI_WARM_DISABLED": "0",
                "MODOT_AGY_WARM": "1",
                "MODOT_WORKBUDDY_WARM": "1",
            },
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _start_trap_warm_server(self) -> tuple[ThreadingHTTPServer, int, threading.Thread, list[dict]]:
        warm_hits: list[dict] = []

        class _TrapHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads((self.rfile.read(length) if length > 0 else b"{}").decode("utf-8"))
                warm_hits.append({"path": self.path, "body": body})
                raw = json.dumps({"ok": False, "error": "should_not_be_called"}).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _TrapHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, port, t, warm_hits

    def test_acp_readers_close_pipes_even_when_eof_arrives_after_join(self) -> None:
        release = threading.Event()

        class LatePipe:
            def __init__(self):
                self.closed = threading.Event()

            def __iter__(self):
                release.wait(5)
                return iter(())

            def close(self):
                self.closed.set()

        proc = mock.Mock(stdout=LatePipe(), stderr=LatePipe())
        try:
            with mock.patch.object(ACP_TURN, "_build_acp_argv", return_value=(["fake"], [])), \
                 mock.patch.object(ACP_TURN.subprocess, "Popen", return_value=proc), \
                 mock.patch.object(ACP_TURN, "_kill_process_tree"):
                result = ACP_TURN.run_acp_approval_turn(
                    engine_id="agy", exe=sys.executable, prompt="stop", cwd=str(self.work),
                    conversation_id="test", run_id="late", state=mock.Mock(), should_stop=lambda: True,
                    started_at=time.monotonic(), idle_limit=10, wait_limit=10, wall_limit=10,
                )
                self.assertTrue(result["stopped"])
        finally:
            release.set()
        self.assertTrue(proc.stdout.closed.wait(2))
        self.assertTrue(proc.stderr.closed.wait(2))

    def test_01_set_model_rejection_zero_prompt_no_fallback_and_retry_after_fix(self) -> None:
        """AGY 与 WorkBuddy：set_model 被拒时 0 次 prompt、0 次暖池/单次回退、不虚报模型，修正模型后重试成功。"""
        srv, port, t_srv, warm_hits = self._start_trap_warm_server()
        try:
            ep = f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call"
            for eid in ("agy", "workbuddy"):
                with self.subTest(engine=eid):
                    warm_hits.clear()
                    log_rej = self.logs_dir / f"rpc_rej_{eid}.jsonl"
                    shim_rej = _make_acp_shim(self.tmp, f"acp_rej_{eid}", log_rej, set_model_behavior="reject")
                    oneshot_called = [0]

                    with mock.patch.object(CE, "detect_executable", return_value=(str(shim_rej), True)), \
                         mock.patch.object(CE.AgyAdapter, "build_command", side_effect=lambda *a, **k: oneshot_called.__setitem__(0, oneshot_called[0] + 1)), \
                         mock.patch.object(CE.WorkBuddyAdapter, "build_command", side_effect=lambda *a, **k: oneshot_called.__setitem__(0, oneshot_called[0] + 1)):
                        res = CE.run_cli_turn(
                            engine_id=eid,
                            prompt="do work on wanted model",
                            cwd=self.work,
                            conversation_id=f"conv-12-rej-{eid}",
                            run_id=f"run-12-rej-{eid}",
                            model="wanted",
                            permission_mode="ask",
                            mcp_endpoint=ep,
                            mcp_token="tok-12",
                            timeout_sec=10.0,
                        )
                    rows = [json.loads(ln) for ln in _read_lines(log_rej)]
                    methods = [r.get("method") for r in rows if "method" in r]
                    self.assertEqual(methods, ["initialize", "session/new", "session/set_model"], rows)
                    self.assertEqual(sum(1 for m in methods if m == "session/prompt"), 0)
                    self.assertEqual(len(warm_hits), 0, "选模失败绝不可回退暖池")
                    self.assertEqual(oneshot_called[0], 0, "选模失败绝不可回退单次进程")
                    self.assertFalse(res.get("ok"), res)
                    self.assertFalse(res.get("stopped"), res)
                    self.assertEqual(res.get("code"), "acp_set_model_failed", res)
                    self.assertEqual(res.get("requestedModel"), "wanted")
                    self.assertEqual(res.get("confirmedModel"), "base")
                    self.assertEqual(res.get("model"), "base", "严禁虚报未确认的模型 wanted")
                    self.assertEqual((res.get("usage") or {}).get("model"), "base")
                    self.assertEqual((res.get("metrics") or {}).get("mode"), "acp")
                    self.assertEqual(CE.classify_cli_transient_failure(res), (False, ""))

                    # 未知当前模型（session/new 未返回 models）时：不得虚报 wanted
                    log_unk = self.logs_dir / f"rpc_unk_{eid}.jsonl"
                    shim_unk = _make_acp_shim(self.tmp, f"acp_unk_{eid}", log_unk, set_model_behavior="reject", omit_models_obj=True)
                    with mock.patch.object(CE, "detect_executable", return_value=(str(shim_unk), True)):
                        res_unk = CE.run_cli_turn(
                            engine_id=eid,
                            prompt="unknown current model",
                            cwd=self.work,
                            conversation_id=f"conv-12-unk-{eid}",
                            run_id=f"run-12-unk-{eid}",
                            model="wanted",
                            permission_mode="ask",
                            mcp_endpoint=ep,
                            mcp_token="tok-12",
                            timeout_sec=10.0,
                        )
                    self.assertFalse(res_unk.get("ok"), res_unk)
                    self.assertEqual(res_unk.get("requestedModel"), "wanted")
                    self.assertEqual(res_unk.get("confirmedModel"), "")
                    self.assertEqual(res_unk.get("model"), "")

                    # 修正模型后正常重试一次 -> 成功且只发一次 prompt
                    log_ok = self.logs_dir / f"rpc_retry_{eid}.jsonl"
                    shim_ok = _make_acp_shim(self.tmp, f"acp_retry_{eid}", log_ok, set_model_behavior="ok")
                    with mock.patch.object(CE, "detect_executable", return_value=(str(shim_ok), True)):
                        res_ok = CE.run_cli_turn(
                            engine_id=eid,
                            prompt="retry with good model",
                            cwd=self.work,
                            conversation_id=f"conv-12-rej-{eid}",
                            run_id=f"run-12-retry-{eid}",
                            model="good-v2",
                            permission_mode="ask",
                            mcp_endpoint=ep,
                            mcp_token="tok-12",
                            timeout_sec=10.0,
                        )
                    rows_ok = [json.loads(ln) for ln in _read_lines(log_ok)]
                    methods_ok = [r.get("method") for r in rows_ok if "method" in r]
                    self.assertEqual(methods_ok, ["initialize", "session/new", "session/set_model", "session/prompt"])
                    self.assertTrue(res_ok.get("ok"), res_ok)
                    self.assertEqual(res_ok.get("model"), "good-v2")
                    self.assertEqual(res_ok.get("confirmedModel"), "good-v2")
                    self.assertEqual(res_ok.get("requestedModel"), "good-v2")
                    self.assertIn("RAN_ON:good-v2", str(res_ok.get("text") or ""))
        finally:
            srv.shutdown()
            srv.server_close()
            t_srv.join(timeout=2.0)

    def test_02_set_model_cancel_timeout_disconnect_id_mismatch_and_echo_mismatch(self) -> None:
        """取消 / 超时 / 断流 / ID 不匹配 / 回显不符均 0 次 prompt、0 次替代模式提交，且取消与失败可清晰区分。"""
        srv, port, t_srv, warm_hits = self._start_trap_warm_server()
        try:
            ep = f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call"
            for eid in ("agy", "workbuddy"):
                for mode in ("cancel", "timeout", "disconnect", "id_mismatch", "echo_mismatch", "false", "invalid"):
                    with self.subTest(engine=eid, failure_mode=mode):
                        warm_hits.clear()
                        log_p = self.logs_dir / f"rpc_{eid}_{mode}.jsonl"
                        sm_marker = (self.tmp / f"sm_mk_{eid}_{mode}.flag") if mode == "cancel" else None
                        beh = "slow_for_cancel" if mode == "cancel" else mode
                        shim = _make_acp_shim(
                            self.tmp, f"acp_{eid}_{mode}", log_p,
                            set_model_behavior=beh,
                            set_model_marker=sm_marker,
                        )
                        stop_flag = [False]
                        if mode == "cancel" and sm_marker is not None:
                            def _cancel_on_set_model(mk=sm_marker, sf=stop_flag):
                                dl = time.monotonic() + 8.0
                                while time.monotonic() < dl and not mk.is_file():
                                    time.sleep(0.02)
                                time.sleep(0.05)
                                sf[0] = True
                            threading.Thread(target=_cancel_on_set_model, daemon=True).start()

                        with mock.patch.object(CE, "detect_executable", return_value=(str(shim), True)), \
                             mock.patch.object(ACP_TURN, "_ACP_SET_MODEL_TIMEOUT_SEC", 3.0 if mode == "cancel" else 0.35):
                            res = CE.run_cli_turn(
                                engine_id=eid,
                                prompt="must not prompt",
                                cwd=self.work,
                                conversation_id=f"conv-12-{eid}-{mode}",
                                run_id=f"run-12-{eid}-{mode}",
                                model="wanted",
                                permission_mode="ask",
                                mcp_endpoint=ep,
                                mcp_token="tok-12",
                                should_stop=lambda sf=stop_flag: sf[0],
                                timeout_sec=10.0,
                            )
                        rows = [json.loads(ln) for ln in _read_lines(log_p)]
                        methods = [r.get("method") for r in rows if "method" in r]
                        self.assertEqual(sum(1 for m in methods if m == "session/prompt"), 0, rows)
                        self.assertEqual(len(warm_hits), 0, "不可偷偷走暖池")
                        self.assertFalse(res.get("ok"), res)
                        self.assertEqual(res.get("confirmedModel"), "base", res)
                        self.assertEqual(res.get("model"), "base", res)
                        self.assertEqual(res.get("requestedModel"), "wanted", res)
                        if mode == "cancel":
                            self.assertTrue(res.get("stopped"), res)
                            self.assertEqual(res.get("code"), "interrupted", res)
                            self.assertEqual(res.get("modelSwitchStatus"), "cancelled")
                        else:
                            self.assertFalse(res.get("stopped"), res)
                            self.assertEqual(res.get("code"), "acp_set_model_failed", res)
        finally:
            srv.shutdown()
            srv.server_close()
            t_srv.join(timeout=2.0)

    def test_03_shortcuts_display_name_resume_approval_and_tools_both_engines(self) -> None:
        """默认模型与已在目标模型 0 次 set_model；显示名映射、session/load 续聊、审批桥接与工具步骤均正常。"""
        for eid in ("agy", "workbuddy"):
            with self.subTest(engine=eid):
                # 3a. 默认模型（"" 与 "default-model"）-> 0 次 set_model
                for def_m in ("", "default-model"):
                    log_def = self.logs_dir / f"rpc_def_{eid}_{def_m or 'empty'}.jsonl"
                    shim_def = _make_acp_shim(self.tmp, f"acp_def_{eid}_{def_m or 'empty'}", log_def, current_model="base", set_model_behavior="reject")
                    with mock.patch.object(CE, "detect_executable", return_value=(str(shim_def), True)):
                        r_def = CE.run_cli_turn(
                            engine_id=eid,
                            prompt="default model turn",
                            cwd=self.work,
                            conversation_id=f"conv-def-{eid}",
                            run_id=f"run-def-{eid}",
                            model=def_m,
                            permission_mode="ask",
                            timeout_sec=10.0,
                        )
                    methods_def = [json.loads(ln).get("method") for ln in _read_lines(log_def) if "method" in json.loads(ln)]
                    self.assertEqual(methods_def, ["initialize", "session/new", "session/prompt"])
                    self.assertTrue(r_def.get("ok"), r_def)
                    self.assertEqual(r_def.get("confirmedModel"), "base")
                    self.assertEqual(r_def.get("model"), "base")

                # 3b. 已在目标模型 -> 0 次 set_model
                log_same = self.logs_dir / f"rpc_same_{eid}.jsonl"
                shim_same = _make_acp_shim(self.tmp, f"acp_same_{eid}", log_same, current_model="wanted", set_model_behavior="reject")
                with mock.patch.object(CE, "detect_executable", return_value=(str(shim_same), True)):
                    r_same = CE.run_cli_turn(
                        engine_id=eid,
                        prompt="already on wanted",
                        cwd=self.work,
                        conversation_id=f"conv-same-{eid}",
                        run_id=f"run-same-{eid}",
                        model="wanted",
                        permission_mode="ask",
                        timeout_sec=10.0,
                    )
                methods_same = [json.loads(ln).get("method") for ln in _read_lines(log_same) if "method" in json.loads(ln)]
                self.assertEqual(methods_same, ["initialize", "session/new", "session/prompt"])
                self.assertTrue(r_same.get("ok"), r_same)
                self.assertEqual(r_same.get("model"), "wanted")
                self.assertEqual(r_same.get("modelSwitchStatus"), "already_selected")

                # 3c. 显示名映射 + session/load 恢复 + 审批与工具回执
                log_full = self.logs_dir / f"rpc_full_{eid}.jsonl"
                shim_full = _make_acp_shim(
                    self.tmp,
                    f"acp_full_{eid}",
                    log_full,
                    current_model="base",
                    set_model_behavior="ok_empty",
                    load_behavior="ok",
                    with_approval_and_tool=True,
                )
                ir_seen: list[dict] = []
                appr_calls: list[dict] = []

                def _fake_approval(**kw):
                    appr_calls.append(kw)
                    return ("allow", False)

                with mock.patch.object(CE, "detect_executable", return_value=(str(shim_full), True)), \
                     mock.patch.object(ACP_TURN, "request_cli_tool_approval", side_effect=_fake_approval):
                    r_full = CE.run_cli_turn(
                        engine_id=eid,
                        prompt="display name + resume + approval",
                        cwd=self.work,
                        conversation_id=f"conv-full-{eid}",
                        run_id=f"run-full-{eid}",
                        model="Wanted Display",
                        resume_session_id="acp-prev-77",
                        permission_mode="ask",
                        on_ir=lambda ev: ir_seen.append(ev),
                        timeout_sec=10.0,
                    )
                rows_full = [json.loads(ln) for ln in _read_lines(log_full)]
                methods_full = [r.get("method") for r in rows_full if "method" in r]
                self.assertEqual(methods_full, ["initialize", "session/load", "session/set_model", "session/prompt"], rows_full)
                sm_row = next(r for r in rows_full if r.get("method") == "session/set_model")
                self.assertEqual(sm_row.get("modelId"), "wanted", "显示名应映射为规范 modelId")
                self.assertEqual(sm_row.get("sessionId"), "acp-prev-77")
                self.assertTrue(r_full.get("ok"), r_full)
                self.assertEqual(r_full.get("requestedModel"), "Wanted Display")
                self.assertEqual(r_full.get("confirmedModel"), "wanted")
                self.assertEqual(r_full.get("model"), "wanted")
                self.assertEqual(r_full.get("externalSessionId"), "acp-prev-77")
                self.assertEqual(len(appr_calls), 1, "仅原生命令走审批卡，Modot MCP 自动放行")
                self.assertEqual(appr_calls[0].get("tool_name"), "run_command")
                self.assertGreaterEqual(int(r_full.get("stepCount") or 0), 1)
                self.assertTrue(any(e.get("type") == "step" and e.get("state") == "completed" for e in ir_seen))
                self.assertIn("RAN_ON:wanted", str(r_full.get("text") or ""))


# ═══════════════════════════════════════════════════════════════════════════
# P1-13: 多消息正文选择、断流保留与暖池/单次双入口校验
# ═══════════════════════════════════════════════════════════════════════════


class TestP113MultiMessageOutputSelection(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="modot-p1-13-")
        self.tmp = Path(self._tmp.name)
        self.work = self.tmp / "workspace"
        self.work.mkdir()
        self.counter_dir = self.tmp / "counters"
        self.counter_dir.mkdir()
        self._env = mock.patch.dict(
            os.environ,
            {
                "HARNESS_CLI_ENGINES": str(self.tmp / "cli_engines.json"),
                "MODOT_CLI_WARM_DISABLED": "0",
                "MODOT_CODEX_WARM": "1",
                "MODOT_WORKBUDDY_WARM": "1",
                "MODOT_CLAUDE_WARM": "1",
            },
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_01_direct_resolver_and_length_invariance_on_disconnect(self) -> None:
        """直接函数与完整流在长->短、短->长、等长、中文多字节、空尾帧下绝不依赖字符长度，且断流绝不伪装 ok=True。"""
        # 1a. 最小函数样例
        direct = CE._resolve_cli_text_output("first long", ["OK"], ["OK"], stopped=False)
        self.assertIn("first long", direct)
        self.assertIn("OK", direct)
        self.assertIn(CE._INCOMPLETE_REPLY_MARKER, direct)

        # 1b. 全链路长度无关性矩阵（经过 CodexAdapter -> _CliTurnState -> run_cli_turn）
        cases = [
            ("long_then_short", "first long opening statement", "OK"),
            ("short_then_long", "OK", "second message is dramatically longer than the first one"),
            ("equal_length", "AAAA1234", "BBBB5678"),
            ("chinese_multibyte", "先完整检查当前项目目录结构与全部依赖配置", "好的"),
        ]
        for label, msg_a, msg_b in cases:
            with self.subTest(length_case=label):
                shim = _make_py_shim(
                    self.tmp,
                    f"cx_len_{label}",
                    textwrap.dedent(f"""\
                        import json, sys
                        print(json.dumps({{"type": "thread.started", "thread_id": "cx-{label}"}}), flush=True)
                        print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "id": "msg-A", "text": {msg_a!r}}}}}), flush=True)
                        print(json.dumps({{"type": "item.delta", "item_type": "agent_message", "item_id": "msg-B", "seq": 1, "delta": {msg_b!r}}}), flush=True)
                        # 空尾帧绝不可冲掉 msg-B
                        print(json.dumps({{"type": "item.delta", "item_type": "agent_message", "item_id": "msg-B", "seq": 2, "delta": ""}}), flush=True)
                        sys.exit(0)
                    """),
                )
                live_irs: list[dict] = []
                with mock.patch.object(CE, "detect_executable", return_value=(str(shim), True)), \
                     mock.patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}):
                    res = CE.run_cli_turn(
                        engine_id="codex",
                        prompt="length invariance",
                        cwd=self.work,
                        conversation_id=f"conv-13-{label}",
                        run_id=f"run-13-{label}",
                        on_ir=lambda ev: live_irs.append(ev),
                        timeout_sec=10.0,
                    )
                self.assertFalse(res.get("ok"), f"{label}: 未完成回复绝不可伪装为 ok=True: {res}")
                self.assertTrue(res.get("incomplete"), res)
                self.assertEqual(res.get("code"), "incomplete_stream", res)
                self.assertEqual(CE.classify_cli_transient_failure(res), (False, ""))
                # 实时流可见 B
                self.assertTrue(
                    any(e.get("type") == "message" and e.get("messageId") == "msg-B" and e.get("text") == msg_b for e in live_irs),
                    live_irs,
                )
                # 持久化正文与结构化 messages 均保留 A 且显式标明 B 未完成
                self.assertEqual(res.get("text"), f"{msg_a}\n\n{CE._INCOMPLETE_REPLY_MARKER}\n{msg_b}")
                msgs = res.get("messages") or []
                self.assertEqual(len(msgs), 2, msgs)
                self.assertEqual(msgs[0]["messageId"], "msg-A")
                self.assertEqual(msgs[0]["text"], msg_a)
                self.assertTrue(msgs[0]["completed"])
                self.assertEqual(msgs[1]["messageId"], "msg-B")
                self.assertEqual(msgs[1]["text"], msg_b)
                self.assertFalse(msgs[1]["completed"])

        # 1c. 仅有空尾帧（B 无正文）时：不生成空未完成块
        shim_empty = _make_py_shim(
            self.tmp,
            "cx_empty_tail",
            textwrap.dedent("""\
                import json
                print(json.dumps({"type": "thread.started", "thread_id": "cx-empty"}), flush=True)
                print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "id": "msg-A", "text": "first long"}}), flush=True)
                print(json.dumps({"type": "item.delta", "item_type": "agent_message", "item_id": "msg-B", "delta": ""}), flush=True)
                print(json.dumps({"type": "turn.completed"}), flush=True)
            """),
        )
        with mock.patch.object(CE, "detect_executable", return_value=(str(shim_empty), True)), \
             mock.patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}):
            res_empty = CE.run_cli_turn(
                engine_id="codex",
                prompt="empty tail",
                cwd=self.work,
                conversation_id="conv-13-empty",
                run_id="run-13-empty",
                timeout_sec=10.0,
            )
        self.assertTrue(res_empty.get("ok"), res_empty)
        self.assertEqual(res_empty.get("text"), "first long")
        self.assertNotIn(CE._INCOMPLETE_REPLY_MARKER, str(res_empty.get("text") or ""))

    def test_02_same_message_dedup_snapshots_tools_between_messages_and_legacy_no_id(self) -> None:
        """同消息增量/重传/快照/最终全文不重复；消息间夹工具保留；旧无 ID 格式保守处理。"""
        # 2a. 同消息增量 + 重复 seq 重传 + 最终全文 + 迟到旧增量 -> 绝不重复拼接
        adp_cx = CE.CodexAdapter()
        live_dedup: list[dict] = []
        st_dedup = CE._CliTurnState(
            engine_id="codex",
            adapter=adp_cx,
            eff_model="m",
            resume_session_id="",
            started_at=time.monotonic(),
            on_ir=lambda ev: live_dedup.append(ev),
        )
        for line in (
            json.dumps({"type": "item.delta", "item_type": "agent_message", "item_id": "m1", "seq": 1, "delta": "Hel"}),
            json.dumps({"type": "item.delta", "item_type": "agent_message", "item_id": "m1", "seq": 1, "delta": "Hel"}),  # 重传
            json.dumps({"type": "item.delta", "item_type": "agent_message", "item_id": "m1", "seq": 2, "delta": "lo"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "id": "m1", "text": "Hello"}}),
            json.dumps({"type": "item.delta", "item_type": "agent_message", "item_id": "m1", "seq": 2, "delta": "lo"}),  # 完成后迟到重传
            json.dumps({"type": "turn.completed"}),
        ):
            st_dedup.consume_line(line)
        out_dedup = CE._resolve_cli_text_output(
            st_dedup.final_message, st_dedup.message_chunks, st_dedup.chunks_after_final, segments=st_dedup.message_segments
        )
        self.assertEqual(out_dedup, "Hello")
        self.assertFalse(st_dedup.has_incomplete_message())
        live_deltas = [e["text"] for e in live_dedup if e.get("type") == "message" and e.get("delta")]
        self.assertEqual(live_deltas, ["Hel", "lo"], "重传 delta 也不得重复推送直播流")

        # 2b. 累计全文快照（含重复快照与乱序旧前缀）-> 不重复且不被旧前缀倒退
        st_snap = CE._CliTurnState(
            engine_id="codex",
            adapter=CE.CodexAdapter(),
            eff_model="m",
            resume_session_id="",
            started_at=time.monotonic(),
        )
        for line in (
            json.dumps({"type": "item.updated", "item": {"type": "agent_message", "id": "s1", "text": "H"}}),
            json.dumps({"type": "item.updated", "item": {"type": "agent_message", "id": "s1", "text": "Hello"}}),
            json.dumps({"type": "item.updated", "item": {"type": "agent_message", "id": "s1", "text": "Hel"}}),  # 乱序旧前缀
            json.dumps({"type": "item.updated", "item": {"type": "agent_message", "id": "s1", "text": "Hello"}}),  # 重复快照
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "id": "s1", "text": "Hello!"}}),
            json.dumps({"type": "turn.completed"}),
        ):
            st_snap.consume_line(line)
        self.assertEqual(
            CE._resolve_cli_text_output(st_snap.final_message, st_snap.message_chunks, st_snap.chunks_after_final, segments=st_snap.message_segments),
            "Hello!",
        )

        # 2c. 不同消息间夹工具调用 + 正常完成 -> 仅返回最终完整答案（不无条件拼接），工具步与历史均保留
        shim_tool = _make_py_shim(
            self.tmp,
            "cx_tool_between",
            textwrap.dedent("""\
                import json
                print(json.dumps({"type": "thread.started", "thread_id": "cx-tb"}), flush=True)
                print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "id": "m1", "text": "first long preamble before tool"}}), flush=True)
                print(json.dumps({"type": "item.started", "item": {"type": "command_execution", "id": "cmd-1", "command": "echo check"}}), flush=True)
                print(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "id": "cmd-1", "command": "echo check", "exit_code": 0, "aggregated_output": "check"}}), flush=True)
                print(json.dumps({"type": "item.delta", "item_type": "agent_message", "item_id": "m2", "delta": "OK"}), flush=True)
                print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "id": "m2", "text": "OK"}}), flush=True)
                print(json.dumps({"type": "turn.completed"}), flush=True)
            """),
        )
        with mock.patch.object(CE, "detect_executable", return_value=(str(shim_tool), True)), \
             mock.patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}):
            r_tb = CE.run_cli_turn(
                engine_id="codex",
                prompt="tool between messages",
                cwd=self.work,
                conversation_id="conv-13-tb",
                run_id="run-13-tb",
                timeout_sec=10.0,
            )
        self.assertTrue(r_tb.get("ok"), r_tb)
        self.assertEqual(r_tb.get("text"), "OK", "正常完成后返回权威新消息，绝不把开场白与终稿盲目拼成一段")
        self.assertGreaterEqual(int(r_tb.get("stepCount") or 0), 2)
        self.assertEqual([m["text"] for m in (r_tb.get("messages") or [])], ["first long preamble before tool", "OK"])

        # 2d. 无 messageId 旧格式：保留原始事件、正常流式与纯文本均正常，断流短尾段也能保留
        class _LegacyNoIdAdapter(CliEngineAdapter):
            engine_id = "legacy_mock"

            def parse_line(self, raw_line: str):
                obj = json.loads(raw_line)
                return [ir_message(obj["text"], delta=obj["delta"])]

        st_leg = CE._CliTurnState(
            engine_id="legacy_mock",
            adapter=_LegacyNoIdAdapter(),
            eff_model="",
            resume_session_id="",
            started_at=time.monotonic(),
        )
        st_leg.consume_line(json.dumps({"delta": False, "text": "first long legacy"}))
        st_leg.consume_line(json.dumps({"delta": True, "text": "OK"}))
        self.assertTrue(st_leg.has_incomplete_message())
        self.assertEqual(len(st_leg.raw_message_events), 2)
        self.assertEqual(
            CE._resolve_cli_text_output(st_leg.final_message, st_leg.message_chunks, st_leg.chunks_after_final, segments=st_leg.message_segments),
            f"first long legacy\n\n{CE._INCOMPLETE_REPLY_MARKER}\nOK",
        )

        # 纯文本单段无 ID 正常退出（rc=0）仍应 ok=True
        shim_plain = _make_py_shim(self.tmp, "plain_cli", "print('plain output line', flush=True)\n")
        with mock.patch.object(CE, "detect_executable", return_value=(str(shim_plain), True)), \
             mock.patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}):
            r_plain = CE.run_cli_turn(
                engine_id="codex",
                prompt="plain",
                cwd=self.work,
                conversation_id="conv-13-plain",
                run_id="run-13-plain",
                timeout_sec=10.0,
            )
        self.assertTrue(r_plain.get("ok"), r_plain)
        self.assertEqual(r_plain.get("text"), "plain output line")

    def test_snapshot_completion_without_changed_text(self) -> None:
        for mid in ("m", ""):
            with self.subTest(message_id=mid):
                state = CE._CliTurnState(
                    engine_id="workbuddy", adapter=CE.WorkBuddyAdapter(), eff_model="test",
                    resume_session_id="", started_at=0.0,
                )
                for seq, done in enumerate((False, True), 1):
                    suppressed = state.record_message_event(ir_message(
                        "OK", mode="snapshot", message_id=mid, completed=done, seq=seq,
                    ))
                    self.assertEqual(suppressed, done)
                    self.assertEqual(state.has_incomplete_message(), not done)
                self.assertTrue(state.export_messages()[0]["completed"])
                self.assertEqual(state.final_message, "OK")

    def test_workbuddy_same_frame_text_blocks(self) -> None:
        live = []
        state = CE._CliTurnState(
            engine_id="workbuddy", adapter=CE.WorkBuddyAdapter(), eff_model="test",
            resume_session_id="", started_at=0.0, on_ir=live.append,
        )
        frame = {"type": "assistant", "message": {
            "id": "M", "content": [{"type": "text", "text": part} for part in ("A", "B")],
        }}
        state.consume_line(json.dumps(frame))
        self.assertEqual([e["text"] for e in live if e["type"] == "message"], ["AB"])
        self.assertEqual([e["text"] for e in state.export_messages()], ["AB"])
        self.assertEqual(state.final_message, "AB")

    def test_claude_kimi_same_frame_text_blocks(self) -> None:
        for engine, adapter in (("claude", CE.ClaudeAdapter()), ("kimi", CE.KimiAdapter())):
            with self.subTest(engine=engine):
                blocks = [{"type": "text", "text": part} for part in ("A", "B")]
                frame = {"type": "assistant", "message_id": "m", "seq": 3}
                body = frame if engine == "kimi" else frame.setdefault("message", {})
                body["content"] = blocks
                # Replay and the provider's identical turn summary must not echo the answer.
                frames = [frame, frame, {"type": "result", "subtype": "success", "result": "AB"}]
                shim = _make_py_shim(self.tmp, f"{engine}_blocks", "".join(
                    f"print({json.dumps(row)!r}, flush=True)\n" for row in frames
                ))
                live = []
                with mock.patch.object(CE, "detect_executable", return_value=(str(shim), True)), \
                     mock.patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}):
                    result = CE.run_cli_turn(
                        engine_id=engine, prompt="blocks", cwd=self.work, on_ir=live.append,
                        conversation_id=f"conv-{engine}-blocks", run_id=f"run-{engine}-blocks",
                        timeout_sec=10.0,
                    )
                self.assertTrue(result.get("ok"), result)
                self.assertEqual(result["text"], "AB")
                self.assertEqual([m["text"] for m in result["messages"]], ["AB"])
                self.assertEqual([ev["text"] for ev in live if ev["type"] == "message"], ["AB"])
                frame["partial"] = True
                body["content"] = [
                    {"type": "thinking", "thinking": "think"}, blocks[0],
                    {"type": "tool_use", "name": "read", "id": "t"}, blocks[1],
                ]
                events = adapter.parse_line(json.dumps(frame))
                self.assertEqual([ev["type"] for ev in events], ["thought", "message", "step"])
                self.assertEqual(events[1], ir_message(
                    "AB", message_id="m", mode="snapshot", completed=False, stage="assistant", seq=3,
                ))

    def test_no_id_stop_after_tool_step(self) -> None:
        class LegacyAdapter(CliEngineAdapter):
            def parse_line(self, raw):
                return [json.loads(raw)]

        state = CE._CliTurnState(
            engine_id="legacy", adapter=LegacyAdapter(), eff_model="test",
            resume_session_id="", started_at=0.0,
        )
        report = "报告细节。" * 120
        for event in (ir_message(report, delta=True), {"type": "step", "tool": "read"}, ir_message("已中断")):
            state.consume_line(json.dumps(event))
        self.assertEqual(state.step_count, 1)
        for stopped, expected in ((True, report), (False, "已中断")):
            self.assertEqual(CE._resolve_cli_text_output(
                state.final_message, state.message_chunks, state.chunks_after_final,
                segments=state.message_segments, stopped=stopped,
            ), expected)
        self.assertEqual([m["text"] for m in state.export_messages()], [report, "已中断"])

    def test_no_id_workbuddy_assistant_on_stop_and_normal_finish(self) -> None:
        report = "报告细节。" * 120
        cases = (
            ("assistant", True, "已中断", report),
            ("assistant", False, "修订后的终稿", "修订后的终稿"),
            ("assistant", True, report + "结尾", report + "结尾"),
            ("turn_result", True, "interrupted", report),
            ("turn_result", False, "OK", "OK"),
        )
        for stage, stopped, final_text, expected in cases:
            with self.subTest(stage=stage, stopped=stopped, final=final_text[-6:]):
                rows = [
                    {"type": "stream_event", "event": {"type": "content_block_delta",
                     "delta": {"type": "text_delta", "text": report}}},
                    ({"type": "assistant", "message": {"content": [{"type": "text", "text": final_text}]}}
                     if stage == "assistant" else {"type": "result", "subtype": "success", "result": final_text}),
                ]
                shim = _make_py_shim(self.tmp, "wb_no_id", "".join(
                    f"print({json.dumps(row)!r}, flush=True)\n" for row in rows
                ) + ("import time; time.sleep(5)\n" if stopped else ""))
                live = []
                with mock.patch.object(CE, "detect_executable", return_value=(str(shim), True)), \
                     mock.patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}):
                    result = CE.run_cli_turn(
                        engine_id="workbuddy", prompt="no id", cwd=self.work,
                        conversation_id="conv-wb-no-id", run_id="run-wb-no-id",
                        on_ir=live.append, timeout_sec=10.0,
                        should_stop=lambda: stopped and any(e.get("stage") == stage for e in live),
                    )
                self.assertEqual(bool(result.get("stopped")), stopped, result)
                self.assertEqual(result["ok"], not stopped)
                self.assertEqual([e["text"] for e in live if e["type"] == "message"], [report, final_text])
                self.assertEqual(result["text"], expected)
                if expected == report:
                    self.assertEqual(result["messages"][0]["text"], report)
                    self.assertFalse(result["messages"][0]["completed"])
                else:
                    self.assertEqual([m["text"] for m in result["messages"]], [final_text])

    def test_03_delta_and_snapshot_adapters_warm_and_oneshot_matrix(self) -> None:
        """增量适配器（Codex）与快照适配器（WorkBuddy）分别回放暖池与单次入口：正常、停止、断流、重连（0 重复执行）。"""
        # ── A. 增量适配器（Codex）单次入口：normal / stop / drop ──
        for scenario in ("normal", "stop", "drop"):
            with self.subTest(adapter="codex_delta", entry="oneshot", scenario=scenario):
                c_f = self.counter_dir / f"cx_os_{scenario}.txt"
                marker = self.tmp / f"mk_cx_os_{scenario}.flag"
                shim = _make_py_shim(
                    self.tmp,
                    f"cx_os_{scenario}",
                    textwrap.dedent(f"""\
                        import json, sys, time
                        from pathlib import Path
                        with open({str(c_f)!r}, "a", encoding="utf-8") as fh:
                            fh.write("exec\\n")
                            fh.flush()
                        print(json.dumps({{"type": "thread.started", "thread_id": "cx-os-{scenario}"}}), flush=True)
                        print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "id": "msg-A", "text": "first long"}}}}), flush=True)
                        print(json.dumps({{"type": "item.delta", "item_type": "agent_message", "item_id": "msg-B", "seq": 1, "delta": "OK"}}), flush=True)
                        if {scenario!r} == "stop":
                            Path({str(marker)!r}).write_text("ready", encoding="utf-8")
                            time.sleep(5.0)
                        elif {scenario!r} == "drop":
                            sys.exit(0)
                        else:
                            print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "id": "msg-B", "text": "OK"}}}}), flush=True)
                            print(json.dumps({{"type": "turn.completed"}}), flush=True)
                    """),
                )
                stop_flag = [False]
                if scenario == "stop":
                    def _stop_when_ready(m=marker, sf=stop_flag):
                        dl = time.monotonic() + 5.0
                        while time.monotonic() < dl and not m.is_file():
                            time.sleep(0.02)
                        time.sleep(0.10)
                        sf[0] = True
                    threading.Thread(target=_stop_when_ready, daemon=True).start()

                with mock.patch.object(CE, "detect_executable", return_value=(str(shim), True)), \
                     mock.patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}):
                    res = CE.run_cli_turn(
                        engine_id="codex",
                        prompt="delta oneshot",
                        cwd=self.work,
                        conversation_id=f"conv-cx-os-{scenario}",
                        run_id=f"run-cx-os-{scenario}",
                        should_stop=lambda sf=stop_flag: sf[0],
                        timeout_sec=10.0,
                    )
                self.assertEqual(_read_lines(c_f), ["exec"])
                if scenario == "normal":
                    self.assertTrue(res.get("ok"), res)
                    self.assertEqual(res.get("text"), "OK")
                elif scenario == "stop":
                    self.assertTrue(res.get("stopped"), res)
                    self.assertEqual(res.get("text"), f"first long\n\n{CE._INCOMPLETE_REPLY_MARKER}\nOK")
                else:
                    self.assertFalse(res.get("ok"), res)
                    self.assertTrue(res.get("incomplete"), res)
                    self.assertEqual(res.get("text"), f"first long\n\n{CE._INCOMPLETE_REPLY_MARKER}\nOK")

        # ── B. 增量适配器（Codex）暖池入口：normal / stop / drop / reconnect（0 重复执行）──
        for scenario in ("normal", "stop", "drop", "reconnect"):
            with self.subTest(adapter="codex_delta", entry="warm", scenario=scenario):
                c_f = self.counter_dir / f"cx_warm_{scenario}.txt"
                marker = self.tmp / f"mk_cx_warm_{scenario}.flag"
                warm_shim = _make_py_shim(
                    self.tmp,
                    f"cx_warm_{scenario}",
                    textwrap.dedent(f"""\
                        import json, sys, time
                        from pathlib import Path
                        scen = {scenario!r}
                        thread_id = "cx-warm-thread-1"
                        for raw in sys.stdin:
                            s = raw.strip()
                            if not s: continue
                            msg = json.loads(s)
                            m = msg.get("method")
                            rid = msg.get("id")
                            if m == "initialize":
                                print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"serverInfo": {{"name": "fake"}}}}}}), flush=True)
                            elif m in ("thread/start", "thread/resume"):
                                print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"thread": {{"id": thread_id}}}}}}), flush=True)
                            elif m == "turn/start":
                                with open({str(c_f)!r}, "a", encoding="utf-8") as fh:
                                    fh.write("warm\\n")
                                    fh.flush()
                                print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"turn": {{"id": "t1"}}}}}}), flush=True)
                                print(json.dumps({{"jsonrpc": "2.0", "method": "turn/started", "params": {{"threadId": thread_id, "turn": {{"id": "t1"}}}}}}), flush=True)
                                print(json.dumps({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"threadId": thread_id, "item": {{"type": "agentMessage", "id": "msg-A", "text": "first long"}}}}}}), flush=True)
                                print(json.dumps({{"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {{"threadId": thread_id, "itemId": "msg-B", "delta": "OK"}}}}), flush=True)
                                if scen == "stop":
                                    Path({str(marker)!r}).write_text("ready", encoding="utf-8")
                                    time.sleep(5.0)
                                elif scen == "drop":
                                    time.sleep(0.15)
                                    sys.exit(0)
                                else:
                                    if scen == "reconnect":
                                        time.sleep(0.25)
                                    print(json.dumps({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"threadId": thread_id, "item": {{"type": "agentMessage", "id": "msg-B", "text": "OK"}}}}}}), flush=True)
                                    print(json.dumps({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"threadId": thread_id, "turn": {{"id": "t1", "status": "completed"}}}}}}), flush=True)
                            elif m == "turn/interrupt":
                                print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{}}}}), flush=True)
                                print(json.dumps({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"threadId": thread_id, "turn": {{"id": "t1", "status": "interrupted"}}}}}}), flush=True)
                    """),
                )
                os_shim = _make_oneshot_counter_shim(self.tmp, c_f, f"cx_os_trap_{scenario}", "codex")
                cx_pool = CSP.CodexAppServerPool(ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
                dm = CWP.WarmDispatchManager()
                policy = (
                    {"drop_after_substr_once": '"delta": "OK"'}
                    if scenario == "reconnect"
                    else ({"drop_after_substr_once": '"delta": "OK"', "attach_404": True} if scenario == "drop" else {})
                )
                srv, port, t_srv, tel = _start_dispatch_http_server(
                    pools={"codex": cx_pool},
                    dispatch_mgr=dm,
                    exe_by_engine={"codex": str(warm_shim)},
                    drop_policy=policy,
                )
                stop_flag = [False]
                if scenario == "stop":
                    def _stop_warm(m=marker, sf=stop_flag):
                        dl = time.monotonic() + 5.0
                        while time.monotonic() < dl and not m.is_file():
                            time.sleep(0.02)
                        time.sleep(0.15)
                        sf[0] = True
                    threading.Thread(target=_stop_warm, daemon=True).start()
                try:
                    with mock.patch.object(CE, "detect_executable", return_value=(str(os_shim), True)):
                        res = CE.run_cli_turn(
                            engine_id="codex",
                            prompt="delta warm",
                            cwd=self.work,
                            conversation_id=f"conv-cx-warm-{scenario}",
                            run_id=f"run-cx-warm-{scenario}",
                            mcp_endpoint=f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call",
                            mcp_token="tok-cx-warm",
                            should_stop=lambda sf=stop_flag: sf[0],
                            timeout_sec=10.0,
                        )
                finally:
                    srv.shutdown()
                    srv.server_close()
                    t_srv.join(timeout=2.0)
                    dm.shutdown_all()
                    cx_pool.shutdown_all()
                self.assertEqual(_read_lines(c_f), ["warm"], f"scenario={scenario} 绝不可重复执行或回退 oneshot")
                self.assertEqual((res.get("metrics") or {}).get("mode"), "warm")
                if scenario in {"normal", "reconnect"}:
                    self.assertTrue(res.get("ok"), res)
                    self.assertEqual(res.get("text"), "OK")
                    if scenario == "reconnect":
                        self.assertGreaterEqual(len(tel["warm_attach_reqs"]), 1)
                elif scenario == "stop":
                    self.assertTrue(res.get("stopped"), res)
                    self.assertEqual(res.get("text"), f"first long\n\n{CE._INCOMPLETE_REPLY_MARKER}\nOK")
                else:
                    self.assertFalse(res.get("ok"), res)
                    self.assertTrue(res.get("unverified") or res.get("incomplete"), res)
                    self.assertEqual(res.get("text"), f"first long\n\n{CE._INCOMPLETE_REPLY_MARKER}\nOK")

        # ── C. 快照适配器（WorkBuddy 累计 snapshot）单次入口：normal / stop / drop ──
        for scenario in ("normal", "stop", "drop"):
            with self.subTest(adapter="workbuddy_snapshot", entry="oneshot", scenario=scenario):
                c_f = self.counter_dir / f"wb_os_{scenario}.txt"
                marker = self.tmp / f"mk_wb_os_{scenario}.flag"
                shim = _make_py_shim(
                    self.tmp,
                    f"wb_os_{scenario}",
                    textwrap.dedent(f"""\
                        import json, sys, time
                        from pathlib import Path
                        with open({str(c_f)!r}, "a", encoding="utf-8") as fh:
                            fh.write("exec\\n")
                            fh.flush()
                        print(json.dumps({{"type": "assistant", "session_id": "wb-os-{scenario}", "message": {{"id": "msg-A", "stop_reason": "tool_use", "content": [{{"type": "text", "text": "first long"}}]}}}}), flush=True)
                        print(json.dumps({{"type": "assistant", "partial": True, "mode": "snapshot", "message": {{"id": "msg-B", "stop_reason": None, "content": [{{"type": "text", "text": "O"}}]}}}}), flush=True)
                        print(json.dumps({{"type": "assistant", "partial": True, "mode": "snapshot", "message": {{"id": "msg-B", "stop_reason": None, "content": [{{"type": "text", "text": "OK"}}]}}}}), flush=True)
                        if {scenario!r} == "stop":
                            Path({str(marker)!r}).write_text("ready", encoding="utf-8")
                            time.sleep(5.0)
                        elif {scenario!r} == "drop":
                            sys.exit(0)
                        else:
                            print(json.dumps({{"type": "assistant", "message": {{"id": "msg-B", "stop_reason": "end_turn", "content": [{{"type": "text", "text": "OK"}}]}}}}), flush=True)
                            print(json.dumps({{"type": "result", "subtype": "success", "result": "OK"}}), flush=True)
                    """),
                )
                stop_flag = [False]
                if scenario == "stop":
                    def _stop_wb_os(m=marker, sf=stop_flag):
                        dl = time.monotonic() + 5.0
                        while time.monotonic() < dl and not m.is_file():
                            time.sleep(0.02)
                        time.sleep(0.10)
                        sf[0] = True
                    threading.Thread(target=_stop_wb_os, daemon=True).start()
                with mock.patch.object(CE, "detect_executable", return_value=(str(shim), True)), \
                     mock.patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}):
                    res = CE.run_cli_turn(
                        engine_id="workbuddy",
                        prompt="snapshot oneshot",
                        cwd=self.work,
                        conversation_id=f"conv-wb-os-{scenario}",
                        run_id=f"run-wb-os-{scenario}",
                        should_stop=lambda sf=stop_flag: sf[0],
                        timeout_sec=10.0,
                    )
                self.assertEqual(_read_lines(c_f), ["exec"])
                if scenario == "normal":
                    self.assertTrue(res.get("ok"), res)
                    self.assertEqual(res.get("text"), "OK")
                elif scenario == "stop":
                    self.assertTrue(res.get("stopped"), res)
                    self.assertEqual(res.get("text"), f"first long\n\n{CE._INCOMPLETE_REPLY_MARKER}\nOK")
                else:
                    self.assertFalse(res.get("ok"), res)
                    self.assertTrue(res.get("incomplete"), res)
                    self.assertEqual(res.get("text"), f"first long\n\n{CE._INCOMPLETE_REPLY_MARKER}\nOK")

        # ── D. 快照适配器（WorkBuddy 累计 snapshot）暖池入口：normal / stop / drop / reconnect（0 重复执行）──
        for scenario in ("normal", "stop", "drop", "reconnect"):
            with self.subTest(adapter="workbuddy_snapshot", entry="warm", scenario=scenario):
                c_f = self.counter_dir / f"wb_warm_{scenario}.txt"
                marker = self.tmp / f"mk_wb_warm_{scenario}.flag"
                warm_shim = _make_py_shim(
                    self.tmp,
                    f"wb_warm_{scenario}",
                    textwrap.dedent(f"""\
                        import json, sys, time
                        from pathlib import Path
                        scen = {scenario!r}
                        for raw in sys.stdin:
                            if not raw.strip(): continue
                            with open({str(c_f)!r}, "a", encoding="utf-8") as fh:
                                fh.write("warm\\n")
                                fh.flush()
                            print(json.dumps({{"type": "system", "session_id": "wb-warm-sid-1"}}), flush=True)
                            print(json.dumps({{"type": "assistant", "session_id": "wb-warm-sid-1", "message": {{"id": "msg-A", "stop_reason": "tool_use", "content": [{{"type": "text", "text": "first long"}}]}}}}), flush=True)
                            print(json.dumps({{"type": "assistant", "partial": True, "mode": "snapshot", "message": {{"id": "msg-B", "stop_reason": None, "content": [{{"type": "text", "text": "O"}}]}}}}), flush=True)
                            print(json.dumps({{"type": "assistant", "partial": True, "mode": "snapshot", "message": {{"id": "msg-B", "stop_reason": None, "content": [{{"type": "text", "text": "OK"}}]}}}}), flush=True)
                            if scen == "stop":
                                Path({str(marker)!r}).write_text("ready", encoding="utf-8")
                                time.sleep(5.0)
                                break
                            elif scen == "drop":
                                time.sleep(0.15)
                                break
                            else:
                                if scen == "reconnect":
                                    time.sleep(0.25)
                                print(json.dumps({{"type": "assistant", "message": {{"id": "msg-B", "stop_reason": "end_turn", "content": [{{"type": "text", "text": "OK"}}]}}}}), flush=True)
                                print(json.dumps({{"type": "result", "subtype": "success", "result": "OK"}}), flush=True)
                    """),
                )
                os_shim = _make_oneshot_counter_shim(self.tmp, c_f, f"wb_os_trap_{scenario}", "workbuddy")
                wb_pool = CWP.StreamJsonWarmPool(CWP.WORKBUDDY_WARM_SPEC, ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
                dm = CWP.WarmDispatchManager()
                policy = (
                    {"drop_after_substr_once": '"text": "OK"'}
                    if scenario == "reconnect"
                    else ({"drop_after_substr_once": '"text": "OK"', "attach_404": True} if scenario == "drop" else {})
                )
                srv, port, t_srv, tel = _start_dispatch_http_server(
                    pools={"workbuddy": wb_pool},
                    dispatch_mgr=dm,
                    exe_by_engine={"workbuddy": str(warm_shim)},
                    drop_policy=policy,
                )
                stop_flag = [False]
                if scenario == "stop":
                    def _stop_wb_warm(m=marker, sf=stop_flag):
                        dl = time.monotonic() + 5.0
                        while time.monotonic() < dl and not m.is_file():
                            time.sleep(0.02)
                        time.sleep(0.15)
                        sf[0] = True
                    threading.Thread(target=_stop_wb_warm, daemon=True).start()
                try:
                    with mock.patch.object(CE, "detect_executable", return_value=(str(os_shim), True)):
                        res = CE.run_cli_turn(
                            engine_id="workbuddy",
                            prompt="snapshot warm",
                            cwd=self.work,
                            conversation_id=f"conv-wb-warm-{scenario}",
                            run_id=f"run-wb-warm-{scenario}",
                            mcp_endpoint=f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call",
                            mcp_token="tok-wb-warm",
                            should_stop=lambda sf=stop_flag: sf[0],
                            timeout_sec=10.0,
                        )
                finally:
                    srv.shutdown()
                    srv.server_close()
                    t_srv.join(timeout=2.0)
                    dm.shutdown_all()
                    wb_pool.shutdown_all()
                self.assertEqual(_read_lines(c_f), ["warm"], f"scenario={scenario} 绝不可重复执行或回退 oneshot")
                self.assertEqual((res.get("metrics") or {}).get("mode"), "warm")
                if scenario in {"normal", "reconnect"}:
                    self.assertTrue(res.get("ok"), res)
                    self.assertEqual(res.get("text"), "OK")
                    if scenario == "reconnect":
                        self.assertGreaterEqual(len(tel["warm_attach_reqs"]), 1)
                elif scenario == "stop":
                    self.assertTrue(res.get("stopped"), res)
                    self.assertEqual(res.get("text"), f"first long\n\n{CE._INCOMPLETE_REPLY_MARKER}\nOK")
                else:
                    self.assertFalse(res.get("ok"), res)
                    self.assertTrue(res.get("unverified") or res.get("incomplete"), res)
                    self.assertEqual(res.get("text"), f"first long\n\n{CE._INCOMPLETE_REPLY_MARKER}\nOK")


if __name__ == "__main__":
    unittest.main()
