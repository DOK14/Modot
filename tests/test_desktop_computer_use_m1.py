#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Modot Computer Use M1 端到端自测：
覆盖原生 COM CUIAutomation8、单窗抓图、不静默降级、假死子进程强杀、
双线权限（独立键鼠免借鼠标 vs 主桌面真键鼠申请与本会话允许）、沙箱草稿 1A 边界、
历史滚动剪枝（留最新 1 份 UIA + 近 2 张桌面图）、视觉留证审计与后台单次唤醒。
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import desktop_backend as DB
from loop import desktop_tools as DT
from loop import image_evidence as IE
from loop import permissions as PERM
from loop import tools as TOOLS
from loop import workbench as W
from loop.provider import Msg


class _FakeIsolatedBackend(DB.IsolatedDesktopBackend):
    """模拟自带独立键鼠的隔离后端（如内置浏览器 CDP / VM / WSL 虚拟屏插件）。"""

    name = "fake_isolated_cdp"
    isolated_input = True

    def __init__(self):
        self.actions = []

    def owns_target(self, target_id: str) -> bool:
        return target_id.startswith("iso:")

    def list_targets(self, query: str = "", include_minimized: bool = True):
        return [dict(
            targetId="iso:canvas1",
            kind="isolated_window",
            backend=self.name,
            isolatedInput=True,
            title="H5 Canvas 游戏预览",
            appName="FakeIsolated",
            state="visible",
            elevated=False,
        )]

    def observe(self, target_id: str, **kwargs):
        img = None
        if kwargs.get("capture") in {"window", "region"}:
            # 1x1 合法 PNG
            png = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN/8AAAAASUVORK5CYII="
            )
            img = dict(
                name="iso_snap.png",
                bytes=len(png),
                hash=W.digest(png),
                mime="image/png",
                format="PNG",
                width=1,
                height=1,
                data_url="data:image/png;base64," + base64.b64encode(png).decode("ascii"),
                source=dict(kind="desktop-capture", targetId=target_id, captureMode=kwargs.get("capture")),
            )
        return dict(
            ok=True,
            targetId=target_id,
            snapshotVersion="iso_0001",
            executionBackend=self.name,
            inputIsolation="isolated_session",
            title="H5 Canvas 游戏预览",
            windowState="visible",
            controlCount=2,
            controls=[
                dict(elementId="el_0", role="Canvas", name="游戏画布", patterns=["CanvasCoordinates"], bounds=[0, 0, 400, 240]),
                dict(elementId="el_1", role="Button", name="开始", patterns=["Invoke"], bounds=[10, 250, 80, 30]),
            ],
            **({"image": img} if img else {}),
        )

    def act(self, target_id: str, **kwargs):
        self.actions.append((target_id, kwargs))
        return dict(ok=True, status="completed_by_cdp_input", inputOccupied=False, focusStolenByApp=False)


class _FakeHostBackend(DB.DesktopBackend):
    """用于纯权限/1A 逻辑测试的可控主桌面替身（不碰真实屏幕鼠标）。"""

    name = "fake_host"
    isolated_input = False

    def __init__(self):
        self.calls = []

    def owns_target(self, target_id: str) -> bool:
        return target_id.startswith("fakewin:")

    def act(self, target_id: str, **kwargs):
        self.calls.append((target_id, kwargs))
        if kwargs.get("input_steps"):
            return dict(ok=True, status="completed_by_host_input", inputOccupied=True, completedStepIndex=len(kwargs["input_steps"]))
        return dict(ok=True, status="control_acted", inputOccupied=False, focusStolenByApp=False)


class _DummySession:
    def __init__(self, session_dir: Path, run_id: str, task_id: str = "task_m1"):
        self.dir = session_dir
        self.run_id = run_id
        self.task_input = {"id": task_id}
        self.provider = None
        self.executor_core = None


class DesktopComputerUseM1Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="modot-m1-test-")
        self.data_root = Path(self._tmp.name) / "data"
        self.project_root = Path(self._tmp.name) / "proj"
        self.test_out_dir = Path(self._tmp.name) / "external-test-out"
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.project_root.mkdir(parents=True, exist_ok=True)
        self.test_out_dir.mkdir(parents=True, exist_ok=True)
        self._old_data = os.environ.get("HARNESS_DATA")
        os.environ["HARNESS_DATA"] = str(self.data_root)
        self.sid = "conv_m1_" + str(int(time.time() * 1000))
        self.run_id = "run_m1_01"
        self.session_dir = self.data_root / "runs" / self.sid
        self.session_dir.mkdir(parents=True, exist_ok=True)
        # 在 workbench registry 里登记会话与关联代码目录，供 1A 沙箱路径校验读取
        work_res = dict(id="res_1", kind="code", name="proj", path=str(self.project_root), permission="read", write=True)
        def _register(reg):
            reg["threads"][self.sid] = dict(
                id=self.sid,
                projectless=True,
                resourceIds=["res_1"],
                workResource=work_res,
                resourceSnapshot=dict(resources=[work_res]),
            )
        W.change_registry(_register)
        self.session = _DummySession(self.session_dir, self.run_id)
        self.registry = TOOLS.Registry()
        DT.install(self.session, self.project_root, self.registry)
        self.iso = _FakeIsolatedBackend()
        self.fake_host = _FakeHostBackend()
        DB.register_backend("test_iso", self.iso)
        DB.register_backend("test_fake_host", self.fake_host)
        self._call_tok = TOOLS.set_call(dict(sessionId=self.sid, runId=self.run_id, actionId="act_m1"))

    def tearDown(self):
        TOOLS.reset_call(self._call_tok)
        DB.unregister_backend("test_iso")
        DB.unregister_backend("test_fake_host")
        if self._old_data is None:
            os.environ.pop("HARNESS_DATA", None)
        else:
            os.environ["HARNESS_DATA"] = self._old_data
        self._tmp.cleanup()

    def _set_perm(self, mode: str, sandbox_draft: bool = False):
        cur = PERM.profile(self.sid)
        PERM.change_preset(
            dict(
                mode=mode,
                sandboxDraft=sandbox_draft,
                confirm=(mode == "full"),
                expectedRevision=cur["revision"],
            ),
            session=self.sid,
        )

    def test_release_includes_desktop_runtime(self):
        manifest = json.loads((ROOT / "desktop/release-files.json").read_text(encoding="utf-8"))
        for module in ("desktop_tools", "desktop_backend", "desktop_coop", "desktop_cursor", "desktop_helper", "desktop_ocr"):
            self.assertIn(f"loop/{module}.py", manifest["backend"])
        for asset in ("browser-monitor.cjs", "browser-monitor-preload.cjs", "browser-monitor.html"):
            self.assertIn(asset, manifest["desktop"])
            self.assertTrue((ROOT / "desktop" / asset).is_file())

    def test_browser_action_sends_serializable_payload_from_registry(self):
        self._set_perm("auto")
        bridge = dict(port=8080, token="test")
        with patch.object(DB.browser_backend(), "_bridge_meta", return_value=bridge), \
             patch.object(DB.urllib.request, "urlopen", return_value=io.BytesIO(b'{"ok":true}')) as send:
            result = self.registry.get("desktop_act")(dict(
                target_id="tab:report", action="drag", from_xy=[20, 20], to_xy=[180, 120],
            ))
            self.assertTrue(result["ok"])
            self.assertFalse(result["inputOccupied"])
            body = json.loads(send.call_args.args[0].data)
            self.assertEqual(body["id"], "report")
            self.assertEqual(body["monitorRun"], self.run_id)
            self.assertEqual(body["input_steps"], [{"action": "drag", "from": [20, 20], "to": [180, 120]}])
            stopped = DB.browser_backend().act("tab:report", action="invoke", should_stop=lambda: True)
            self.assertEqual(stopped["status"], "stopped")
            send.assert_called_once()

    def test_slow_browser_observation_is_not_a_connection_failure(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        release = threading.Event()
        received = []

        class DelayedPage(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                release.wait(2)

        backend = DB.browser_backend()
        with HTTPServer(("127.0.0.1", 0), DelayedPage) as server:
            server.timeout = 2
            worker = threading.Thread(target=server.handle_request)
            worker.start()
            try:
                bridge = dict(port=server.server_port, token="test")
                with patch.object(backend, "_bridge_meta", return_value=bridge):
                    result = backend._call("/cdp/observe", {"id": "pending"}, timeout=0.2)
            finally:
                release.set()
                worker.join()
        self.assertEqual(received, ["/cdp/observe"])
        self.assertEqual(result["errorCode"], "browser_observe_timeout")
        self.assertNotIn("连接", result["error"])

    def test_01_two_lane_permissions_and_session_grant(self):
        """验证双线权限：独立键鼠通道在 auto 档直接执行坐标拖拽不弹借鼠标；主桌面真键鼠走人工申请并支持本会话持续允许。"""
        self._set_perm("auto", sandbox_draft=False)
        # 1. 独立键鼠后端（如内置浏览器 CDP / VM 插件）：直接拖拽 Canvas，0 审批弹窗
        r_iso = self.registry.get("desktop_act")(dict(
            target_id="iso:canvas1",
            action="drag",
            from_xy=[20, 20],
            to_xy=[180, 120],
            highlight_label="在内置画布框选",
        ))
        self.assertTrue(r_iso["ok"])
        self.assertTrue(r_iso["isolatedInput"])
        self.assertFalse(r_iso["inputOccupied"])
        self.assertEqual(len(self.iso.actions), 1)

        # 2. 主桌面非侵入 UIA（fakewin 不传 input_steps）：auto 档毫秒放行
        r_uia = self.registry.get("desktop_act")(dict(
            target_id="fakewin:1234",
            action="invoke",
            element_id="el_1",
        ))
        self.assertTrue(r_uia["ok"])
        self.assertFalse(r_uia["inputOccupied"])

        # 3. 主桌面真实键鼠（SendInput 坐标拖拽）：auto 档必须向用户请求授权；批准「本会话允许」后后续步骤免重复弹窗
        result_box = []
        def _call_host_input():
            tok = TOOLS.set_call(dict(sessionId=self.sid, runId=self.run_id, actionId="act_host_1"))
            try:
                result_box.append(self.registry.get("desktop_act")(dict(
                    target_id="fakewin:1234",
                    action="drag",
                    from_xy=[10, 10],
                    to_xy=[100, 100],
                    highlight_label="视觉模型拖拽画布",
                )))
            finally:
                TOOLS.reset_call(tok)

        t = threading.Thread(target=_call_host_input, daemon=True)
        t.start()
        pending = None
        for _ in range(50):
            rows = PERM.listing(session=self.sid)
            pending = next((r for r in rows if r["state"] == "pending" and r["action"].get("kind") == "desktop-host-input"), None)
            if pending:
                break
            time.sleep(0.05)
        self.assertIsNotNone(pending, "主桌面真实键鼠在 auto 档必须弹出 desktop-host-input 授权请求")
        # 用户点「本会话允许」
        code, _ = PERM.route("POST", [pending["id"]], dict(decision="allow_session", fingerprint=pending["fingerprint"]))
        self.assertEqual(code, 200)
        t.join(timeout=3.0)
        self.assertEqual(len(result_box), 1)
        self.assertTrue(result_box[0]["ok"])

        # 紧接着第二次坐标点击（视觉 LLaMA 多步连续跑）：命中本会话白名单，0 阻塞直接通过！
        r_second = self.registry.get("desktop_act")(dict(
            target_id="fakewin:1234",
            input_steps=[{"action": "click_at", "x": 50, "y": 60}, {"action": "type_text", "text": "中文测试"}],
        ))
        self.assertTrue(r_second["ok"])
        self.assertEqual(r_second["completedStepIndex"], 2)

    def test_02_sandbox_draft_1a_boundary(self):
        """验证已拍板的沙箱草稿 1A 规则：测试目录正常放行并诚实告知不可回滚；原位覆写项目文件必须人工确认。"""
        self._set_perm("full", sandbox_draft=True)
        # 1. 写入项目外独立测试目录 -> 放行，并带明确不可回滚说明
        ext_file = str(self.test_out_dir / "季度报表_中文校验.csv")
        r_ext = self.registry.get("desktop_act")(dict(
            target_id="fakewin:1234",
            action="invoke",
            element_id="el_save",
            may_write_disk=True,
            save_destination=ext_file,
        ))
        self.assertTrue(r_ext["ok"])
        self.assertIn("不可由 Modot 回滚", r_ext.get("diskBoundaryNotice", ""))

        # 2. 原位保存回项目真实目录（即便在 full 档！）-> 因开启了 sandboxDraft，仍触发 human_only 1A 确认
        real_proj_file = str(self.project_root / "data.xlsx")
        err_box = []
        def _call_inplace():
            tok = TOOLS.set_call(dict(sessionId=self.sid, runId=self.run_id, actionId="act_inplace"))
            try:
                self.registry.get("desktop_act")(dict(
                    target_id="fakewin:1234",
                    action="invoke",
                    element_id="el_save",
                    may_write_disk=True,
                    save_destination=real_proj_file,
                ))
            except Exception as exc:
                err_box.append(exc)
            finally:
                TOOLS.reset_call(tok)

        t = threading.Thread(target=_call_inplace, daemon=True)
        t.start()
        pending = None
        for _ in range(50):
            rows = PERM.listing(session=self.sid)
            pending = next((r for r in rows if r["state"] == "pending" and r["action"].get("kind") == "desktop-inplace-save"), None)
            if pending:
                break
            time.sleep(0.05)
        self.assertIsNotNone(pending, "沙箱草稿开启时，外部应用原位覆盖项目文件必须弹 1A 确认")
        # 模拟用户拒绝（改另存测试目录）
        PERM.route("POST", [pending["id"]], dict(decision="deny", fingerprint=pending["fingerprint"], note="改存测试目录"))
        t.join(timeout=3.0)
        self.assertEqual(len(err_box), 1)
        self.assertEqual(getattr(err_box[0], "code", ""), "approval_denied")

    def test_03_rolling_history_pruning_and_image_evidence(self):
        """验证历史滚动剪枝：10 份 UIA 观测只留最新 1 份完整树，5 张桌面截图只留最新 2 张，不碰用户/项目图片且不改原历史。"""
        self._set_perm("full", sandbox_draft=False)
        obs = self.registry.get("desktop_observe")(dict(target_id="iso:canvas1", capture="window"))
        self.assertTrue(obs["ok"])
        self.assertTrue(obs.get("desktopObserve"))
        # 验证接入 image_evidence.preserve 与 authorize
        IE.preserve(self.session, obs, "desktop_observe")
        self.assertTrue(obs["imageView"]["retained"])
        IE.authorize(self.sid, obs["imageView"])  # 不抛异常

        msgs = []
        # 1 张用户上传图片 + 1 张项目 read_image 图片（均不得被桌面剪枝误删）
        msgs.append(Msg("user", [{"type": "image_url", "image_url": {"url": "data:image/png;base64,USER"}}],
                        image_action=dict(id="u1", run=self.run_id, attachment=True)))
        msgs.append(Msg("user", [{"type": "image_url", "image_url": {"url": "data:image/png;base64,PROJ"}}],
                        image_action=dict(id="p1", run=self.run_id, source=dict(resourceId="res_1"))))
        # 10 次连续 desktop_observe + 其中 5 次带桌面截图
        for i in range(10):
            payload = dict(
                ok=True, desktopObserve=True, targetId="win:1", snapshotVersion=f"sv_{i:02d}",
                title="SheetLab", windowState="visible", controlCount=100,
                controls=[{"elementId": f"el_{j}", "name": f"cell_{j}"} for j in range(100)],
                _harnessEvidence={"actionId": f"a_{i}", "runId": self.run_id},
            )
            msgs.append(Msg("tool", json.dumps(payload, ensure_ascii=False), tool_call_id=f"c_{i}"))
            if i % 2 == 0:
                msgs.append(Msg("user", [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,D{i}"}}],
                                image_action=dict(id=f"d_{i}", run=self.run_id, source=dict(kind="desktop-capture", targetId="win:1"))))

        origins = {}
        projected = DT.prune_request_messages(msgs, keep_uia=1, keep_images=2, origins=origins)

        # 原 msgs 必须毫发无损（未原地修改）
        self.assertIn('"controls"', msgs[2].content)
        tool_msgs = [json.loads(m.content) for m in projected if m.role == "tool"]
        self.assertEqual(len(tool_msgs), 10)
        for older in tool_msgs[:-1]:
            self.assertTrue(older.get("pruned"))
            self.assertNotIn("controls", older)
        self.assertNotIn("pruned", tool_msgs[-1])
        self.assertEqual(len(tool_msgs[-1]["controls"]), 100)

        img_ids = [m.image_action["id"] for m in projected if getattr(m, "image_action", None)]
        self.assertEqual(img_ids, ["u1", "p1", "d_6", "d_8"])  # 用户图 + 项目图 + 最近 2 张桌面图

    @unittest.skipUnless(os.name == "nt", "Windows exclusive file sharing")
    def test_export_locked_until_release_or_existing_deadline(self):
        import _winapi

        self._set_perm("full")
        path = self.test_out_dir / "导出中.csv"
        content = "编号,名称\n1,中文正常\n".encode()
        path.write_bytes(content)

        def start(timeout_ms):
            return self.registry.get("desktop_wait")(dict(
                target_id="iso:canvas1", until="file_ready", watch_path=str(path),
                timeout_ms=timeout_ms, await_result=True,
            ))["operationId"]

        def terminal(op):
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                pending, facts = DT.awaited_desktop_operations(self.session_dir, "task_m1", [])
                if op in facts:
                    return facts[op]
                self.assertIn(op, pending)
                time.sleep(0.05)
            self.fail(f"桌面等待没有返回终态：{op}")

        # 同一导出文件已有内容，但写入程序还没有关闭它。只有短等待应该超时。
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_WRITE, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            long_wait = start(8000)
            short_wait = start(1200)
            self.assertEqual(terminal(short_wait)["status"], "timeout")
            self.assertIn(long_wait, DT.awaited_desktop_operations(self.session_dir, "task_m1", [])[0])
        finally:
            _winapi.CloseHandle(handle)
        result = terminal(long_wait)
        self.assertEqual(result["status"], "satisfied")
        self.assertEqual(result["observedFacts"]["sha256"], hashlib.sha256(content).hexdigest())
        self.assertEqual(result["observedFacts"]["sizeBytes"], len(content))
        delivered = [Msg("tool", json.dumps(result))]
        pending, facts = DT.awaited_desktop_operations(self.session_dir, "task_m1", delivered)
        self.assertNotIn(long_wait, pending)
        self.assertNotIn(long_wait, facts)

    def test_04_desktop_wait_file_ready_and_user_resume_single_wakeup(self):
        """验证 desktop_wait 文件落盘与一键 user_resumed 后台等待及单次唤醒语义。"""
        self._set_perm("full", sandbox_draft=False)
        target_file = self.test_out_dir / "导出成果_中文.csv"
        w1 = self.registry.get("desktop_wait")(dict(
            target_id="iso:canvas1",
            until="file_ready",
            watch_path=str(target_file),
            timeout_ms=8000,
            await_result=True,
        ))
        self.assertTrue(w1["ok"])
        self.assertTrue(w1["background"])
        op1 = w1["operationId"]

        pending, facts = DT.awaited_desktop_operations(self.session_dir, "task_m1", [])
        self.assertIn(op1, pending)
        self.assertEqual(facts, {})

        # 写入真实中文文件并等待稳定
        target_file.write_text("编号,名称\n1,中文正常\n", encoding="utf-8")
        for _ in range(30):
            pending, facts = DT.awaited_desktop_operations(self.session_dir, "task_m1", [])
            if op1 in facts:
                break
            time.sleep(0.1)
        self.assertIn(op1, facts)
        self.assertEqual(facts[op1]["status"], "satisfied")
        self.assertTrue(facts[op1]["observedFacts"]["fileExists"])

        # 测试 human_step + /api/v2/desktop/resume 一键交回唤醒（不用手打「继续」）
        h_wait = self.registry.get("desktop_request_input")(dict(
            target_id="iso:canvas1",
            reason="请手动框选自绘画布",
            mode="human_step",
            resume_hint="框完点继续",
        ))
        self.assertEqual(h_wait["status"], "user_taking_over")
        op2 = h_wait["operationId"]
        code, r_body = DT.route("POST", ["resume"], {}, dict(conversationId=self.sid, operationId=op2, note="我框选好了"))
        self.assertEqual(code, 200)
        self.assertEqual(r_body["status"], "resumed")
        pending2, facts2 = DT.awaited_desktop_operations(self.session_dir, "task_m1", [])
        self.assertNotIn(op2, pending2)
        self.assertEqual(facts2[op2]["status"], "satisfied")
        self.assertEqual(facts2[op2]["observedFacts"]["resumedBy"], "user_button")

    @unittest.skipUnless(sys.platform == "win32", "Windows-only native COM CUIAutomation8 integration test")
    def test_05_real_windows_com_uia_and_hung_subprocess_kill(self):
        """真机测试：独立子进程原生 COM CUIAutomation8 观测、单窗抓图、标准按钮语义点击、中文填值与回读、假死 <200ms 强杀。"""
        # 用纯标准库 ctypes CreateWindowExW 启一个原生 Win32 窗口（零第三方/tkinter 依赖，适配任意嵌入式 Python）
        app_script = Path(self._tmp.name) / "win32_test_app.py"
        ready_file = Path(self._tmp.name) / "win32_ready.txt"
        app_script.write_text(
            "import ctypes, ctypes.wintypes as wt, time\n"
            "from pathlib import Path\n"
            "u = ctypes.windll.user32\n"
            "k = ctypes.windll.kernel32\n"
            "WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)\n"
            "u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]\n"
            "u.DefWindowProcW.restype = ctypes.c_ssize_t\n"
            "u.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]\n"
            "u.CreateWindowExW.restype = wt.HWND\n"
            "u.RegisterClassW.argtypes = [ctypes.c_void_p]\n"
            "u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]\n"
            "u.UpdateWindow.argtypes = [wt.HWND]\n"
            "u.SetWindowTextW.argtypes = [wt.HWND, wt.LPCWSTR]\n"
            "k.GetModuleHandleW.argtypes = [wt.LPCWSTR]\n"
            "k.GetModuleHandleW.restype = wt.HMODULE\n"
            "class WNDCLASSW(ctypes.Structure):\n"
            "    _fields_ = [('style', wt.UINT), ('lpfnWndProc', WNDPROC), ('cbClsExtra', ctypes.c_int),\n"
            "                ('cbWndExtra', ctypes.c_int), ('hInstance', wt.HINSTANCE), ('hIcon', wt.HICON),\n"
            "                ('hCursor', wt.HANDLE), ('hbrBackground', wt.HBRUSH), ('lpszMenuName', wt.LPCWSTR),\n"
            "                ('lpszClassName', wt.LPCWSTR)]\n"
            "cnt = [0]\n"
            "lbl_hwnd = [0]\n"
            "def wndproc(hwnd, msg, wp, lp):\n"
            "    if msg == 0x0111:  # WM_COMMAND\n"
            "        cid = wp & 0xFFFF\n"
            "        if cid == 101:\n"
            "            cnt[0] += 1\n"
            "            u.SetWindowTextW(lbl_hwnd[0], f'STATUS={cnt[0]}')\n"
            "        elif cid == 102:\n"
            "            u.SetWindowTextW(lbl_hwnd[0], 'HANGING')\n"
            "            time.sleep(3.5)\n"
            "            u.SetWindowTextW(lbl_hwnd[0], 'THAWED')\n"
            "        elif cid == 103 and wp >> 16 == 0x0100:  # EN_SETFOCUS，即使随后恢复也会留下记录\n"
            "            u.SetWindowTextW(focus_label, 'EDIT_FOCUSED')\n"
            "    elif msg == 0x0002:\n"
            "        u.PostQuitMessage(0)\n"
            "    return u.DefWindowProcW(hwnd, msg, wp, lp)\n"
            "proc = WNDPROC(wndproc)\n"
            "hinst = k.GetModuleHandleW(None)\n"
            "cls_name = 'ModotM1Win32Test'\n"
            "wc = WNDCLASSW(0, proc, 0, 0, hinst, 0, 0, 5, None, cls_name)\n"
            "u.RegisterClassW(ctypes.byref(wc))\n"
            "hwnd = u.CreateWindowExW(0, cls_name, '未命名测试窗* - M1', 0x10CF0000, 60, 60, 480, 320, 0, 0, hinst, 0)\n"
            "lbl_hwnd[0] = u.CreateWindowExW(0, 'STATIC', 'STATUS=0', 0x50000000, 20, 20, 260, 28, hwnd, 100, hinst, 0)\n"
            "u.CreateWindowExW(0, 'BUTTON', '点击测试', 0x50000000, 20, 60, 120, 32, hwnd, 101, hinst, 0)\n"
            "u.CreateWindowExW(0, 'BUTTON', '触发假死', 0x50000000, 160, 60, 120, 32, hwnd, 102, hinst, 0)\n"
            "focus_label = u.CreateWindowExW(0, 'STATIC', 'NO_EDIT_FOCUS', 0x50000000, 280, 20, 160, 28, hwnd, 105, hinst, 0)\n"
            "u.CreateWindowExW(0x200, 'EDIT', '只读', 0x50800880, 20, 110, 90, 28, hwnd, 106, hinst, 0)\n"
            "u.CreateWindowExW(0x200, 'EDIT', '禁用', 0x58800080, 120, 110, 90, 28, hwnd, 107, hinst, 0)\n"
            "u.CreateWindowExW(0x200, 'EDIT', '', 0x50800080, 220, 110, 220, 28, hwnd, 103, hinst, 0)\n"
            "u.CreateWindowExW(0, 'STATIC', '自定义画布占位', 0x50800000, 20, 155, 320, 90, hwnd, 104, hinst, 0)\n"
            "u.ShowWindow(hwnd, 4)\n"
            "u.UpdateWindow(hwnd)\n"
            f"Path({str(ready_file)!r}).write_text(str(int(hwnd)), encoding='utf-8')\n"
            "msg = wt.MSG()\n"
            "while u.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:\n"
            "    u.TranslateMessage(ctypes.byref(msg))\n"
            "    u.DispatchMessageW(ctypes.byref(msg))\n",
            encoding="utf-8",
        )
        proc = subprocess.Popen([sys.executable, str(app_script)], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        backend = DB.HostDesktopBackend(python_exe=sys.executable)
        try:
            hwnd = 0
            for _ in range(60):
                if ready_file.is_file():
                    hwnd = int(ready_file.read_text(encoding="utf-8").strip())
                    break
                time.sleep(0.1)
            self.assertGreater(hwnd, 0, "Win32 测试窗口未启动")
            tid = f"win:{hwnd:x}"

            # 1. 窗口枚举 + hasUnsavedHint 识别
            listed = backend.list_targets(query="M1")
            hit = next((w for w in listed if w["targetId"] == tid), None)
            self.assertIsNotNone(hit)
            self.assertTrue(hit["hasUnsavedHint"])
            self.assertFalse(hit["isolatedInput"])

            # 2. 原生 COM UIA 观测 + 单窗 PNG 抓取 + 局部裁剪
            obs = backend.observe(tid, capture="window")
            self.assertTrue(obs["ok"])
            self.assertGreater(obs["controlCount"], 3)
            self.assertIn("image", obs)
            self.assertGreater(obs["image"]["bytes"], 100)
            self.assertEqual(obs["image"]["source"]["kind"], "desktop-capture")

            crop_obs = backend.observe(tid, capture="region", crop_bounds=[10, 10, 180, 90])
            self.assertTrue(crop_obs["ok"])
            self.assertEqual(crop_obs["image"]["width"], 180)
            self.assertEqual(crop_obs["image"]["height"], 90)

            # 3. 按钮仍走 Invoke。后台填第三个 Edit，不得激活它或覆盖旁边的只读、禁用输入框。
            btn = next((c for c in obs["controls"] if c["name"] == "点击测试"), None)
            edits = {c["aid"]: c for c in obs["controls"] if c["role"] == "Edit"}
            edit = edits["103"]
            canvas = next((c for c in obs["controls"] if c["name"] == "自定义画布占位"), None)
            self.assertIsNotNone(btn)
            self.assertIsNotNone(canvas)

            r_btn = backend.act(tid, action="invoke", snapshot_version=obs["snapshotVersion"], element_id=btn["elementId"])
            self.assertTrue(r_btn["ok"])
            self.assertFalse(r_btn["inputOccupied"])

            r_edit = backend.act(tid, action="set_value", snapshot_version=obs["snapshotVersion"], element_id=edit["elementId"], value="季度报表_中文校验.xlsx")
            self.assertTrue(r_edit["ok"])
            self.assertEqual(r_edit.get("verifiedValue"), "季度报表_中文校验.xlsx")
            self.assertTrue(r_edit.get("valueMatched"))
            self.assertFalse(r_edit["focusStolenByApp"])
            self.assertFalse(r_edit["inputOccupied"])
            for aid in ("106", "107"):
                rejected = backend.act(tid, action="set_value", snapshot_version=obs["snapshotVersion"],
                                       element_id=edits[aid]["elementId"], value="不应写入")
                self.assertFalse(rejected["ok"], rejected)

            r_canvas = backend.act(tid, action="invoke", snapshot_version=obs["snapshotVersion"], element_id=canvas["elementId"])
            self.assertFalse(r_canvas["ok"])
            self.assertEqual(r_canvas["errorCode"], "control_not_actionable")
            self.assertFalse(r_canvas["inputOccupied"])

            # 复读确认按钮真实把 STATUS=0 改成 STATUS=1
            obs2 = backend.observe(tid, capture="none")
            self.assertTrue(any(c["name"] == "STATUS=1" for c in obs2["controls"]))
            self.assertIn("NO_EDIT_FOCUS", [c["name"] for c in obs2["controls"]])
            self.assertEqual({c["aid"]: c.get("value") for c in obs2["controls"] if c["role"] == "Edit"},
                             {"103": "季度报表_中文校验.xlsx", "106": "只读", "107": "禁用"})

            # 4. 验证收到停止信号时独立子进程可快速中断（不拖死主线程）
            stop_flag = threading.Event()
            stop_flag.set()
            t0 = time.monotonic()
            cancelled = backend.observe(tid, capture="none", should_stop=stop_flag.is_set)
            cancel_ms = (time.monotonic() - t0) * 1000
            self.assertFalse(cancelled["ok"])
            self.assertEqual(cancelled["errorCode"], "cancelled")
            self.assertLess(cancel_ms, 500)
        finally:
            backend.close()
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass

    def test_06_desktop_routes_event_meta_and_reconcile(self):
        """验证 M2 后端补齐项：GET /waits 查询参数、POST /stop 手动中止、event_meta 结构化提取、以及终态 action 幂等回写。"""
        self._set_perm("full", sandbox_draft=False)
        tok = TOOLS.set_call(dict(sessionId=self.sid, runId=self.run_id, actionId="act_wait_stop"))
        try:
            h_wait = self.registry.get("desktop_request_input")(dict(
                target_id="iso:canvas1",
                reason="请手动在画布上拖拽选区",
                mode="human_step",
                resume_hint="拖完点一键继续",
            ))
        finally:
            TOOLS.reset_call(tok)
        op_id = h_wait["operationId"]

        # 1. GET /api/v2/desktop/waits?conversationId=... 能正确读到 reason / resumeHint
        code, listed = DT.route("GET", ["waits"], {"conversationId": [self.sid]}, {})
        self.assertEqual(code, 200)
        hit = next((w for w in listed["waits"] if w["id"] == op_id), None)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["state"], "running")
        self.assertEqual(hit["reason"], "请手动在画布上拖拽选区")
        self.assertEqual(hit["resumeHint"], "拖完点一键继续")

        # 2. POST /api/v2/desktop/stop 能中止等待并进入终态
        code, stopped = DT.route("POST", ["stop"], {}, dict(conversationId=self.sid, operationId=op_id))
        self.assertEqual(code, 200)
        self.assertIn(op_id, stopped["stoppedIds"])

        # 3. reconcile_completed_waits 幂等回写 action 终态事件（第二次调用不重复写）
        recorded = []
        ids1 = DT.reconcile_completed_waits(self.session_dir, lambda act, **kw: recorded.append((act, kw)), turn=3)
        self.assertIn(op_id, ids1)
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0][0], "action")
        self.assertEqual(recorded[0][1]["action_id"], "act_wait_stop")
        self.assertEqual(recorded[0][1]["checkState"], "cancelled")
        self.assertTrue(recorded[0][1]["backgroundProcess"])
        self.assertFalse(recorded[0][1]["backgroundPending"])
        ids2 = DT.reconcile_completed_waits(self.session_dir, lambda act, **kw: recorded.append((act, kw)), turn=4)
        self.assertEqual(ids2, [])

        # 4. event_meta 脱敏与同名目标消歧提取（不含 base64 截图本体）
        # 仅按明确非空 query 检索命中同名目标时暴露 ambiguousTargets；空 query 全局盘点不误弹消歧卡
        dup_list_res = dict(
            ok=True,
            targetCount=2,
            targets=[
                dict(targetId="win:a1", title="季度报表 - 编辑器", app="sheet.exe", pid=101, backend="host_desktop", isolatedInput=False, unsaved=True, ambiguityGroup="dup_sheet"),
                dict(targetId="win:a2", title="季度报表 - 编辑器", app="sheet.exe", pid=202, backend="host_desktop", isolatedInput=False, unsaved=False, ambiguityGroup="dup_sheet"),
            ],
        )
        m_list_empty = DT.event_meta("desktop_list_targets", {}, dup_list_res)
        self.assertNotIn("ambiguousTargets", m_list_empty)
        m_list = DT.event_meta("desktop_list_targets", {"query": "季度报表"}, dup_list_res)
        self.assertEqual(len(m_list["ambiguousTargets"]), 2)
        m_obs = DT.event_meta("desktop_observe", dict(target_id="win:a1", capture="region"), dict(
            ok=True, targetId="win:a1", title="季度报表", controlCount=12, captureMode="region",
            image=dict(data_url="data:image/png;base64,SECRET_BASE64", width=320, height=180),
        ))
        self.assertTrue(m_obs["imageSent"])
        self.assertEqual(m_obs["imageWidth"], 320)
        self.assertNotIn("data_url", str(m_obs))

    def test_action_label_is_not_a_verified_result(self):
        click = DT.event_meta("desktop_act", dict(action="invoke", highlight_label="打开设置"),
                              dict(ok=True, status="control_acted"))
        self.assertEqual(click["highlightLabel"], "打开设置")
        self.assertNotIn("valueMatched", click)
        for matched in (True, False):
            fill = DT.event_meta("desktop_act", dict(action="set_value", value="original text"),
                                 dict(ok=matched, valueMatched=matched, verifiedValue="read back"))
            self.assertIs(fill["valueMatched"], matched)
            self.assertNotIn("value", fill)
            self.assertNotIn("verifiedValue", fill)

    def test_07_executor_core_desktop_instruction_and_group(self):
        """验证主核心系统指令包含 desktop 工具组触发指引，且 use_tool_group(desktop) 返回可用后端摘要。"""
        from loop.executor_core import ExecutorCore
        from loop.session import Session
        from loop.tools import Registry
        real_session = Session(self.session_dir)
        core = ExecutorCore(real_session, self.project_root, stop=lambda: False)
        reg = Registry()
        core.install(reg)
        self.assertIn("desktop", getattr(core, "budget_groups", {}))
        instr = core.instruction()
        self.assertIn('use_tool_group(group="desktop")', instr)
        chosen = reg.get("use_tool_group")(dict(group="desktop"))
        self.assertTrue(chosen["ok"])
        self.assertEqual(chosen["group"], "desktop")
        self.assertIn("desktop_list_targets", chosen.get("guide", ""))
        self.assertIn("desktop_list_targets", core.instruction())
        self.assertIn("desktop_act", chosen["tools"])
        self.assertIn("desktop_open_page", chosen["tools"])
        self.assertTrue(any(b["name"] == self.iso.name and b["isolatedInput"] for b in chosen["backends"]))

    def test_08_list_targets_capabilities_and_builtin_status(self):
        """验证目标列表区分未开标签(empty)与桥接不可用(bridge_unavailable)，并清晰拆出三项能力字段。"""
        self._set_perm("auto")
        with patch.object(DB.browser_backend(), "available", return_value=True), \
             patch.object(
                DB.browser_backend(),
                "list_targets_with_status",
                return_value=([], dict(status="empty", tabCount=0)),
             ), patch.object(
                DB.host_backend(),
                "list_targets_with_status",
                return_value=([dict(
                    targetId="win:1234",
                    kind="window",
                    backend="host_desktop",
                    canObserve=True,
                    canUiaControl=True,
                    isolatedInput=False,
                    isExternalBrowser=True,
                    title="Gmail - Google Chrome",
                    appName="chrome.exe",
                    state="visible_background",
                )], dict(status="ready", totalWindowCount=1)),
             ):
            r_empty = self.registry.get("desktop_list_targets")(dict())
            self.assertTrue(r_empty["ok"])
            self.assertEqual(r_empty["builtinBrowserStatus"], "empty")
            self.assertTrue(r_empty["canOpenBuiltinPage"])
            chrome_row = next(t for t in r_empty["targets"] if t["targetId"] == "win:1234")
            self.assertTrue(chrome_row["canObserve"])
            self.assertTrue(chrome_row["canUiaControl"])
            self.assertFalse(chrome_row["isolatedInput"])

        with patch.object(DB.browser_backend(), "available", return_value=True), \
             patch.object(
                DB.browser_backend(),
                "list_targets_with_status",
                return_value=([], dict(status="bridge_unavailable", error="内置浏览器桥接未响应")),
             ), patch.object(DB.host_backend(), "list_targets_with_status", return_value=([], dict(status="ready", totalWindowCount=0))):
            r_err = self.registry.get("desktop_list_targets")(dict())
            self.assertEqual(r_err["builtinBrowserStatus"], "bridge_unavailable")
            self.assertFalse(r_err["canOpenBuiltinPage"])
            self.assertIn("内置浏览器桥接未响应", r_err["builtinBrowserError"])

    def test_09_desktop_open_page_and_load_failed_honesty(self):
        """验证从 0 标签直接 desktop_open_page、tab:new 兼容兜底，以及加载失败诚实返回 ok=False/loadFailed=True。"""
        self._set_perm("auto")
        with patch.object(DB.browser_backend(), "available", return_value=True), \
             patch.object(
                DB.browser_backend(),
                "open_page",
                return_value=dict(
                    ok=True,
                    targetId="tab:t9",
                    tabId="t9",
                    url="http://127.0.0.1:9999/inbox",
                    title="收件箱",
                    loadFailed=False,
                    status="navigated",
                    isolatedInput=True,
                    inputOccupied=False,
                ),
             ) as mock_open:
            r1 = self.registry.get("desktop_open_page")(dict(url="http://127.0.0.1:9999/inbox", highlight_label="打开收件箱"))
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["targetId"], "tab:t9")
            self.assertFalse(r1["loadFailed"])
            r2 = self.registry.get("desktop_act")(dict(target_id="tab:new", action="navigate", value="http://127.0.0.1:9999/inbox"))
            self.assertTrue(r2["ok"])
            self.assertEqual(mock_open.call_count, 2)

        with patch.object(DB.browser_backend(), "available", return_value=True), \
             patch.object(
                DB.browser_backend(),
                "open_page",
                return_value=dict(
                    ok=False,
                    targetId="tab:t10",
                    url="http://127.0.0.1:1/down",
                    loadFailed=True,
                    errorCode="navigation_failed",
                    error="ERR_CONNECTION_REFUSED",
                    isolatedInput=True,
                    inputOccupied=False,
                ),
             ):
            r_fail = self.registry.get("desktop_open_page")(dict(url="http://127.0.0.1:1/down"))
            self.assertFalse(r_fail["ok"])
            self.assertTrue(r_fail["loadFailed"])
            self.assertEqual(r_fail["errorCode"], "navigation_failed")

    def test_10_page_text_pruning_and_focus_preview_routes(self):
        """验证旧 pageText/contentText 滚动剪枝，以及模拟焦点状态、局部预览图接口与清除。"""
        msgs = [
            Msg(role="tool", tool_call_id="o1", content=json.dumps(dict(
                ok=True, desktopObserve=True, targetId="tab:1", snapshotVersion="b_1",
                controls=[dict(elementId="b0", name="Old")],
                pageText="A" * 2000, contentText="B" * 2000,
            ))),
            Msg(role="tool", tool_call_id="o2", content=json.dumps(dict(
                ok=True, desktopObserve=True, targetId="tab:1", snapshotVersion="b_2",
                controls=[dict(elementId="b0", name="Latest")],
                pageText="LATEST_VISIBLE_TEXT",
            ))),
        ]
        pruned = DT.prune_request_messages(msgs)
        older = json.loads(pruned[0].content)
        latest = json.loads(pruned[1].content)
        self.assertTrue(older.get("pruned"))
        self.assertTrue(older.get("pageTextPruned"))
        self.assertTrue(older.get("contentTextPruned"))
        self.assertNotIn("pageText", older)
        self.assertNotIn("contentText", older)
        self.assertEqual(latest.get("pageText"), "LATEST_VISIBLE_TEXT")

        png_1x1 = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN/8AAAAASUVORK5CYII="
        DT._update_focus(
            self.session_dir,
            None,
            "win:abcd",
            stage="acted",
            label="点击 导出按钮",
            title="测试窗口",
            element_bounds=[10, 20, 100, 30],
            target_bounds=[0, 0, 400, 300],
            window_state="visible_background",
            image_data_url=png_1x1,
        )
        code, payload = DT.route("GET", ["waits"], query={"conversationId": self.sid})
        self.assertEqual(code, 200)
        self.assertTrue(payload["focus"]["active"])
        self.assertEqual(payload["focus"]["overlayVisibility"], "occluded")
        self.assertTrue(payload["focus"]["hasPreview"])

        pcode, pdata = DT.route("GET", ["preview"], query={"conversationId": self.sid})
        self.assertEqual(pcode, 200)
        self.assertTrue(pdata["ok"])
        self.assertTrue(str(pdata["dataUrl"]).startswith("data:image/png;base64,"))

        DT.clear_focus(self.session_dir)
        code2, payload2 = DT.route("GET", ["waits"], query={"conversationId": self.sid})
        self.assertEqual(code2, 200)
        self.assertFalse(payload2["focus"]["active"])
        self.assertEqual(payload2["focus"]["overlayVisibility"], "cleared")

    def test_11_resume_wait_only_resumes_human_step(self):
        """验证 POST /api/v2/desktop/resume 仅唤醒 until=user_resumed 的人工交接，绝不误触发 file_ready 等待。"""
        self._set_perm("auto")
        missing_file = str(self.test_out_dir / "never_created_export.csv")
        w_file = self.registry.get("desktop_wait")(dict(
            target_id="iso:canvas1",
            until="file_ready",
            watch_path=missing_file,
            timeout_ms=60000,
            await_result=True,
        ))
        self.assertTrue(w_file["ok"])
        op_file = w_file["operationId"]
        try:
            # 缺 operationId 时调用 resume：仅有 file_ready 等待，必须拒绝 404，绝不能把导出等待误判为 satisfied！
            with self.assertRaises(W.Problem) as ctx:
                DT.route("POST", ["resume"], {}, dict(conversationId=self.sid))
            self.assertEqual(ctx.exception.status, 404)
            # 即使显式传入 file_ready 的 operationId，也不应被人工交回接口误标为 satisfied
            with self.assertRaises(W.Problem) as ctx2:
                DT.route("POST", ["resume"], {}, dict(conversationId=self.sid, operationId=op_file))
            self.assertEqual(ctx2.exception.status, 404)
            rec = DT._load_wait(self.session_dir, op_file)
            self.assertEqual(rec["state"], "running")
        finally:
            DT.route("POST", ["stop"], {}, dict(conversationId=self.sid, operationId=op_file))


@unittest.skipUnless(sys.platform == "win32", "Windows keyboard input")
class DesktopKeyboardTargetTests(unittest.TestCase):
    """模拟 A、B 两个前台窗口，用 SendInput 替身记录键盘事件，不触碰实际桌面。"""

    target = 101
    other = 202

    def setUp(self):
        from loop import desktop_helper as helper

        self.user = self.enterContext(patch.object(helper, "_user32"))
        self.enterContext(patch.object(helper, "_is_process_elevated", return_value=False))
        self.user.IsWindow.return_value = True
        self.user.GetForegroundWindow.return_value = self.target
        self.user.GetAsyncKeyState.return_value = 0
        self.user.SendInput.side_effect = self.send_input
        self.events = []
        self.switch_after_down = False
        # 键盘路径无需创建 UIA 对象，也不应改变测试进程的 DPI 设置。
        self.engine = helper.DesktopHelperEngine.__new__(helper.DesktopHelperEngine)
        self.engine._self_elevated = False

    def send_input(self, count, inputs, size):
        import ctypes
        from loop import desktop_helper as helper

        batch = ctypes.cast(inputs, ctypes.POINTER(helper.INPUT))
        for i in range(count):
            key = batch[i].u.ki
            up = bool(key.dwFlags & helper.KEYEVENTF_KEYUP)
            self.events.append((key.wScan or key.wVk, up))
            if self.switch_after_down and not up:
                self.user.GetForegroundWindow.return_value = self.other
        return count

    def act(self, *steps):
        result = self.engine.act_input(
            hwnd=self.target, steps=list(steps), relative_to_window=False, enable_physical_brake=False,
        )
        self.user.SetForegroundWindow.assert_not_called()
        self.user.SetFocus.assert_not_called()
        return result

    def assert_stopped(self, result, status):
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["status"], status)
        self.assertEqual(result["completedStepIndex"], 0)

    def test_focused_window_receives_text_and_shortcut(self):
        result = self.act(dict(action="type_text", text="中"), dict(action="keypress", key="ctrl+k"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["completedStepIndex"], 2)
        self.assertEqual(self.events, [(ord("中"), False), (ord("中"), True), (17, False),
                                       (ord("K"), False), (ord("K"), True), (17, True)])

    def test_background_target_gets_no_keystrokes(self):
        self.user.GetForegroundWindow.return_value = self.other
        for step in [dict(action="type_text", text="8"), dict(action="keypress", key="enter")]:
            with self.subTest(step=step):
                result = self.act(step)
                self.assert_stopped(result, "target_not_focused")
                self.user.SendInput.assert_not_called()

    def test_focus_switch_stops_text_before_next_character(self):
        self.switch_after_down = True
        result = self.act(dict(action="type_text", text="78"), dict(action="keypress", key="enter"))
        self.assert_stopped(result, "target_focus_lost")
        self.assertEqual(self.events, [(ord("7"), False), (ord("7"), True)])

    def test_focus_switch_releases_modifier_without_finishing_shortcut(self):
        self.switch_after_down = True
        result = self.act(dict(action="keypress", key="ctrl+k"))
        self.assert_stopped(result, "target_focus_lost")
        self.assertEqual(self.events, [(17, False), (17, True)])

    def test_windows_rejecting_input_is_not_success(self):
        self.user.SendInput.side_effect = None
        self.user.SendInput.return_value = 0
        for step in [dict(action="type_text", text="7"), dict(action="keypress", key="enter")]:
            with self.subTest(step=step):
                self.assert_stopped(self.act(step), "input_failed")


@unittest.skipUnless(sys.platform == "win32", "Windows input handoff")
class DesktopReclaimTests(unittest.TestCase):
    """把 Windows 回送的事件交给助手的实际回调，不操作测试者的桌面。"""

    def setUp(self):
        import ctypes
        from loop import desktop_helper as h

        self.engine = h.DesktopHelperEngine.__new__(h.DesktopHelperEngine)
        self.engine._self_elevated = False
        self.enterContext(patch.object(h, "_is_process_elevated", return_value=False))
        user = self.enterContext(patch.object(h, "_user32"))
        user.GetAsyncKeyState.return_value = 0
        user.GetForegroundWindow.return_value = 101
        user.GetSystemMetrics.return_value = 1200
        user.CallNextHookEx.return_value = 0
        user.GetMessageW.return_value = 0
        self.hooks = {}
        self.sent = []
        self.interrupt = None

        def register(kind, callback, module, tid):
            self.hooks[kind] = callback
            return kind

        def send(count, inputs, size):
            for packet in ctypes.cast(inputs, ctypes.POINTER(h.INPUT))[:count]:
                if packet.type == h.INPUT_MOUSE:
                    data = packet.u.mi
                    self.event("move", data.dwExtraInfo)
                else:
                    data = packet.u.ki
                    self.event("key", data.dwExtraInfo, up=bool(data.dwFlags & h.KEYEVENTF_KEYUP))
                self.sent.append(data.dwExtraInfo)
                if len(self.sent) == 1 and self.interrupt:
                    self.event(self.interrupt, 0)
            return count

        user.SetWindowsHookExW.side_effect = register
        user.SendInput.side_effect = send

    def event(self, kind, tag, up=False):
        import ctypes
        from loop import desktop_helper as h

        # 实机上用户输入和助手自己的回送都可能带 Windows 注入标记。
        if kind == "move":
            data = h.MSLLHOOKSTRUCT()
            data.flags, data.dwExtraInfo = 1, tag
            self.hooks[h.WH_MOUSE_LL](0, h.WM_MOUSEMOVE, ctypes.addressof(data))
        else:
            data = h.KBDLLHOOKSTRUCT()
            data.flags, data.dwExtraInfo = 0x10, tag
            data.vkCode = 0x1B if kind == "esc" else 0x41
            self.hooks[h.WH_KEYBOARD_LL](0, 0x101 if up else h.WM_KEYDOWN, ctypes.addressof(data))

    def run_steps(self):
        return self.engine.act_input(hwnd=101, relative_to_window=False, steps=[
            dict(action="move", x=40, y=30), dict(action="type_text", text="中"), dict(action="keypress", key="esc")
        ])

    def test_ignore_only_the_helpers_own_events(self):
        result = self.run_steps()
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(self.sent), 5)
        self.assertTrue(all(self.sent))
        self.assertEqual(len(set(self.sent)), 1)

    def check_reclaim(self, event, reason):
        self.interrupt = event
        result = self.run_steps()
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["reclaimedByUser"])
        self.assertEqual(result["status"], "reclaimed_by_user")
        self.assertEqual(result["errorCode"], result["status"])
        self.assertEqual(result["reason"], reason)
        self.assertFalse(result["inputOccupied"])
        self.assertLess(result["completedStepIndex"], result["totalSteps"])
        self.assertEqual(len(self.sent), 1)

    def test_first_external_motion_interrupts(self):
        self.check_reclaim("move", "physical_mouse_move")

    def test_external_escape_interrupts(self):
        self.check_reclaim("esc", "physical_key_esc")


if __name__ == "__main__":
    unittest.main(verbosity=2)
