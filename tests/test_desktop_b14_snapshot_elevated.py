#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Batch 14 Computer Use 回归测试（M0-9 / M1-1 / M1-2）：
1. M0-9：`observe_after="diff"` 差分裁剪图携带 `source={"kind": "desktop-capture", ...}`，
   进入 `image_evidence.model_message` 后可被 `prune_request_messages` 正常裁剪（多轮差分最多保留 2 张桌面图）。
2. M1-1：快照版本格式 `sv_<boot_rand>_<hwnd>_<n>`；缺失/淘汰/跨进程重启/错窗/错快照的 `element_id`
   统一返回 `stale_snapshot`（绝不静默回落到最新快照）；`get_window_rect` 轻量探测不遍历 UIA、不写快照缓存。
3. M1-2：UAC 提权助手绑定轮次生命周期（`loop.run` `finally:` 与 `clear_focus` 幂等快速关闭）、
   进行中的提权 RPC 可被 `should_stop` 在 1 秒内打断、提权路由严格限定于提权目标窗口。
"""
from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import desktop_backend as DB
from loop import desktop_helper as DH
from loop import desktop_tools as DT
from loop import image_evidence as IE
from loop import loop as LOOP
from loop import permissions as PERM
from loop import tools as TOOLS
from loop.provider import Msg, Reply


def _make_png_data_url(
    width: int,
    height: int,
    bg: tuple[int, int, int],
    rect: tuple[int, int, int, int, tuple[int, int, int]] | None = None,
) -> str:
    im = Image.new("RGB", (width, height), bg)
    if rect is not None:
        x0, y0, x1, y1, col = rect
        ImageDraw.Draw(im).rectangle([x0, y0, x1, y1], fill=col)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


class _DummySession:
    def __init__(self, session_dir: Path, run_id: str = "run_b14_1") -> None:
        self.dir = session_dir
        self.run_id = run_id
        self.task_input = {"id": "task_b14"}
        self.provider = None
        self.executor_core = None


class TestM09DiffCropImagePruning(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="modot-b14-m09-")
        self.sdir = Path(self._tmp.name) / "runs" / "conv_b14_m09"
        self.sdir.mkdir(parents=True, exist_ok=True)
        self.session = _DummySession(self.sdir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_diff_crop_image_carries_desktop_capture_source_and_prunes_to_max_two(self) -> None:
        base_img = _make_png_data_url(800, 600, (20, 24, 28))
        frames: list[str] = []
        for idx in range(5):
            y0 = 80 + idx * 80
            frames.append(base_img)
            frames.append(_make_png_data_url(800, 600, (20, 24, 28), rect=(420, y0, 560, y0 + 50, (230, 80, 40))))

        class _DiffHostBackend:
            name = "host_desktop"
            isolated_input = False

            def __init__(self) -> None:
                self._i = 0

            def available(self) -> bool:
                return True

            def owns_target(self, target_id: str) -> bool:
                return target_id.startswith("win:")

            def get_window_rect(self, target_id: str, **_kw) -> dict:
                return {"ok": True, "rect": [0, 0, 800, 600], "width": 800, "height": 600}

            def capture_monitor_frame(self, target_id: str, *, max_width: int = 1280) -> dict:
                url = frames[min(self._i, len(frames) - 1)]
                self._i += 1
                return {"ok": True, "dataUrl": url, "width": 800, "height": 600}

            def act(self, target_id: str, **_kw) -> dict:
                return {"ok": True, "status": "acted", "title": "TargetApp", "windowBounds": {"x": 0, "y": 0, "w": 800, "h": 600}}

            def focus(self, target_id: str, payload: dict) -> dict:
                return {"ok": True, "overlayVisibility": "visible"}

        fake = _DiffHostBackend()
        reg = TOOLS.Registry()
        DT.install(self.session, Path(self._tmp.name), reg)

        msgs: list[Msg] = [
            Msg(
                "user",
                [{"type": "image_url", "image_url": {"url": "data:image/png;base64,USER"}}],
                image_action={"id": "user_upload", "run": "run_b14_1", "attachment": True},
            ),
            Msg(
                "user",
                [{"type": "image_url", "image_url": {"url": "data:image/png;base64,PROJ"}}],
                image_action={"id": "proj_img", "run": "run_b14_1", "source": {"resourceId": "res_1"}},
            ),
            Msg(
                "user",
                [{"type": "image_url", "image_url": {"url": "data:image/png;base64,OBS0"}}],
                image_action={"id": "obs_0", "run": "run_b14_1", "source": {"kind": "desktop-capture", "targetId": "win:100"}},
            ),
        ]

        with patch.object(DB, "resolve_backend", return_value=fake), \
             patch.object(PERM, "authorize", return_value=True), \
             patch.object(DT.time, "sleep", side_effect=lambda _s: None):
            act_fn = reg.get("desktop_act").fn
            for turn_idx in range(5):
                res = act_fn(
                    target_id="win:100",
                    action="click",
                    norm_x=500,
                    norm_y=500,
                    observe_after="diff",
                )
                self.assertTrue(res["ok"], res)
                self.assertTrue(res["diffObservation"]["changed"])
                img = res.get("image")
                self.assertIsInstance(img, dict)
                self.assertTrue(img["diffCropped"])
                self.assertEqual(img["source"]["kind"], "desktop-capture")
                self.assertEqual(img["source"]["captureMode"], "diff")
                self.assertEqual(img["source"]["targetId"], "win:100")
                self.assertTrue(img["name"].endswith("_diff.png"))
                self.assertGreater(img["bytes"], 0)
                self.assertRegex(img["hash"], r"^[0-9a-f]{64}$")

                # 经由真实 image_evidence.model_message 注入会话消息流
                m_img = IE.model_message(img, f"diff_{turn_idx}", "run_b14_1")
                self.assertEqual(m_img.image_action["source"]["kind"], "desktop-capture")
                msgs.append(m_img)

        pruned = DT.prune_request_messages(msgs, keep_uia=1, keep_images=2)
        # 原始消息列表保持完整，不被原地修改
        self.assertEqual(len(msgs), 8)

        kept_ids = [m.image_action["id"] for m in pruned if getattr(m, "image_action", None)]
        desktop_kept = [
            m.image_action["id"]
            for m in pruned
            if isinstance(getattr(m, "image_action", None), dict)
            and isinstance(m.image_action.get("source"), dict)
            and m.image_action["source"].get("kind") == "desktop-capture"
        ]
        # 用户附件与项目图片完好保留，全部桌面截图（含普通抓图与多轮 diff 图）严格裁剪至最多 2 张
        self.assertEqual(desktop_kept, ["diff_3", "diff_4"])
        self.assertEqual(kept_ids, ["user_upload", "proj_img", "diff_3", "diff_4"])


class TestM11SnapshotHardeningAndWindowRect(unittest.TestCase):
    def _new_engine(self) -> DH.DesktopHelperEngine:
        eng = DH.DesktopHelperEngine.__new__(DH.DesktopHelperEngine)
        eng._uia_ptr = 0
        eng._walker_ptr = 0
        eng._snapshots = {}
        eng._snap_seq = 0
        eng._snap_boot_id = ""
        eng._self_elevated = False
        eng._hud = None
        eng._overlay = None
        eng._cursor = None
        eng._ocr = type("NoOcr", (), {"recognize_png": staticmethod(lambda *a, **kw: {"ok": False})})()
        return eng

    def _observe_stubbed(self, eng: DH.DesktopHelperEngine, hwnd: int) -> dict:
        with patch.object(DH, "IS_WINDOWS", True), \
             patch.object(DH._user32, "IsWindow", return_value=1), \
             patch.object(DH._user32, "IsIconic", return_value=0), \
             patch.object(DH._user32, "GetForegroundWindow", return_value=hwnd), \
             patch.object(DH._user32, "GetWindowThreadProcessId", return_value=1), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_title", return_value=f"Win-{hwnd}"), \
             patch.object(DH, "_window_rect", return_value=[10, 20, 800, 600]), \
             patch.object(DH, "_window_class", return_value="TestWnd"):
            return eng.observe_window(hwnd=hwnd, capture="none", ocr="off")

    def test_snapshot_version_format_boot_rand_hwnd_seq_and_fifo_eviction(self) -> None:
        eng1 = self._new_engine()
        eng2 = self._new_engine()

        r1 = self._observe_stubbed(eng1, 1001)
        r2 = self._observe_stubbed(eng1, 1001)
        r3 = self._observe_stubbed(eng1, 2002)
        r_restart = self._observe_stubbed(eng2, 1001)

        pat = re.compile(r"^sv_([0-9a-f]{8})_(\d+)_(\d+)$")
        m1 = pat.match(r1["snapshotVersion"])
        m2 = pat.match(r2["snapshotVersion"])
        m3 = pat.match(r3["snapshotVersion"])
        mr = pat.match(r_restart["snapshotVersion"])
        self.assertIsNotNone(m1, r1["snapshotVersion"])
        self.assertIsNotNone(m2, r2["snapshotVersion"])
        self.assertIsNotNone(m3, r3["snapshotVersion"])
        self.assertIsNotNone(mr, r_restart["snapshotVersion"])
        assert m1 and m2 and m3 and mr

        # 同进程 boot_rand 稳定、序号单调递增、hwnd 嵌入版本号；重启后 boot_rand 变化
        self.assertEqual(m1.group(1), m2.group(1))
        self.assertEqual(m1.group(1), m3.group(1))
        self.assertEqual((m1.group(2), m1.group(3)), ("1001", "1"))
        self.assertEqual((m2.group(2), m2.group(3)), ("1001", "2"))
        self.assertEqual((m3.group(2), m3.group(3)), ("2002", "3"))
        self.assertNotEqual(m1.group(1), mr.group(1))
        self.assertEqual((mr.group(2), mr.group(3)), ("1001", "1"))

        # 超过 24 条快照时按插入 FIFO 淘汰最老快照（不受不同 hwnd 字符串排序干扰）
        first_ver = r1["snapshotVersion"]
        for i in range(25):
            # 交替使用较小/较大的 hwnd 验证按 FIFO 而非按 key 字典序淘汰
            self._observe_stubbed(eng1, 50 if i % 2 == 0 else 9999)
        self.assertEqual(len(eng1._snapshots), 24)
        self.assertNotIn(first_ver, eng1._snapshots)

    def test_act_uia_rejects_missing_evicted_restarted_wrong_hwnd_and_cross_snapshot_el(self) -> None:
        eng = self._new_engine()
        eng._snapshots = {
            "sv_aaaaaaaa_100_1": {
                "hwnd": 100,
                "controls": {
                    "el_0": {"elementId": "el_0", "role": "Button", "name": "Cancel", "runtimeId": [1, 1]},
                },
                "windowBounds": [0, 0, 800, 600],
                "windowSize": [800, 600],
            },
            "sv_aaaaaaaa_100_2": {
                "hwnd": 100,
                "controls": {
                    "el_0": {"elementId": "el_0", "role": "Button", "name": "Send", "runtimeId": [2, 2]},
                    "el_1": {"elementId": "el_1", "role": "Button", "name": "Delete", "runtimeId": [2, 3]},
                },
                "windowBounds": [0, 0, 800, 600],
                "windowSize": [800, 600],
            },
        }

        with patch.object(DH, "IS_WINDOWS", True), \
             patch.object(DH._user32, "IsWindow", return_value=1), \
             patch.object(DH._user32, "IsIconic", return_value=0), \
             patch.object(DH._user32, "GetWindowThreadProcessId", return_value=1), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(eng, "_find_element_by_ref") as mock_find:

            # 1. 缺 snapshot_version 时绝不静默回落到最新快照中的 el_0 ("Send")
            r_missing = eng.act_uia(hwnd=100, action="invoke", snapshot_version="", element_id="el_0")
            self.assertFalse(r_missing["ok"])
            self.assertEqual(r_missing["errorCode"], "stale_snapshot")
            self.assertEqual(r_missing["reason"], "stale_snapshot")
            self.assertTrue(r_missing["staleSnapshot"])

            # 2. 助手重启后旧 boot_rand 版本号被拒（即使同 hwnd/el_0 存在于最新快照）
            r_restart = eng.act_uia(hwnd=100, action="invoke", snapshot_version="sv_bbbbbbbb_100_1", element_id="el_0")
            self.assertFalse(r_restart["ok"])
            self.assertEqual(r_restart["errorCode"], "stale_snapshot")
            self.assertEqual(r_restart["reason"], "stale_snapshot")

            # 3. 缓存淘汰后的旧快照版本被拒，不回落到最新快照
            r_evicted = eng.act_uia(hwnd=100, action="invoke", snapshot_version="sv_aaaaaaaa_100_0", element_id="el_0")
            self.assertFalse(r_evicted["ok"])
            self.assertEqual(r_evicted["errorCode"], "stale_snapshot")

            # 4. hwnd 不匹配（拿 hwnd=100 的快照去操作 hwnd=200）被拒
            r_hwnd = eng.act_uia(hwnd=200, action="invoke", snapshot_version="sv_aaaaaaaa_100_1", element_id="el_0")
            self.assertFalse(r_hwnd["ok"])
            self.assertEqual(r_hwnd["errorCode"], "stale_snapshot")

            # 5. element_id 属于另一个快照（el_1 只在 sv_..._2 中，传入 sv_..._1）被拒，绝不回落到 sv_..._2
            r_cross = eng.act_uia(hwnd=100, action="invoke", snapshot_version="sv_aaaaaaaa_100_1", element_id="el_1")
            self.assertFalse(r_cross["ok"])
            self.assertEqual(r_cross["errorCode"], "stale_snapshot")

            # 6. 显式传入失效 snapshot_version（不带 element_id）也被拒
            r_stale_ver = eng.act_uia(hwnd=100, action="invoke", snapshot_version="sv_deadbeef_100_9", aid="BtnSend")
            self.assertFalse(r_stale_ver["ok"])
            self.assertEqual(r_stale_ver["errorCode"], "stale_snapshot")

            # 以上全部在查找 COM 控件之前即被拦截，零误操作
            mock_find.assert_not_called()

    def test_get_window_rect_lightweight_rpc_and_tools_probe_without_snapshot_pollution(self) -> None:
        eng = self._new_engine()
        with patch.object(DH, "IS_WINDOWS", True), \
             patch.object(DH._user32, "IsWindow", return_value=1), \
             patch.object(DH._user32, "IsIconic", return_value=0), \
             patch.object(DH._user32, "GetForegroundWindow", return_value=0x64), \
             patch.object(DH, "_window_rect", return_value=[120, 80, 1280, 720]), \
             patch.object(eng, "_walk_uia") as mock_walk:
            rect_res = eng.dispatch({"method": "get_window_rect", "params": {"hwnd": 0x64}})

        self.assertTrue(rect_res["ok"], rect_res)
        self.assertEqual(rect_res["rect"], [120, 80, 1280, 720])
        self.assertEqual(rect_res["width"], 1280)
        self.assertEqual(rect_res["height"], 720)
        self.assertEqual(rect_res["bounds"], {"x": 120, "y": 80, "w": 1280, "h": 720})
        self.assertEqual(eng._snapshots, {})
        self.assertEqual(eng._snap_seq, 0)
        mock_walk.assert_not_called()

        # desktop_tools 的 zoom_norm 与 norm_x/norm_y 优先调用 get_window_rect，不触发探测 observe
        with tempfile.TemporaryDirectory(prefix="modot-b14-rect-") as td:
            sdir = Path(td) / "runs" / "conv_rect"
            sdir.mkdir(parents=True)
            sess = _DummySession(sdir)
            reg = TOOLS.Registry()
            DT.install(sess, Path(td), reg)

            class _RectBackend:
                name = "host_desktop"
                isolated_input = False

                def __init__(self) -> None:
                    self.rect_calls = 0
                    self.obs_calls: list[dict] = []
                    self.act_calls: list[dict] = []

                def available(self) -> bool:
                    return True

                def owns_target(self, tid: str) -> bool:
                    return tid.startswith("win:")

                def get_window_rect(self, tid: str, **_kw) -> dict:
                    self.rect_calls += 1
                    return {"ok": True, "rect": [0, 0, 1000, 500], "width": 1000, "height": 500}

                def observe(self, tid: str, **kw) -> dict:
                    self.obs_calls.append(dict(kw))
                    return {
                        "ok": True,
                        "title": "App",
                        "windowState": "visible",
                        "bounds": {"x": 0, "y": 0, "w": 1000, "h": 500},
                        "snapshotVersion": "sv_12345678_100_1",
                    }

                def act(self, tid: str, **kw) -> dict:
                    self.act_calls.append(dict(kw))
                    return {"ok": True, "status": "acted"}

                def focus(self, tid: str, payload: dict) -> dict:
                    return {"ok": True}

            rb = _RectBackend()
            with patch.object(DB, "resolve_backend", return_value=rb), \
                 patch.object(PERM, "authorize", return_value=True):
                # 1. desktop_act(norm_x, norm_y) 走 get_window_rect，0 次探测 observe
                r_act = reg.get("desktop_act").fn(target_id="win:64", action="click", norm_x=500, norm_y=500)
                self.assertTrue(r_act["ok"])
                self.assertEqual(rb.rect_calls, 1)
                self.assertEqual(len(rb.obs_calls), 0)
                self.assertEqual((rb.act_calls[0]["input_steps"][0]["x"], rb.act_calls[0]["input_steps"][0]["y"]), (500, 250))

                # 2. 清除 focus 缓存后，desktop_observe(zoom_norm=...) 走 get_window_rect，仅调用 1 次实际 region observe
                DT.clear_focus(sdir)
                r_obs = reg.get("desktop_observe").fn(target_id="win:64", zoom_norm=[500, 500])
                self.assertTrue(r_obs["ok"])
                self.assertEqual(rb.rect_calls, 2)
                self.assertEqual(len(rb.obs_calls), 1)
                self.assertEqual(rb.obs_calls[0]["capture"], "region")

            # 3. 兼容没有 get_window_rect 的旧 mock backend：自动回退到 probe observe
            class _LegacyMockBackend:
                name = "legacy_mock"
                isolated_input = False

                def __init__(self) -> None:
                    self.obs_calls = 0
                    self.act_calls: list[dict] = []

                def available(self) -> bool:
                    return True

                def owns_target(self, tid: str) -> bool:
                    return tid.startswith("win:")

                def observe(self, tid: str, **_kw) -> dict:
                    self.obs_calls += 1
                    return {"ok": True, "bounds": [0, 0, 600, 400]}

                def act(self, tid: str, **kw) -> dict:
                    self.act_calls.append(dict(kw))
                    return {"ok": True}

                def focus(self, tid: str, payload: dict) -> dict:
                    return {"ok": True}

            DT.clear_focus(sdir)
            legacy = _LegacyMockBackend()
            with patch.object(DB, "resolve_backend", return_value=legacy), \
                 patch.object(PERM, "authorize", return_value=True):
                r_leg = reg.get("desktop_act").fn(target_id="win:65", action="click", norm_x=500, norm_y=500)
                self.assertTrue(r_leg["ok"])
                self.assertEqual(legacy.obs_calls, 1)
                self.assertEqual((legacy.act_calls[0]["input_steps"][0]["x"], legacy.act_calls[0]["input_steps"][0]["y"]), (300, 200))

    def test_mac_target_get_window_rect_contract_and_backend_wiring(self) -> None:
        # 1. 验证 MacHostDesktopBackend.get_window_rect（在含 Mac 后端的仓库上直接实测）
        mac_cls = getattr(DB, "MacHostDesktopBackend", None)
        if mac_cls is not None:
            rpc_calls: list[tuple[str, dict | None, float]] = []

            class _FakeMacHelper:
                def call(self, method: str, params: dict | None = None, *, timeout: float = 15.0, should_stop=None) -> dict:
                    rpc_calls.append((method, params, timeout))
                    return {
                        "ok": True,
                        "targetId": "mac:4242:9001",
                        "windowState": "visible",
                        "rect": [40, 60, 1440, 900],
                        "bounds": {"x": 40, "y": 60, "w": 1440, "h": 900},
                        "windowBounds": {"x": 40, "y": 60, "w": 1440, "h": 900},
                        "viewport": {"width": 1440, "height": 900, "w": 1440, "h": 900},
                        "width": 1440,
                        "height": 900,
                    }

                def kill(self) -> None:
                    return None

            mac_backend = mac_cls(helper=_FakeMacHelper(), electron_bridge=None)
            res = mac_backend.get_window_rect("mac:4242:9001")
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["rect"], [40, 60, 1440, 900])
            self.assertEqual(res["width"], 1440)
            self.assertEqual(res["height"], 900)
            self.assertEqual(res["targetId"], "mac:4242:9001")
            self.assertEqual(res["executionBackend"], "mac_host_desktop")
            self.assertEqual(rpc_calls, [("get_window_rect", {"pid": 4242, "windowNumber": 9001}, 4.0)])

            bad = mac_backend.get_window_rect("win:1234")
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["errorCode"], "invalid_target")

        # 2. 验证 desktop_tools 对 mac:<pid>:<wid> 目标通过 get_window_rect 解析 norm 坐标且 0 次探测 observe
        with tempfile.TemporaryDirectory(prefix="modot-b14-macrect-") as td:
            sdir = Path(td) / "runs" / "conv_mac_rect"
            sdir.mkdir(parents=True)
            sess = _DummySession(sdir)
            reg = TOOLS.Registry()
            DT.install(sess, Path(td), reg)

            class _FakeMacRectBackend:
                name = "mac_host_desktop"
                isolated_input = False

                def __init__(self) -> None:
                    self.rect_targets: list[str] = []
                    self.obs_calls: list[dict] = []
                    self.act_calls: list[dict] = []

                def available(self) -> bool:
                    return True

                def owns_target(self, tid: str) -> bool:
                    return tid.startswith("mac:")

                def get_window_rect(self, tid: str, **_kw) -> dict:
                    self.rect_targets.append(tid)
                    return {
                        "ok": True,
                        "targetId": tid,
                        "windowState": "visible",
                        "rect": [40, 60, 1440, 900],
                        "bounds": {"x": 40, "y": 60, "w": 1440, "h": 900},
                        "windowBounds": {"x": 40, "y": 60, "w": 1440, "h": 900},
                        "viewport": {"width": 1440, "height": 900, "w": 1440, "h": 900},
                        "width": 1440,
                        "height": 900,
                    }

                def observe(self, tid: str, **kw) -> dict:
                    self.obs_calls.append(dict(kw))
                    return {"ok": True, "title": "MacApp", "windowState": "visible", "bounds": [40, 60, 1440, 900]}

                def act(self, tid: str, **kw) -> dict:
                    self.act_calls.append(dict(kw))
                    return {"ok": True, "status": "acted"}

                def focus(self, tid: str, payload: dict) -> dict:
                    return {"ok": True}

            mb = _FakeMacRectBackend()
            with patch.object(DB, "resolve_backend", return_value=mb), \
                 patch.object(PERM, "authorize", return_value=True):
                r_act = reg.get("desktop_act").fn(target_id="mac:4242:9001", action="click", norm_x=500, norm_y=500)
                self.assertTrue(r_act["ok"])
                self.assertEqual(mb.rect_targets, ["mac:4242:9001"])
                self.assertEqual(len(mb.obs_calls), 0)
                self.assertEqual((mb.act_calls[0]["input_steps"][0]["x"], mb.act_calls[0]["input_steps"][0]["y"]), (720, 450))

                DT.clear_focus(sdir)
                r_obs = reg.get("desktop_observe").fn(target_id="mac:4242:9001", zoom_norm=[500, 500])
                self.assertTrue(r_obs["ok"])
                self.assertEqual(mb.rect_targets, ["mac:4242:9001", "mac:4242:9001"])
                self.assertEqual(len(mb.obs_calls), 1)
                self.assertEqual(mb.obs_calls[0]["capture"], "region")


class _MockElevatedServer:
    """进程内 127.0.0.1 模拟 UAC 提权回环服务，用于验证关闭、停止中断与作用域路由。"""

    def __init__(self, token: str = "tok_b14_test", *, slow_methods: set[str] | None = None, slow_sec: float = 10.0, single_threaded: bool = False) -> None:
        self.token = token
        self.slow_methods = set(slow_methods or set())
        self.slow_sec = float(slow_sec)
        self.calls: list[tuple[str, dict]] = []
        self.shutdown_event = threading.Event()
        self.release_slow = threading.Event()
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                if self.headers.get("X-Modot-Helper-Token") != outer.token:
                    self.send_response(403)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                req = json.loads(body.decode("utf-8"))
                method = str(req.get("method") or "")
                params = req.get("params") if isinstance(req.get("params"), dict) else {}
                with outer._lock:
                    outer.calls.append((method, params))
                if method == "shutdown":
                    outer.shutdown_event.set()
                    outer.release_slow.set()
                    payload = json.dumps({"ok": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if method in outer.slow_methods:
                    outer.release_slow.wait(timeout=outer.slow_sec)
                payload = json.dumps({
                    "ok": True,
                    "via": "elevated",
                    "method": method,
                    "hwnd": params.get("hwnd"),
                    "selfElevated": True,
                }).encode("utf-8")
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(payload)
                except OSError:
                    pass

        srv_cls = HTTPServer if single_threaded else ThreadingHTTPServer
        self.server = srv_cls(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def attach(self, session: DB._ElevatedHelperSession, *, session_id: str = "", run_id: str = "") -> None:
        with session._state_lock:
            session._port = self.port
            session._token = self.token
            session._bound_session_id = session_id
            session._bound_run_id = run_id

    def stop(self) -> None:
        self.release_slow.set()
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:
            pass
        self._thread.join(timeout=1.0)


class TestM12ElevatedLifecycleAndScopedRouting(unittest.TestCase):
    def tearDown(self) -> None:
        DB.close_elevated()

    def test_elevated_closes_on_loop_turn_end_and_clear_focus_and_is_idempotent(self) -> None:
        srv = _MockElevatedServer()
        self.addCleanup(srv.stop)

        host = DB.host_backend()
        srv.attach(host._elevated, session_id="s_turn", run_id="r_turn")
        host.mark_elevated_target("win:1111")
        self.assertTrue(host._elevated.active())

        # 1. 模拟 loop.run 正常完成一轮 -> finally 必须立即关闭提权助手
        class _StubProvider:
            model = "stub-model"

            def chat(self, msgs, schemas, **_kw):
                return Reply(text="done", tool_calls=[])

        reg = TOOLS.Registry()
        outcome = LOOP.run("finish turn", _StubProvider(), reg, lambda: {"ok": True, "reason": "ok"})
        self.assertEqual(outcome["status"], "success")
        self.assertFalse(host._elevated.active())
        self.assertTrue(srv.shutdown_event.wait(timeout=0.5))
        self.assertEqual(host._elevated_hwnds, set())

        # 再次重复关闭应幂等且瞬时完成
        t0 = time.monotonic()
        host._elevated.close()
        DB.close_elevated()
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertFalse(host._elevated.active())

        # 2. 模拟 loop.run 异常中断 -> finally 同样立即关闭提权助手
        srv2 = _MockElevatedServer()
        self.addCleanup(srv2.stop)
        srv2.attach(host._elevated, session_id="s_err", run_id="r_err")
        host.mark_elevated_target("win:2222")
        self.assertTrue(host._elevated.active())

        class _BoomProvider:
            model = "boom-model"

            def chat(self, msgs, schemas, **_kw):
                raise RuntimeError("boom")

        outcome_err = LOOP.run("fail turn", _BoomProvider(), reg, lambda: {"ok": True, "reason": ""})
        self.assertEqual(outcome_err["status"], "error")
        self.assertFalse(host._elevated.active())
        self.assertTrue(srv2.shutdown_event.wait(timeout=0.5))

        # 3. clear_focus 同样关闭提权助手
        srv3 = _MockElevatedServer()
        self.addCleanup(srv3.stop)
        srv3.attach(host._elevated, session_id="s_cf", run_id="r_cf")
        self.assertTrue(host._elevated.active())
        DT.clear_focus(None)
        self.assertFalse(host._elevated.active())
        self.assertTrue(srv3.shutdown_event.wait(timeout=0.5))

    def test_inflight_elevated_rpc_interruptible_by_stop_within_one_second(self) -> None:
        # 既测多线程服务（正常响应 shutdown），也测单线程卡死服务（完全无响应）
        for single_threaded in (False, True):
            with self.subTest(single_threaded=single_threaded):
                srv = _MockElevatedServer(slow_methods={"observe_window"}, slow_sec=8.0, single_threaded=single_threaded)
                self.addCleanup(srv.stop)
                hb = DB.HostDesktopBackend()
                self.addCleanup(hb.close)
                srv.attach(hb._elevated)
                hb.mark_elevated_target("win:1111")

                stop_ev = threading.Event()

                def _trigger_stop() -> None:
                    time.sleep(0.12)
                    stop_ev.set()

                stopper = threading.Thread(target=_trigger_stop, daemon=True)
                stopper.start()
                t_start = time.monotonic()
                with patch.object(hb, "_is_hwnd_elevated", return_value=True):
                    res = hb.observe("win:1111", timeout=15.0, should_stop=stop_ev.is_set)
                elapsed_after_stop = time.monotonic() - t_start - 0.12
                stopper.join(timeout=1.0)

                self.assertFalse(res["ok"])
                self.assertEqual(res["errorCode"], "cancelled")
                self.assertEqual(res["status"], "stopped")
                self.assertLess(elapsed_after_stop, 1.0, f"stop took too long: {elapsed_after_stop:.3f}s")
                self.assertFalse(hb._elevated.active())

    def test_elevated_routing_strictly_scoped_to_elevated_windows_and_turn_binding(self) -> None:
        srv = _MockElevatedServer()
        self.addCleanup(srv.stop)

        hb = DB.HostDesktopBackend()
        self.addCleanup(hb.close)
        srv.attach(hb._elevated, session_id="sess_a", run_id="run_a")
        hb.mark_elevated_target("win:1111")

        normal_calls: list[tuple[str, dict]] = []

        def _fake_normal(method: str, params: dict | None = None, **_kw) -> dict:
            normal_calls.append((method, dict(params or {})))
            return {"ok": True, "via": "normal", "method": method, "hwnd": (params or {}).get("hwnd")}

        def _fake_elev_probe(hwnd: int) -> bool | None:
            if hwnd == 0x1111:
                return True
            if hwnd == 0x2222:
                return False
            return None

        tok = TOOLS.set_call({"sessionId": "sess_a", "runId": "run_a"})
        try:
            with patch.object(hb._helper, "call", side_effect=_fake_normal), \
                 patch.object(hb, "_is_hwnd_elevated", side_effect=_fake_elev_probe):
                # 提权目标 win:1111 -> 全部走 elevated
                r_e_obs = hb.observe("win:1111")
                r_e_act = hb.act("win:1111", action="invoke", snapshot_version="sv_1", element_id="el_0")
                r_e_rect = hb.get_window_rect("win:1111")
                r_e_rest = hb.restore_window("win:1111")
                for r in (r_e_obs, r_e_act, r_e_rect, r_e_rest):
                    self.assertEqual(r.get("via"), "elevated", r)

                # 普通目标 win:2222 -> 即便 _elevated 处于激活态，也绝不走 elevated，全部留在普通 helper！
                r_n_obs = hb.observe("win:2222")
                r_n_act = hb.act("win:2222", action="invoke", snapshot_version="sv_2", element_id="el_0")
                r_n_rect = hb.get_window_rect("win:2222")
                r_n_rest = hb.restore_window("win:2222")
                for r in (r_n_obs, r_n_act, r_n_rect, r_n_rest):
                    self.assertEqual(r.get("via"), "normal", r)

            elev_hwnds = [p.get("hwnd") for m, p in srv.calls if m != "shutdown"]
            norm_hwnds = [p.get("hwnd") for _, p in normal_calls]
            self.assertEqual(elev_hwnds, [0x1111, 0x1111, 0x1111, 0x1111])
            self.assertEqual(norm_hwnds, [0x2222, 0x2222, 0x2222, 0x2222])

            # 跨轮次隔离：切换到另一个 runId 后，旧提权会话自动关闭且不再复用
            TOOLS.reset_call(tok)
            tok = TOOLS.set_call({"sessionId": "sess_a", "runId": "run_b"})
            with patch.object(hb._helper, "call", side_effect=_fake_normal), \
                 patch.object(hb, "_is_hwnd_elevated", return_value=True):
                r_next_turn = hb.observe("win:1111")
                self.assertEqual(r_next_turn.get("via"), "normal")
                self.assertFalse(hb._elevated.active())
        finally:
            TOOLS.reset_call(tok)

    def test_desktop_request_input_elevated_uac_binds_target_and_turn(self) -> None:
        with tempfile.TemporaryDirectory(prefix="modot-b14-uac-") as td:
            sdir = Path(td) / "runs" / "conv_uac"
            sdir.mkdir(parents=True)
            sess = _DummySession(sdir, run_id="run_uac_42")
            reg = TOOLS.Registry()
            DT.install(sess, Path(td), reg)

            captured: dict = {}

            def _fake_enable(**kw):
                captured.update(kw)
                return {"ok": True, "elevated": True, "pid": 9999}

            tok = TOOLS.set_call({"sessionId": "conv_uac", "runId": "run_uac_42"})
            try:
                with patch.object(PERM, "authorize", return_value=True), \
                     patch.object(DB.host_backend(), "enable_elevated", side_effect=_fake_enable):
                    res = reg.get("desktop_request_input").fn(
                        target_id="win:abcd",
                        reason="操作管理员安装窗",
                        mode="elevated_uac",
                    )
            finally:
                TOOLS.reset_call(tok)

            self.assertTrue(res["ok"])
            self.assertTrue(res["elevatedReady"])
            self.assertEqual(captured.get("target_id"), "win:abcd")
            self.assertEqual(captured.get("session_id"), "conv_uac")
            self.assertEqual(captured.get("run_id"), "run_uac_42")


if __name__ == "__main__":
    unittest.main()
