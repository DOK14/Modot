#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Batch 19 M6-3 OCR 稳健性测试套件：
1. 中英双引擎空间合并（混合中英文行准确率、精确词框、单引擎回退、真机 WinRT 双语验证）；
2. 单次读超时仅重启 OCR 子进程（不杀桌面助手、不丢 _snapshots、支持 should_stop 与 EOF 自动恢复）；
3. PowerShell 策略拦截检测、多级降级链（无 Bypass / pwsh / tesseract / 自定义回调 / 缓存 uia_only）与 click_text UIA 降级点击；
4. M3-6 涉及四文件行数门禁校验（<= 1,500 行，测试文件 <= 1,000 行）。
"""
from __future__ import annotations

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

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import desktop_helper as DH
from loop import desktop_ocr as OCR


def _make_tiny_png(size=(200, 60)) -> bytes:
    img = Image.new("RGB", size, (30, 30, 30))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _render_text_png(lines: list[tuple[int, int, str]], *, size=(560, 220), font_size=20) -> bytes:
    img = Image.new("RGB", size, (24, 24, 24))
    draw = ImageDraw.Draw(img)
    font = None
    for fp in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf"):
        if Path(fp).exists():
            font = ImageFont.truetype(fp, font_size)
            break
    for x, y, text in lines:
        draw.text((x, y), text, fill=(242, 242, 242), font=font)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FakePopen:
    """可控虚拟子进程，用于策略拦截与降级级联单元测试。"""

    def __init__(self, *, stdout_lines: list[str] | None = None, stderr_lines: list[str] | None = None, returncode: int = 0):
        self._stdout_lines = list(stdout_lines or [])
        self._stderr_lines = list(stderr_lines or [])
        self._rc = returncode
        self.returncode: int | None = None
        self.killed = False
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("".join(self._stdout_lines))
        self.stderr = io.StringIO("".join(self._stderr_lines))

    def poll(self):
        return self.returncode if self.returncode is not None else self._rc

    def wait(self, timeout=None):
        self.returncode = self._rc
        return self._rc

    def kill(self):
        self.killed = True
        self.returncode = -9


class BilingualOcrMergeTests(unittest.TestCase):
    def test_mixed_zh_en_merge_accuracy_and_exact_word_boxes(self):
        """中英混排样本：中文引擎误识英文/符号，英文引擎丢中文或输出噪音 -> 合并后中英文均 100% 准确且保留精确词框。"""
        zh_result = {
            "lang": "zh-Hans-CN",
            "lines": [
                {
                    "text": "保 存 RE4DME，md",
                    "bounds": [20, 20, 150, 22],
                    "words": [
                        {"text": "保", "bounds": [20, 20, 18, 22]},
                        {"text": "存", "bounds": [38, 20, 18, 22]},
                        {"text": "RE4DME", "bounds": [64, 21, 68, 20]},
                        {"text": "，", "bounds": [132, 21, 8, 20]},
                        {"text": "md", "bounds": [140, 21, 30, 20]},
                    ],
                },
                {
                    "text": "设 置 S e t t 1 n g s",
                    "bounds": [20, 60, 130, 22],
                    "words": [
                        {"text": "设", "bounds": [20, 60, 18, 22]},
                        {"text": "置", "bounds": [38, 60, 18, 22]},
                        {"text": "S", "bounds": [64, 61, 10, 20]},
                        {"text": "e", "bounds": [74, 61, 10, 20]},
                        {"text": "tt1ngs", "bounds": [84, 61, 66, 20]},
                    ],
                },
                {
                    "text": "导 出 J50N 报 告",
                    "bounds": [20, 100, 146, 22],
                    "words": [
                        {"text": "导", "bounds": [20, 100, 18, 22]},
                        {"text": "出", "bounds": [38, 100, 18, 22]},
                        {"text": "J50N", "bounds": [64, 101, 46, 20]},
                        {"text": "报", "bounds": [118, 100, 18, 22]},
                        {"text": "告", "bounds": [136, 100, 18, 22]},
                    ],
                },
                {
                    "text": "导 出 JS0N 配 置",
                    "bounds": [20, 140, 146, 22],
                    "words": [
                        {"text": "导", "bounds": [20, 140, 18, 22]},
                        {"text": "出", "bounds": [38, 140, 18, 22]},
                        {"text": "JS0N", "bounds": [64, 141, 46, 20]},
                        {"text": "配", "bounds": [118, 140, 18, 22]},
                        {"text": "置", "bounds": [136, 140, 18, 22]},
                    ],
                },
            ],
        }
        en_result = {
            "lang": "en-US",
            "lines": [
                {
                    "text": "1* README.md",
                    "bounds": [22, 20, 148, 22],
                    "words": [
                        {"text": "1*", "bounds": [22, 22, 32, 18]},
                        {"text": "README.md", "bounds": [64, 21, 106, 20]},
                    ],
                },
                {
                    "text": "Settings",
                    "bounds": [64, 61, 86, 20],
                    "words": [{"text": "Settings", "bounds": [64, 61, 86, 20]}],
                },
                {
                    "text": "#1 JSON f4",
                    "bounds": [21, 100, 132, 22],
                    "words": [
                        {"text": "#1", "bounds": [21, 101, 34, 19]},
                        {"text": "JSON", "bounds": [64, 101, 46, 20]},
                        {"text": "f4", "bounds": [119, 101, 33, 19]},
                    ],
                },
                {
                    "text": "JSON",
                    "bounds": [64, 141, 46, 20],
                    "words": [{"text": "JSON", "bounds": [64, 141, 46, 20]}],
                },
            ],
        }

        merged = OCR.merge_bilingual_ocr_results(zh_result, en_result)
        self.assertTrue(merged["ok"])
        self.assertEqual(merged["ocrEnginesUsed"], ["zh-Hans-CN", "en-US"])
        self.assertEqual(
            [ln["text"] for ln in merged["lines"]],
            ["保存 README.md", "设置 Settings", "导出 JSON 报告", "导出 JSON 配置"],
        )

        # 验证精确词级边界框保留且无重复词
        hit_readme = OCR.match_ocr_targets(merged["lines"], "README.md")
        self.assertEqual(len(hit_readme), 1)
        self.assertEqual(hit_readme[0]["bounds"], [64, 21, 106, 20])

        hit_save = OCR.match_ocr_targets(merged["lines"], "保存")
        self.assertEqual(len(hit_save), 1)
        self.assertEqual(hit_save[0]["bounds"], [20, 20, 36, 22])

        hit_settings = OCR.match_ocr_targets(merged["lines"], "Settings")
        self.assertEqual(len(hit_settings), 1)
        self.assertEqual(hit_settings[0]["bounds"], [64, 61, 86, 20])

        hit_report = OCR.match_ocr_targets(merged["lines"], "报告")
        self.assertEqual(len(hit_report), 1)
        self.assertEqual(hit_report[0]["bounds"], [118, 100, 36, 22])

    def test_cohesive_ascii_beats_fragmented_and_preserves_columns(self):
        """验证合并策略保留更完整英文词、排除英文词内单字 CJK 噪点、且不误合并远距离左右栏。"""
        zh_res = {
            "lang": "zh-Hans",
            "lines": [
                {
                    "text": "导出 JSON 报告",
                    "bounds": [10, 10, 140, 20],
                    "words": [
                        {"text": "导", "bounds": [10, 10, 18, 20]},
                        {"text": "出", "bounds": [28, 10, 18, 20]},
                        {"text": "JSON", "bounds": [54, 10, 44, 20]},
                        {"text": "报", "bounds": [106, 10, 18, 20]},
                        {"text": "告", "bounds": [124, 10, 18, 20]},
                    ],
                },
                {
                    "text": "R E 口 D M E .md",
                    "bounds": [10, 50, 100, 20],
                    "words": [
                        {"text": "RE", "bounds": [10, 50, 24, 20]},
                        {"text": "口", "bounds": [34, 50, 12, 20]},
                        {"text": "DME.md", "bounds": [46, 50, 64, 20]},
                    ],
                },
                {
                    "text": "左侧菜单",
                    "bounds": [10, 90, 72, 20],
                    "words": [{"text": "左", "bounds": [10, 90, 18, 20]}, {"text": "侧", "bounds": [28, 90, 18, 20]}, {"text": "菜", "bounds": [46, 90, 18, 20]}, {"text": "单", "bounds": [64, 90, 18, 20]}],
                },
            ],
        }
        en_res = {
            "lang": "en-US",
            "lines": [
                {
                    "text": "J SON",
                    "bounds": [54, 10, 44, 20],
                    "words": [{"text": "J", "bounds": [54, 10, 10, 20]}, {"text": "SON", "bounds": [66, 10, 32, 20]}],
                },
                {
                    "text": "README.md",
                    "bounds": [10, 50, 100, 20],
                    "words": [{"text": "README.md", "bounds": [10, 50, 100, 20]}],
                },
                {
                    "text": "RightPanel",
                    "bounds": [420, 90, 90, 20],
                    "words": [{"text": "RightPanel", "bounds": [420, 90, 90, 20]}],
                },
            ],
        }
        merged = OCR.merge_bilingual_ocr_results(zh_res, en_res)
        self.assertTrue(merged["ok"])
        self.assertEqual([ln["text"] for ln in merged["lines"]], ["导出 JSON 报告", "README.md", "左侧菜单", "RightPanel"])

    def test_single_engine_and_wordless_fallback(self):
        """单引擎缺失时平滑降级，且无词框输入也能按比例对齐合并。"""
        only_zh = OCR.merge_bilingual_ocr_results(
            {"lang": "zh-Hans-CN", "lines": [{"text": "系统设置", "bounds": [10, 10, 80, 20]}]},
            None,
        )
        self.assertTrue(only_zh["ok"])
        self.assertEqual(only_zh["ocrEnginesUsed"], ["zh-Hans-CN"])
        self.assertEqual(only_zh["lines"][0]["text"], "系统设置")

        wordless = OCR.merge_bilingual_ocr_results(
            {"lang": "zh-Hans", "lines": [{"text": "导出 J50N 报告", "bounds": [10, 20, 140, 20]}]},
            {"lang": "en-US", "lines": [{"text": "JSON", "bounds": [56, 20, 44, 20], "words": [{"text": "JSON", "bounds": [56, 20, 44, 20]}]}]},
        )
        self.assertTrue(wordless["ok"])
        self.assertEqual(wordless["lines"][0]["text"], "导出 JSON 报告")

    @unittest.skipUnless(sys.platform == "win32", "Windows native WinRT bilingual OCR test")
    def test_real_winrt_worker_exposes_bilingual_engines(self):
        """真机 WinRT 双语 worker：验证 ocrEnginesUsed 及中英混排识别。"""
        png = _render_text_png([(20, 25, "设置 Settings"), (20, 80, "导出 JSON 报告")], font_size=20)
        worker = OCR.WindowsOcrWorker()
        try:
            res = worker.recognize_png(png, scale=1.5)
            self.assertTrue(res["ok"], res)
            self.assertTrue(res.get("ocrEnginesUsed"))
            all_text = " ".join(ln["text"] for ln in res["lines"])
            self.assertIn("Settings", all_text)
            self.assertIn("JSON", all_text)
        finally:
            worker.close()


class OcrWorkerTimeoutIsolationTests(unittest.TestCase):
    def test_hung_worker_timeout_restarts_only_ocr_and_preserves_helper_snapshots(self):
        """模拟假死 OCR 子进程：bounded timeout 迅速触发，仅强杀 OCR 子进程，助手与 _snapshots 完好，下一次调用自动重启成功。"""
        with tempfile.TemporaryDirectory(prefix="modot-b19-ocr-timeout-") as td:
            state_file = Path(td) / "worker_runs.txt"
            fake_worker_py = Path(td) / "fake_ocr_worker.py"
            fake_worker_py.write_text(
                "import json, os, sys, time\n"
                "from pathlib import Path\n"
                f"sf = Path({str(state_file)!r})\n"
                "prev = sf.read_text(encoding='utf-8').splitlines() if sf.is_file() else []\n"
                "run_no = len(prev) + 1\n"
                "sf.write_text('\\n'.join(prev + [str(os.getpid())]) + '\\n', encoding='utf-8')\n"
                "sys.stdout.write(json.dumps({'ready': True, 'lang': 'zh-Hans-CN', 'langs': ['zh-Hans-CN', 'en-US'], 'bilingual': True}) + '\\n')\n"
                "sys.stdout.flush()\n"
                "for raw in sys.stdin:\n"
                "    raw = raw.strip()\n"
                "    if not raw: continue\n"
                "    req = json.loads(raw)\n"
                "    if req.get('cmd') == 'quit': break\n"
                "    if run_no == 1:\n"
                "        time.sleep(30.0)\n"
                "    resp = {'ok': True, 'lang': 'zh-Hans-CN+en-US', 'langs': ['zh-Hans-CN', 'en-US'], 'ms': 7,\n"
                "            'engineResults': {\n"
                "                'zh': {'lang': 'zh-Hans-CN', 'lines': [{'text': '保存 RE4DME.md', 'bounds': [20, 20, 150, 22], 'words': [{'text': '保', 'bounds': [20, 20, 18, 22]}, {'text': '存', 'bounds': [38, 20, 18, 22]}, {'text': 'RE4DME.md', 'bounds': [64, 20, 106, 22]}]}]},\n"
                "                'en': {'lang': 'en-US', 'lines': [{'text': 'README.md', 'bounds': [64, 20, 106, 22], 'words': [{'text': 'README.md', 'bounds': [64, 20, 106, 22]}]}]}\n"
                "            }}\n"
                "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )

            engine = DH.DesktopHelperEngine()
            self.addCleanup(engine.close)
            engine._snapshots["sv_keep_1"] = {
                "hwnd": 777,
                "controls": {"el_0": {"elementId": "el_0", "role": "Button", "name": "保留按钮", "bounds": [10, 10, 80, 30]}},
                "windowBounds": [0, 0, 500, 400],
                "windowSize": [500, 400],
            }
            worker = OCR.WindowsOcrWorker(read_timeout_sec=0.2, startup_timeout_sec=3.0)
            engine._ocr = worker
            self.addCleanup(worker.close)
            png = _make_tiny_png()

            with patch.object(OCR, "IS_WINDOWS", True), \
                 patch.object(worker, "_ps_launch_candidates", return_value=[("test_py", [sys.executable, "-u", str(fake_worker_py)])]):
                t0 = time.monotonic()
                r1 = worker.recognize_png(png)
                elapsed = time.monotonic() - t0
                self.assertFalse(r1["ok"])
                self.assertTrue(r1.get("ocrTimeout"))
                self.assertTrue(r1.get("ocrRestarted"))
                self.assertEqual(r1.get("errorCode"), "ocr_read_timeout")
                self.assertEqual(worker.restart_count, 1)
                self.assertLess(elapsed, 3.0)

                # 确认桌面助手存活且 _snapshots 毫发无损
                self.assertIn("sv_keep_1", engine._snapshots)
                self.assertEqual(engine._snapshots["sv_keep_1"]["controls"]["el_0"]["name"], "保留按钮")

                # 紧接着的下一次 OCR 调用自动拉起新 worker 并成功返回双语合并结果
                r2 = worker.recognize_png(png)
                self.assertTrue(r2["ok"], r2)
                self.assertEqual(r2.get("ocrEnginesUsed"), ["zh-Hans-CN", "en-US"])
                self.assertEqual(r2["lines"][0]["text"], "保存 README.md")

            pids = [int(x) for x in state_file.read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual(len(pids), 2)
            self.assertNotEqual(pids[0], pids[1])

    def test_should_stop_cancels_blocked_read_and_eof_auto_recovers(self):
        """验证 should_stop 快速中断读阻塞；验证 worker 意外 EOF 自动重连恢复。"""
        with tempfile.TemporaryDirectory(prefix="modot-b19-ocr-stop-") as td:
            hang_py = Path(td) / "hang_then_eof.py"
            counter_file = Path(td) / "cnt.txt"
            in_req_file = Path(td) / "in_req.flag"
            hang_py.write_text(
                "import json, sys, time\n"
                "from pathlib import Path\n"
                f"cf = Path({str(counter_file)!r})\n"
                f"rf = Path({str(in_req_file)!r})\n"
                "n = int(cf.read_text().strip()) + 1 if cf.is_file() else 1\n"
                "cf.write_text(str(n))\n"
                "sys.stdout.write(json.dumps({'ready': True, 'lang': 'en-US', 'langs': ['en-US']}) + '\\n')\n"
                "sys.stdout.flush()\n"
                "for raw in sys.stdin:\n"
                "    if not raw.strip(): continue\n"
                "    req = json.loads(raw)\n"
                "    if req.get('cmd') == 'quit': break\n"
                "    if n == 1:\n"
                "        rf.write_text('1')\n"
                "        time.sleep(20.0)\n"
                "    elif n == 2:\n"
                "        sys.exit(0)\n"
                "    else:\n"
                "        sys.stdout.write(json.dumps({'ok': True, 'lang': 'en-US', 'langs': ['en-US'], 'ms': 3, 'lines': [{'text': 'Recovered', 'bounds': [20, 20, 80, 20], 'words': [{'text': 'Recovered', 'bounds': [20, 20, 80, 20]}]}]}) + '\\n')\n"
                "        sys.stdout.flush()\n",
                encoding="utf-8",
            )
            worker = OCR.WindowsOcrWorker(read_timeout_sec=5.0, startup_timeout_sec=3.0)
            self.addCleanup(worker.close)
            png = _make_tiny_png()
            stop_ev = threading.Event()

            def _trigger_after_req():
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not in_req_file.is_file():
                    time.sleep(0.02)
                time.sleep(0.05)
                stop_ev.set()

            threading.Thread(target=_trigger_after_req, daemon=True).start()

            with patch.object(OCR, "IS_WINDOWS", True), \
                 patch.object(worker, "_ps_launch_candidates", return_value=[("test_py", [sys.executable, "-u", str(hang_py)])]):
                t0 = time.monotonic()
                r_cancel = worker.recognize_png(png, should_stop=stop_ev.is_set)
                self.assertFalse(r_cancel["ok"])
                self.assertEqual(r_cancel.get("errorCode"), "cancelled")
                self.assertTrue(r_cancel.get("ocrCancelled"))
                self.assertTrue(r_cancel.get("ocrRestarted"))
                self.assertLess(time.monotonic() - t0, 2.0)

                # 下一次调用：run 2 直接 EOF，内部自动重连到 run 3 成功返回
                r_eof_recover = worker.recognize_png(png)
                self.assertTrue(r_eof_recover["ok"], r_eof_recover)
                self.assertEqual(r_eof_recover["lines"][0]["text"], "Recovered")
                self.assertGreaterEqual(worker.restart_count, 2)


class PowerShellPolicyBlockFallbackTests(unittest.TestCase):
    def test_policy_block_classifier(self):
        for msg in (
            "PSSecurityException: running scripts is disabled on this system",
            "ExecutionPolicy restriction prevented execution",
            "ConstrainedLanguage mode denied WinRT invocation",
            "AppLocker blocked powershell.exe",
            "This program is blocked by group policy (1260)",
            "AccessDenied: Access is denied",
            "无法加载文件，因为在此系统上禁止运行脚本",
        ):
            self.assertTrue(OCR.is_powershell_policy_block(msg), msg)
        self.assertTrue(OCR.is_powershell_policy_block("", exc=PermissionError("Access is denied")))
        self.assertTrue(OCR.is_powershell_policy_block("", exc=FileNotFoundError("powershell not found")))
        self.assertFalse(OCR.is_powershell_policy_block("no_ocr_language"))

    def test_cascade_fallback_without_bypass_and_pwsh_and_tesseract(self):
        """验证 PowerShell 降级链：1) 去 Bypass 成功；2) pwsh 成功；3) Tesseract TSV 备用成功。"""
        png = _make_tiny_png()
        ok_ready = json.dumps({"ready": True, "lang": "en-US", "langs": ["en-US"]}) + "\n"
        ok_resp = json.dumps({"ok": True, "lang": "en-US", "langs": ["en-US"], "ms": 4, "lines": [{"text": "OK", "bounds": [20, 20, 30, 18], "words": [{"text": "OK", "bounds": [20, 20, 30, 18]}]}]}) + "\n"

        # 1) Bypass 被拦截 -> 无 Bypass 的 powershell 成功
        seen_cmds = []

        def popen_no_bypass(cmd, **kw):
            seen_cmds.append(list(cmd))
            if "-ExecutionPolicy" in cmd:
                return _FakePopen(stderr_lines=["PSSecurityException: ExecutionPolicy Bypass blocked\n"], returncode=1)
            return _FakePopen(stdout_lines=[ok_ready, ok_resp], returncode=0)

        w1 = OCR.WindowsOcrWorker(read_timeout_sec=1.0, startup_timeout_sec=1.0)
        with patch.object(OCR, "IS_WINDOWS", True), patch.object(OCR.subprocess, "Popen", side_effect=popen_no_bypass):
            r1 = w1.recognize_png(png)
            self.assertTrue(r1["ok"], r1)
            self.assertEqual(w1.status()["channel"], "powershell_default")
            self.assertEqual(len(seen_cmds), 2)
        w1.close()

        # 2) powershell 全部被拦截 -> pwsh 成功
        def popen_pwsh(cmd, **kw):
            if "pwsh" in str(cmd[0]).lower():
                return _FakePopen(stdout_lines=[ok_ready, ok_resp], returncode=0)
            return _FakePopen(stderr_lines=["blocked by group policy\n"], returncode=1)

        w2 = OCR.WindowsOcrWorker(read_timeout_sec=1.0, startup_timeout_sec=1.0)
        with patch.object(OCR, "IS_WINDOWS", True), \
             patch.object(OCR.shutil, "which", side_effect=lambda name: r"C:\Tools\pwsh.exe" if name == "pwsh" else None), \
             patch.object(OCR.subprocess, "Popen", side_effect=popen_pwsh):
            r2 = w2.recognize_png(png)
            self.assertTrue(r2["ok"], r2)
            self.assertEqual(w2.status()["channel"], "pwsh")
        w2.close()

        # 3) 所有 PowerShell 通道被拦截 -> Tesseract TSV 通道兜底成功
        tsv_out = (
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
            "5\t1\t1\t1\t1\t1\t20\t22\t68\t18\t95\tSettings\n"
        ).encode("utf-8")
        fake_run = subprocess.CompletedProcess(args=["tesseract"], returncode=0, stdout=tsv_out, stderr=b"")
        w3 = OCR.WindowsOcrWorker(read_timeout_sec=1.0, startup_timeout_sec=1.0)
        with patch.object(OCR, "IS_WINDOWS", True), \
             patch.object(OCR.shutil, "which", side_effect=lambda name: r"C:\Tools\tesseract.exe" if name == "tesseract" else None), \
             patch.object(OCR.subprocess, "Popen", side_effect=PermissionError("AppLocker blocked")), \
             patch.object(OCR.subprocess, "run", return_value=fake_run):
            r3 = w3.recognize_png(png)
            self.assertTrue(r3["ok"], r3)
            self.assertTrue(r3.get("ocrDegraded"))
            self.assertTrue(r3.get("ocrPolicyBlocked"))
            self.assertEqual(r3.get("ocrFallbackChannel"), "tesseract")
            self.assertEqual(r3["lines"][0]["text"], "Settings")
        w3.close()

        # 4) 所有 PowerShell 通道被拦截 -> 可插拔 fallback_ocr_fn 钩子兜底成功
        w4 = OCR.WindowsOcrWorker(
            read_timeout_sec=1.0,
            startup_timeout_sec=1.0,
            fallback_ocr_fn=lambda _png: {
                "ok": True,
                "lang": "custom-ocr",
                "ms": 2,
                "lines": [{"text": "HookedOK", "bounds": [20, 20, 80, 20], "words": [{"text": "HookedOK", "bounds": [20, 20, 80, 20]}]}],
            },
        )
        with patch.object(OCR, "IS_WINDOWS", True), \
             patch.object(OCR.shutil, "which", return_value=None), \
             patch.object(OCR.subprocess, "Popen", side_effect=PermissionError("AppLocker blocked")):
            r4 = w4.recognize_png(png)
            self.assertTrue(r4["ok"], r4)
            self.assertTrue(r4.get("ocrDegraded"))
            self.assertTrue(r4.get("ocrPolicyBlocked"))
            self.assertEqual(r4.get("ocrFallbackChannel"), "custom_fallback")
            self.assertEqual(r4["lines"][0]["text"], "HookedOK")
        w4.close()

    def test_policy_block_caches_degraded_notice_and_click_text_falls_back_to_uia(self):
        """全部外部 OCR 被组策略拦截时：缓存降级状态不再重复拉起失败进程，且 act_click_text 通过 UIA 控件降级成功点击。"""
        png = _make_tiny_png()
        spawn_calls = []

        def blocked_popen(cmd, **kw):
            spawn_calls.append(list(cmd))
            return _FakePopen(
                stderr_lines=["PSSecurityException: ExecutionPolicy blocked by group policy (AppLocker)\n"],
                returncode=1,
            )

        engine = DH.DesktopHelperEngine()
        self.addCleanup(engine.close)
        worker = OCR.WindowsOcrWorker(read_timeout_sec=1.0, startup_timeout_sec=1.0)
        engine._ocr = worker
        self.addCleanup(worker.close)

        with patch.object(OCR, "IS_WINDOWS", True), \
             patch.object(OCR.shutil, "which", return_value=None), \
             patch.object(OCR.subprocess, "Popen", side_effect=blocked_popen):
            r_first = worker.recognize_png(png)
            self.assertFalse(r_first["ok"])
            self.assertEqual(r_first.get("errorCode"), "ocr_policy_blocked")
            self.assertTrue(r_first.get("ocrDegraded"))
            self.assertTrue(r_first.get("ocrPolicyBlocked"))
            self.assertEqual(r_first.get("ocrFallbackChannel"), "uia_only")
            self.assertEqual(r_first.get("ocrNotice"), OCR.OCR_POLICY_DEGRADED_NOTICE)
            spawns_after_first = len(spawn_calls)
            self.assertEqual(spawns_after_first, 2)  # powershell_bypass + powershell_default

            # 后续重复调用直接命中缓存，绝不反复拉起 doomed 子进程
            for _ in range(4):
                r_cached = worker.recognize_png(png)
                self.assertTrue(r_cached.get("ocrPolicyBlocked"))
                self.assertEqual(r_cached.get("ocrFallbackChannel"), "uia_only")
            self.assertEqual(len(spawn_calls), spawns_after_first)

            # 在完全策略拦截下调用 act_click_text -> 优雅降级到 UIA 控件文字识别并成功点击！
            fake_cap = dict(ok=True, origWidth=600, origHeight=420, cropOrigin=[0, 0], _orig_png=png)
            fake_controls = [
                {"elementId": "el_0", "role": "Window", "name": "编辑器主窗口", "bounds": [100, 100, 600, 420], "offscreen": False},
                {"elementId": "el_1", "role": "Button", "name": "保存草稿", "bounds": [140, 180, 100, 32], "offscreen": False},
                {"elementId": "el_2", "role": "Button", "name": "导出 JSON", "bounds": [280, 180, 110, 32], "offscreen": False},
            ]
            clicked = []

            def fake_act_input(**kw):
                clicked.append(kw)
                return dict(ok=True, status="completed_by_host_input", inputOccupied=True, completedStepIndex=1, totalSteps=1)

            engine._snapshots["sv_orig"] = {"hwnd": 888, "controls": {}}
            with patch.object(DH, "IS_WINDOWS", True), \
                 patch.object(DH._user32, "IsWindow", return_value=1), \
                 patch.object(DH._user32, "IsIconic", return_value=0), \
                 patch.object(DH, "_window_rect", return_value=[100, 100, 600, 420]), \
                 patch.object(engine, "_capture_single_window_png", side_effect=lambda *a, **kw: dict(fake_cap)), \
                 patch.object(engine, "observe_window", return_value={"ok": True, "controls": fake_controls}), \
                 patch.object(engine, "act_input", side_effect=fake_act_input):
                res_click = engine.act_click_text(hwnd=888, text="保存草稿")
                self.assertTrue(res_click["ok"], res_click)
                self.assertTrue(res_click.get("ocrDegraded"))
                self.assertTrue(res_click.get("ocrPolicyBlocked"))
                self.assertTrue(res_click.get("uiaTextFallback"))
                self.assertEqual(res_click.get("textLocateSource"), "uia_text_fallback")
                self.assertEqual(res_click.get("ocrFallbackChannel"), "uia_only")
                self.assertEqual(res_click.get("ocrNotice"), OCR.OCR_POLICY_DEGRADED_NOTICE)
                # 屏幕坐标 [140, 180, 100, 32] - 窗口原点 (100, 100) => 相对框 [40, 80, 100, 32]，中心 [90, 96]
                self.assertEqual(res_click["relativeCenter"], [90, 96])
                self.assertEqual(clicked[-1]["steps"], [{"action": "click_at", "x": 90, "y": 96}])
                # 不得污染原 _snapshots
                self.assertEqual(list(engine._snapshots.keys()), ["sv_orig"])

                # 没有任何 UIA 控件时也诚实返回 ocr_policy_blocked + ocrNotice
                with patch.object(engine, "observe_window", return_value={"ok": True, "controls": []}):
                    res_empty = engine.act_click_text(hwnd=888, text="保存草稿")
                    self.assertFalse(res_empty["ok"])
                    self.assertEqual(res_empty.get("errorCode"), "ocr_policy_blocked")
                    self.assertTrue(res_empty.get("ocrDegraded"))
                    self.assertTrue(res_empty.get("uiaFallbackAttempted"))
                    self.assertEqual(res_empty.get("ocrNotice"), OCR.OCR_POLICY_DEGRADED_NOTICE)

    def test_click_text_timeout_propagates_without_false_uia_fallback(self):
        """OCR 读超时时 act_click_text 透传 ocrTimeout + ocrRestarted + ocr_read_timeout，不崩溃助手。"""
        engine = DH.DesktopHelperEngine()
        self.addCleanup(engine.close)
        fake_cap = dict(ok=True, origWidth=400, origHeight=300, cropOrigin=[0, 0], _orig_png=_make_tiny_png())
        timeout_res = dict(ok=False, ocrTimeout=True, ocrRestarted=True, ocrRestartCount=1, errorCode="ocr_read_timeout", error="timeout", lines=[])

        with patch.object(DH, "IS_WINDOWS", True), \
             patch.object(DH._user32, "IsWindow", return_value=1), \
             patch.object(DH._user32, "IsIconic", return_value=0), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 400, 300]), \
             patch.object(engine, "_capture_single_window_png", side_effect=lambda *a, **kw: dict(fake_cap)), \
             patch.object(engine._ocr, "recognize_png", return_value=timeout_res):
            res = engine.act_click_text(hwnd=888, text="确定")
            self.assertFalse(res["ok"])
            self.assertEqual(res.get("errorCode"), "ocr_read_timeout")
            self.assertTrue(res.get("ocrTimeout"))
            self.assertTrue(res.get("ocrRestarted"))

            sr = engine.act_scroll_read(hwnd=888, direction="up", pages=2)
            self.assertFalse(sr["ok"])
            self.assertEqual(sr.get("errorCode"), "ocr_read_timeout")
            self.assertTrue(sr.get("ocrTimeout"))
            self.assertTrue(sr.get("ocrRestarted"))

    def test_click_text_falls_back_to_snapshot_uia_controls_when_live_uia_empty(self):
        """当实时 observe_window 无控件而 _snapshots 已有控件时，仍能降级匹配并点击目标。"""
        engine = DH.DesktopHelperEngine()
        self.addCleanup(engine.close)
        fake_cap = dict(ok=True, origWidth=500, origHeight=360, cropOrigin=[0, 0], _orig_png=_make_tiny_png())
        blocked_res = dict(
            ok=False, errorCode="ocr_policy_blocked", error="blocked",
            ocrDegraded=True, ocrPolicyBlocked=True, ocrFallbackChannel="uia_only",
            ocrNotice=OCR.OCR_POLICY_DEGRADED_NOTICE, lines=[],
        )
        engine._snapshots["sv_cached_1"] = {
            "hwnd": 909,
            "controls": {
                "el_1": {"elementId": "el_1", "role": "Button", "name": "导出报告", "relBounds": [30, 50, 120, 30], "offscreen": False},
            },
            "windowBounds": [200, 100, 500, 360],
            "windowSize": [500, 360],
        }
        clicked = []
        with patch.object(DH, "IS_WINDOWS", True), \
             patch.object(DH._user32, "IsWindow", return_value=1), \
             patch.object(DH._user32, "IsIconic", return_value=0), \
             patch.object(DH, "_window_rect", return_value=[200, 100, 500, 360]), \
             patch.object(engine, "_capture_single_window_png", side_effect=lambda *a, **kw: dict(fake_cap)), \
             patch.object(engine._ocr, "recognize_png", return_value=blocked_res), \
             patch.object(engine, "observe_window", return_value={"ok": True, "controls": []}), \
             patch.object(engine, "act_input", side_effect=lambda **kw: (clicked.append(kw) or dict(ok=True, status="completed_by_host_input", inputOccupied=True, completedStepIndex=1, totalSteps=1))):
            res = engine.act_click_text(hwnd=909, text="导出报告", snapshot_version="sv_cached_1")
            self.assertTrue(res["ok"], res)
            self.assertTrue(res.get("ocrDegraded"))
            self.assertTrue(res.get("uiaTextFallback"))
            self.assertEqual(res["relativeCenter"], [90, 65])
            self.assertEqual(clicked[-1]["steps"], [{"action": "click_at", "x": 90, "y": 65}])


class M36FileLineLimitTests(unittest.TestCase):
    def test_all_m6_3_touched_files_stay_within_line_limits(self):
        limits = {
            "loop/desktop_ocr.py": 1500,
            "loop/desktop_ocr_worker.ps1": 1500,
            "loop/desktop_cu/ocr_actions.py": 1500,
            "tests/test_desktop_b19_ocr_resilience.py": 1000,
        }
        for rel, cap in limits.items():
            path = ROOT / rel
            self.assertTrue(path.is_file(), f"Missing file: {rel}")
            count = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(count, cap, f"{rel} has {count} lines, exceeding M3-6 cap {cap}")


if __name__ == "__main__":
    unittest.main()
