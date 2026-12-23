#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""外部真实 Chrome 后台两封假邮件（含长单段正文与分页续读）+ Win32 模拟焦点局部遮挡/最小化实测脚本。

验证覆盖：
    1. 普通真实 Chrome（不传 --force-renderer-accessibility / 调试端口，保持后台态）：
       - 邮件 1（短正文）与邮件 2（280+ 汉字加长单段正文，核对码位于段尾）；
       - 严格仅从 contentText 核对两条独有编号（不混拼 controls[].name），并确认 contentTextSource="uia_document_tree"；
       - 分页续读对照（max_text_chars=220）：确认返回 contentTextComplete=False、contentTextHasMore=True、
         contentTextTruncatedReasons=["slice_limit"]，再用 contentTextNextOffset 续读后半段精准命中末尾核对码；
    2. 原生 Win32 透明穿透模拟焦点（_Win32FocusOverlay）：
       - 并排零干扰（焦点、光标、B 窗输入完整无损）；
       - 局部遮挡动态实测（不重绘 A，仅将前台窗口 B 移到只盖住按钮中心而保留左边缘露出）：
         核对 120ms 定时器自动隐藏顶层浮层（IsWindowVisible=False, overlayVisibility="occluded"），
         移开 B 后自动恢复可见（IsWindowVisible=True, overlayVisibility="visible"）；
       - 最小化窗口能力诚实声明：list_targets 返回 canObserve=False, canUiaControl=False, unavailableReason="window_minimized"；
       - PrintWindow 单窗抓图零污染（开/关浮层截图 SHA-256 逐字节一致）；
    3. 退出码严格要求 Win32 与外部 Chrome 两组全部 ok 才返回 0。
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop.desktop_backend import HostDesktopBackend

_user32 = ctypes.windll.user32
try:
    _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    pass

CODE_1 = "MODOT_MAIL_ALPHA_2026_901"
CODE_2 = "MODOT_MAIL_BETA_2026_774"

# 第二封刻意插入超过 280 个中文字符与标点的长单段项目进展，核对码放在段尾（严卡 200 字静默截断）
LONG_PROGRESS_PREFIX = (
    "第二封邮件长正文测试：本周项目组完成了桌面通道能力拆分、内置多标签独立生命周期管理、"
    "以及外部浏览器文档树完整正文提取联调。期间共排查了四个高优先级边界场景，包括多页并存时切换面板"
    "绝不销毁原标签及其隔离存储、局部前景窗口遮挡目标按钮中心时立刻隐藏置顶透明标记层并回退至悬浮卡上次画面、"
    "无名密码输入框屏蔽名称与明文值回传、以及后台任务交回路由仅限人工等待记录以杜绝误触发文件监控等待。"
    "同时针对较长单段正文在控件列表精简摘要与完整正文读取之间做了职责分离，确保段尾核心信息绝不会在两百字处被静默裁断。"
    "以下为本段末尾的最终验收核对码："
)

MAIL_HTML = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>Modot Mock Mail Inbox</title>
<style>
  body {{ font-family: "Segoe UI", sans-serif; margin: 20px; background: #18181b; color: #f4f4f5; }}
  .row {{ margin: 8px 0; }}
  button {{ padding: 8px 14px; font-size: 14px; cursor: pointer; }}
  #body {{ margin-top: 18px; padding: 14px; border: 1px solid #3f3f46; min-height: 80px; line-height: 1.5; }}
</style>
</head>
<body>
  <h1>收件箱（2 封未读）</h1>
  <div role="list" aria-label="邮件列表">
    <div class="row">
      <button id="mail-1" type="button" onclick="openMail(1)">季度研发周报 #1</button>
    </div>
    <div class="row">
      <button id="mail-2" type="button" onclick="openMail(2)">客户验收反馈 #2（长正文）</button>
    </div>
  </div>
  <main id="body" aria-live="polite">
    <p id="mail-content">请点击上方邮件查看正文。</p>
  </main>
  <input id="subject" aria-label="ProbeSubject"/>
  <select id="folder" size="2"><option selected>RedFolder</option><option>BlueFolder</option></select>
  <a id="details" href="#body">ProbeDetail</a>
  <p id="proof"></p>
  <script>
    const subject = document.querySelector('#subject'), folder = document.querySelector('#folder');
    let clicks = 0, edits = 0, links = 0;
    function proof() {{
      document.querySelector('#proof').textContent =
        [clicks, edits, subject.value, folder.selectedIndex, links].join('|');
    }}
    subject.oninput = () => {{ edits++; proof(); }};
    folder.onchange = proof;
    document.querySelector('#details').onclick = () => {{ links++; proof(); }};
    const BODIES = {{
      1: "第一封邮件短正文：已完成内置浏览器与模拟焦点联调，验收核对码：{CODE_1}。",
      2: {json.dumps(LONG_PROGRESS_PREFIX + CODE_2 + "。", ensure_ascii=False)}
    }};
    function openMail(idx) {{
      clicks++;
      proof();
      document.getElementById("mail-content").textContent = BODIES[idx];
      document.title = "Modot Mock Mail - 邮件 #" + idx;
    }}
  </script>
</body>
</html>
"""


class _POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


def _cursor_pos() -> tuple[int, int]:
    pt = _POINT()
    _user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def _point_owner_root(px: int, py: int) -> int:
    h = int(_user32.WindowFromPoint(wt.POINT(int(px), int(py))) or 0)
    if not h:
        return 0
    return int(_user32.GetAncestor(h, 2) or h)


def _find_chrome() -> str | None:
    cands = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    for p in cands:
        if p.is_file():
            return str(p)
    return None


def _start_mail_server() -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            raw = MAIL_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}/inbox"


def _spawn_win32_pair(tmp_dir: Path) -> tuple[subprocess.Popen, dict]:
    ready = tmp_dir / "pair_ready.json"
    cmd_file = tmp_dir / "pair_cmd.txt"
    script = tmp_dir / "pair_win.py"
    script.write_text(
        "import ctypes, ctypes.wintypes as wt, json, sys\n"
        "from pathlib import Path\n"
        "try:\n"
        "    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))\n"
        "except Exception:\n"
        "    pass\n"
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
        "u.SetForegroundWindow.argtypes = [wt.HWND]\n"
        "u.SetFocus.argtypes = [wt.HWND]\n"
        "u.MoveWindow.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.BOOL]\n"
        "u.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, ctypes.c_void_p]\n"
        "u.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]\n"
        "k.GetModuleHandleW.argtypes = [wt.LPCWSTR]\n"
        "k.GetModuleHandleW.restype = wt.HMODULE\n"
        "class WNDCLASSW(ctypes.Structure):\n"
        "    _fields_ = [('style', wt.UINT), ('lpfnWndProc', WNDPROC), ('cbClsExtra', ctypes.c_int),\n"
        "                ('cbWndExtra', ctypes.c_int), ('hInstance', wt.HINSTANCE), ('hIcon', wt.HICON),\n"
        "                ('hCursor', wt.HANDLE), ('hbrBackground', wt.HBRUSH), ('lpszMenuName', wt.LPCWSTR),\n"
        "                ('lpszClassName', wt.LPCWSTR)]\n"
        "cnt = [0]\n"
        "lbl = [0]\n"
        "h_a_ref = [0]\n"
        "h_b_ref = [0]\n"
        "h_bed_ref = [0]\n"
        "cmd_path = Path(sys.argv[2])\n"
        "last_cmd = ['']\n"
        "def wp_a(h, m, wp, lp):\n"
        "    if m == 0x0111 and (wp & 0xFFFF) == 101:\n"
        "        cnt[0] += 1\n"
        "        u.SetWindowTextW(lbl[0], 'CLICKED=' + str(cnt[0]))\n"
        "        return 0\n"
        "    if m == 0x0002:\n"
        "        u.PostQuitMessage(0)\n"
        "        return 0\n"
        "    return u.DefWindowProcW(h, m, wp, lp)\n"
        "losses = [0]\n"
        "def wp_b(h, m, wp, lp):\n"
        "    if m == 0x111 and lp == h_bed_ref[0] and wp >> 16 in (0x100, 0x200):\n"
        "        u.SetPropW(h, 'ModotEditFocused', int(wp >> 16 == 0x100))\n"
        "    # 即使在两次查询之间短暂失去前台或编辑焦点，也要留下证据。\n"
        "    if (m == 6 and (wp & 0xffff) == 0) or (m == 0x111 and lp == h_bed_ref[0] and wp >> 16 == 0x200):\n"
        "        losses[0] += 1\n"
        "        u.SetPropW(h, 'ModotFocusLosses', losses[0])\n"
        "    if m == 0x0113:\n"
        "        if cmd_path.is_file():\n"
        "            txt = cmd_path.read_text(encoding='utf-8').strip()\n"
        "            if txt and txt != last_cmd[0]:\n"
        "                last_cmd[0] = txt\n"
        "                parts = txt.split('|')\n"
        "                op = parts[0]\n"
        "                if op == 'move_a':\n"
        "                    u.MoveWindow(h_a_ref[0], int(parts[1]), int(parts[2]), 480, 300, True)\n"
        "                elif op == 'move_b':\n"
        "                    u.MoveWindow(h_b_ref[0], int(parts[1]), int(parts[2]), 480, 340, True)\n"
        "                    u.SetForegroundWindow(h_b_ref[0])\n"
        "                elif op == 'uncover_a':\n"
        "                    u.MoveWindow(h_b_ref[0], 980, 100, 460, 300, True)\n"
        "                    u.SetForegroundWindow(h_b_ref[0])\n"
        "                elif op == 'min_a':\n"
        "                    u.ShowWindow(h_a_ref[0], 6)\n"
        "                elif op == 'restore_a':\n"
        "                    u.ShowWindow(h_a_ref[0], 9)\n"
        "                    u.SetForegroundWindow(h_b_ref[0])\n"
        "                elif op == 'focus_b':\n"
        "                    u.SetForegroundWindow(h_b_ref[0])\n"
        "                    u.SetFocus(h_bed_ref[0])\n"
        "                elif op == 'type_b':\n"
        "                    for ch in parts[1]:\n"
        "                        u.SendMessageW(h_bed_ref[0], 0x0102, ord(ch), 0)\n"
        "    if m == 0x0002:\n"
        "        u.PostQuitMessage(0)\n"
        "        return 0\n"
        "    return u.DefWindowProcW(h, m, wp, lp)\n"
        "cb_a = WNDPROC(wp_a)\n"
        "cb_b = WNDPROC(wp_b)\n"
        "hinst = k.GetModuleHandleW(None)\n"
        "wc_a = WNDCLASSW(0, cb_a, 0, 0, hinst, None, None, 6, None, 'ModotFocusA')\n"
        "wc_b = WNDCLASSW(0, cb_b, 0, 0, hinst, None, None, 6, None, 'ModotFocusB')\n"
        "u.RegisterClassW(ctypes.byref(wc_a))\n"
        "u.RegisterClassW(ctypes.byref(wc_b))\n"
        "h_a = u.CreateWindowExW(0, 'ModotFocusA', 'Modot Focus Target A', 0x00CF0000, 100, 120, 480, 300, None, None, hinst, None)\n"
        "lbl[0] = u.CreateWindowExW(0, 'STATIC', 'CLICKED=0', 0x50000000, 24, 24, 240, 28, h_a, wt.HMENU(100), hinst, None)\n"
        "u.CreateWindowExW(0, 'BUTTON', '确认执行', 0x50000000, 24, 70, 200, 44, h_a, wt.HMENU(101), hinst, None)\n"
        "u.CreateWindowExW(0x200, 'EDIT', '', 0x50800000, 24, 134, 340, 32, h_a, wt.HMENU(102), hinst, None)\n"
        "h_b = u.CreateWindowExW(0, 'ModotFocusB', 'User Active Editor B', 0x00CF0000, 980, 100, 460, 300, None, None, hinst, None)\n"
        "h_bed = u.CreateWindowExW(0x200, 'EDIT', '', 0x50800000, 24, 24, 380, 36, h_b, wt.HMENU(201), hinst, None)\n"
        "h_a_ref[0], h_b_ref[0], h_bed_ref[0] = h_a, h_b, h_bed\n"
        "u.ShowWindow(h_a, 5)\n"
        "u.UpdateWindow(h_a)\n"
        "u.ShowWindow(h_b, 5)\n"
        "u.UpdateWindow(h_b)\n"
        "u.SetForegroundWindow(h_b)\n"
        "u.SetFocus(h_bed)\n"
        "u.SetTimer(h_b, 1, 40, None)\n"
        "Path(sys.argv[1]).write_text(json.dumps({'a': h_a, 'b': h_b}), encoding='utf-8')\n"
        "msg = wt.MSG()\n"
        "while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:\n"
        "    u.TranslateMessage(ctypes.byref(msg))\n"
        "    u.DispatchMessageW(ctypes.byref(msg))\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen([sys.executable, str(script), str(ready), str(cmd_file)])
    for _ in range(100):
        if ready.is_file():
            return proc, json.loads(ready.read_text(encoding="utf-8"))
        time.sleep(0.05)
    proc.kill()
    raise RuntimeError("Win32 pair failed to start")


def _losses(editor: int) -> int:
    return int(_user32.GetPropW(editor, "ModotFocusLosses") or 0)


def _arrange_test_windows(editor: int, target: int, cmd_file: Path):
    """等待 B 真正在前台，测试目标紧随其后。运行中不再帮 B 恢复前台。"""
    deadline = time.monotonic() + 60
    while _user32.GetForegroundWindow() != editor:
        if time.monotonic() >= deadline:
            raise RuntimeError("请在测试准备时激活 User Active Editor B 后重新运行")
        time.sleep(0.05)
    # SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE。只调整两扇测试窗口的相对顺序。
    if not _user32.SetWindowPos(target, editor, 0, 0, 0, 0, 0x13):
        raise ctypes.WinError()
    cmd_file.write_text(f"focus_b|{target}", encoding="utf-8")
    while not _user32.GetPropW(editor, "ModotEditFocused"):
        if time.monotonic() >= deadline:
            raise RuntimeError("B 输入框未获得焦点")
        time.sleep(0.05)


def test_win32_simulated_focus(backend: HostDesktopBackend, tmp_dir: Path, hwnds: dict) -> dict:
    cmd_file = tmp_dir / "pair_cmd.txt"
    h_a = int(hwnds["a"])
    h_b = int(hwnds["b"])
    a_id = f"win:{h_a:x}"
    b_id = f"win:{h_b:x}"
    _arrange_test_windows(h_b, h_a, cmd_file)

    fg_before = int(_user32.GetForegroundWindow() or 0)
    losses = _losses(h_b)
    cur_before = _cursor_pos()

    base_obs = backend.observe(a_id, capture="window")
    btn = next((c for c in base_obs.get("controls") or [] if c.get("name") == "确认执行"), None)
    edit = next((c for c in base_obs.get("controls") or [] if c.get("role") == "Edit"), None)
    assert btn and edit, f"未读到目标控件: {base_obs}"

    # 1. 并排模拟焦点 + 非侵入点击与填值，同时 B 连续收字
    ov_prep = backend.focus(a_id, dict(stage="preparing", label="准备点击 确认执行", elementBounds=btn["bounds"]))
    cmd_file.write_text("type_b|12345", encoding="utf-8")
    time.sleep(0.12)
    r_click = backend.act(a_id, action="invoke", snapshot_version=base_obs["snapshotVersion"], element_id=btn["elementId"])
    ov_acted = backend.focus(a_id, dict(stage="acted", label="已点击 确认执行", elementBounds=btn["bounds"], pulse=True))
    r_edit = backend.act(a_id, action="set_value", snapshot_version=base_obs["snapshotVersion"], element_id=edit["elementId"], value="模拟焦点验收")
    ov_ver = backend.focus(a_id, dict(stage="verified", label="已确认写入", elementBounds=edit["bounds"]))
    cmd_file.write_text("type_b|67890", encoding="utf-8")
    time.sleep(0.12)

    obs_b = backend.observe(b_id, capture="none")
    b_text = next((c.get("value") for c in obs_b.get("controls") or [] if c.get("role") == "Edit"), "")
    fg_after = int(_user32.GetForegroundWindow() or 0)
    losses = _losses(h_b) - losses
    cur_after = _cursor_pos()
    cursor_delta = abs(cur_after[0] - cur_before[0]) + abs(cur_after[1] - cur_before[1])

    # 2. 移动 A 到新坐标，确认模拟焦点跟随
    cmd_file.write_text("move_a|180|160", encoding="utf-8")
    time.sleep(0.22)
    obs_moved = backend.observe(a_id, capture="none")
    moved_btn = next((c for c in obs_moved.get("controls") or [] if c.get("name") == "确认执行"), None) or btn
    bx, by, bw, bh = [int(v) for v in moved_btn["bounds"]]
    ov_moved = backend.focus(a_id, dict(stage="acted", label="局部遮挡待测按钮", elementBounds=moved_btn["bounds"]))
    time.sleep(0.18)
    state_before_partial = backend._dispatch("get_focus_overlay_state", {}, timeout=3.0)

    # 3. Spec 4 硬实测：不重新绘制 A，只把前台窗口 B 移到仅盖住按钮中心（保留按钮左侧露出！）
    center_x = bx + bw // 2
    center_y = by + bh // 2
    left_edge_x = bx + 8
    partial_b_x = center_x - 24  # 盖住按钮中心，同时让 left_edge_x 仍属于 A！
    cmd_file.write_text(f"move_b|{partial_b_x}|{by - 40}", encoding="utf-8")
    time.sleep(0.32)  # 等 120ms 后台定时器自主检测到局部遮挡并隐藏浮层，不重新调 focus()！
    owner_center_partial = _point_owner_root(center_x, center_y)
    owner_left_partial = _point_owner_root(left_edge_x, center_y)
    state_during_partial = backend._dispatch("get_focus_overlay_state", {}, timeout=3.0)

    # 4. 移开 B（仍不重新调 focus()）-> 核对 120ms 定时器自动恢复浮层可见！
    cmd_file.write_text("uncover_a", encoding="utf-8")
    time.sleep(0.32)
    state_after_uncover = backend._dispatch("get_focus_overlay_state", {}, timeout=3.0)

    # 5. 最小化 A：核对 list_targets 诚实声明 canObserve=False/canUiaControl=False，且浮层自动隐藏
    cmd_file.write_text("min_a", encoding="utf-8")
    time.sleep(0.32)
    state_when_min = backend._dispatch("get_focus_overlay_state", {}, timeout=3.0)
    listed_min = backend.list_targets(query="Modot Focus Target A", include_minimized=True)
    min_row = next((t for t in listed_min if t.get("targetId") == a_id), {})

    # 恢复 A
    cmd_file.write_text("restore_a", encoding="utf-8")
    time.sleep(0.28)
    ov_restored = backend.focus(a_id, dict(stage="observing", label="恢复后重新观测"))
    ov_cleared = backend.focus("", dict(clear=True))

    # 6. 抓图零污染对比（同内容：开浮层 vs 关浮层 SHA-256 逐字节一致）
    obs_clean = backend.observe(a_id, capture="window")
    clean_hash = (obs_clean.get("image") or {}).get("hash")
    backend.focus(a_id, dict(stage="acted", label="抓图对比", elementBounds=moved_btn["bounds"], pulse=True))
    time.sleep(0.12)
    obs_with_ov = backend.observe(a_id, capture="window")
    ov_hash = (obs_with_ov.get("image") or {}).get("hash")
    backend.focus("", dict(clear=True))

    return dict(
        ok=bool(
            ov_prep.get("overlayVisibility") == "visible"
            and ov_acted.get("overlayVisibility") == "visible"
            and ov_ver.get("overlayVisibility") == "visible"
            and r_click.get("ok")
            and r_edit.get("ok")
            and r_edit.get("valueMatched")
            and b_text == "1234567890"
            and fg_after == fg_before == h_b
            and losses == 0
            and cursor_delta == 0
            and ov_moved.get("overlayVisibility") == "visible"
            and state_before_partial.get("isWindowVisible") is True
            and owner_center_partial == h_b
            and owner_left_partial == h_a
            and state_during_partial.get("overlayVisibility") == "occluded"
            and state_during_partial.get("isWindowVisible") is False
            and state_after_uncover.get("overlayVisibility") == "visible"
            and state_after_uncover.get("isWindowVisible") is True
            and state_when_min.get("overlayVisibility") == "minimized"
            and state_when_min.get("isWindowVisible") is False
            and min_row.get("canObserve") is False
            and min_row.get("canUiaControl") is False
            and min_row.get("unavailableReason") == "window_minimized"
            and ov_restored.get("overlayVisibility") == "visible"
            and ov_cleared.get("cleared") is True
            and bool(clean_hash)
            and clean_hash == ov_hash
        ),
        focusStolen=(fg_after != fg_before or losses != 0),
        editorInitiallyForeground=(fg_before == h_b),
        focusLossEvents=losses,
        cursorDeltaPx=cursor_delta,
        editorBText=b_text,
        partialOcclusionProbe=dict(
            buttonBounds=moved_btn["bounds"],
            centerOwnedByB=(owner_center_partial == h_b),
            leftEdgeStillOwnedByA=(owner_left_partial == h_a),
            beforePartialVisible=state_before_partial.get("isWindowVisible"),
            duringPartialVisibility=state_during_partial.get("overlayVisibility"),
            duringPartialWindowVisible=state_during_partial.get("isWindowVisible"),
            afterUncoverVisibility=state_after_uncover.get("overlayVisibility"),
            afterUncoverWindowVisible=state_after_uncover.get("isWindowVisible"),
        ),
        minimizedCapabilities=dict(
            overlayVisibility=state_when_min.get("overlayVisibility"),
            windowVisible=state_when_min.get("isWindowVisible"),
            canObserve=min_row.get("canObserve"),
            canUiaControl=min_row.get("canUiaControl"),
            unavailableReason=min_row.get("unavailableReason"),
        ),
        captureExcludedOverlay=(bool(clean_hash) and clean_hash == ov_hash),
    )


def _chrome_form(backend: HostDesktopBackend, target: str) -> dict:
    receipts = []
    for name, action, value in (
        ("ProbeSubject", "set_value", "First draft"),
        ("ProbeSubject", "set_value", "第二次填写"),
        ("BlueFolder", "select", ""),
        ("ProbeDetail", "invoke", ""),
    ):
        obs = backend.observe(target, capture="none", max_nodes=180)
        element = next((c for c in obs.get("controls", []) if c.get("name") == name), None)
        if not element:
            return dict(ok=False, missing=name)
        marker = backend.focus(target, dict(stage="preparing", label=name, elementBounds=element["bounds"]))
        result = backend.act(target, action=action, snapshot_version=obs["snapshotVersion"],
                             element_id=element["elementId"], value=value)
        receipts.append(dict(
            action=action, ok=result.get("ok"), verifiedValue=result.get("verifiedValue"),
            matched=not value or (result.get("valueMatched") and result.get("verifiedValue") == value),
            foregroundChanged=result.get("focusStolenByApp"), marker=marker.get("overlayVisibility"),
        ))
    # 从页面独立回读，验证两次点击、两次填写、选项与链接。轮询只读，不补发操作。
    deadline = time.monotonic() + 3
    while True:
        page = backend.observe(target, capture="none", max_nodes=180)
        confirmed = "2|2|第二次填写|1|1" in (page.get("contentText") or "")
        if confirmed or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    backend.focus("", dict(clear=True))
    return dict(ok=confirmed and all(r["ok"] and r["matched"] and not r["foregroundChanged"]
                                     and r["marker"] == "visible" for r in receipts),
                pageConfirmed=confirmed, receipts=receipts)


def test_external_chrome_background_mail(backend: HostDesktopBackend, tmp_dir: Path, hwnds: dict, mail_url: str) -> dict:
    chrome_exe = _find_chrome()
    if not chrome_exe:
        return dict(ok=False, skipped=True, reason="chrome_not_installed")

    profile_dir = tmp_dir / "chrome-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd_file = tmp_dir / "pair_cmd.txt"

    chrome_proc = subprocess.Popen(
        [
            chrome_exe,
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--new-window",
            "--window-position=40,60",
            "--window-size=860,640",
            mail_url,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    stop = threading.Event()
    try:
        target = None
        for _ in range(80):
            targets = backend.list_targets(query="Modot Mock Mail", include_minimized=True)
            target = next((t for t in targets if t.get("isExternalBrowser") and t["pid"] == chrome_proc.pid), None)
            if target:
                break
            time.sleep(0.2)
        if not target:
            return dict(ok=False, reason="chrome_window_not_found")

        bounds = target["bounds"]
        # 让编辑器盖住浏览器右缘。只看前台句柄会漏掉不取键盘焦点的窗口置前。
        bx, by = bounds["x"] + bounds["w"] - 100, bounds["y"] + 80
        cmd_file.write_text(f"move_b|{bx}|{by}", encoding="utf-8")
        time.sleep(0.2)
        _arrange_test_windows(hwnds["b"], target["hwnd"], cmd_file)

        fg_before = int(_user32.GetForegroundWindow() or 0)
        losses = _losses(hwnds["b"])
        covered = _point_owner_root(bx + 50, by + 90) == hwnds["b"]
        raised = threading.Event()

        def monitor_overlap():
            while not stop.wait(0.005):
                if _point_owner_root(bx + 50, by + 90) == target["hwnd"]:
                    raised.set()

        watcher = threading.Thread(target=monitor_overlap, daemon=True)
        watcher.start()
        cur_before = _cursor_pos()
        chrome_id = target["targetId"]

        # 标题栏先于网页控件树出现，等到邮件按钮可读再开始操作。
        deadline = time.monotonic() + 8
        while True:
            obs0 = backend.observe(chrome_id, capture="none", max_nodes=180)
            if any("季度研发周报 #1" in c.get("name", "") for c in obs0.get("controls", [])):
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        controls0 = obs0.get("controls") or []
        m1 = next((c for c in controls0 if "季度研发周报 #1" in (c.get("name") or "")), None)
        m2 = next((c for c in controls0 if "客户验收反馈 #2" in (c.get("name") or "")), None)

        act1 = obs1 = act2 = obs2 = obs2_page1 = obs2_page2 = None
        code1_in_content = False
        code2_in_content = False
        paged_trunc_honest = False
        paged_code2_in_second = False
        focus_stolen = False

        if m1:
            act1 = backend.act(chrome_id, action="invoke", snapshot_version=obs0["snapshotVersion"], element_id=m1["elementId"])
            time.sleep(0.25)
            obs1 = backend.observe(chrome_id, capture="none", max_nodes=180)
            # 严格只核对 contentText，绝不拿 controls[].name 凑数！
            code1_in_content = CODE_1 in (obs1.get("contentText") or "")
            if int(_user32.GetForegroundWindow() or 0) != fg_before:
                focus_stolen = True

            m2_latest = next((c for c in (obs1.get("controls") or []) if "客户验收反馈 #2" in (c.get("name") or "")), None) or m2
            if m2_latest:
                act2 = backend.act(chrome_id, action="invoke", snapshot_version=obs1["snapshotVersion"], element_id=m2_latest["elementId"])
                time.sleep(0.25)
                # 1. 默认 6000 字符窗口读加长单段邮件（280+ 字）-> 必须完整拿到末尾 CODE_2 且 contentTextComplete=True
                obs2 = backend.observe(chrome_id, capture="none", max_nodes=180)
                code2_in_content = CODE_2 in (obs2.get("contentText") or "")
                # 2. 故意限制 max_text_chars=220 验证截断诚实声明 + text_offset 分页续读后文
                obs2_page1 = backend.observe(chrome_id, capture="none", max_nodes=180, text_offset=0, max_text_chars=220)
                if (
                    obs2_page1.get("contentTextComplete") is False
                    and obs2_page1.get("contentTextHasMore") is True
                    and "slice_limit" in (obs2_page1.get("contentTextTruncatedReasons") or [])
                    and obs2_page1.get("contentTextNextOffset")
                ):
                    paged_trunc_honest = True
                    obs2_page2 = backend.observe(
                        chrome_id,
                        capture="none",
                        max_nodes=180,
                        text_offset=int(obs2_page1["contentTextNextOffset"]),
                        max_text_chars=600,
                    )
                    paged_code2_in_second = CODE_2 in (obs2_page2.get("contentText") or "")
                if int(_user32.GetForegroundWindow() or 0) != fg_before:
                    focus_stolen = True

        form = _chrome_form(backend, chrome_id)
        stop.set()
        watcher.join()
        losses = _losses(hwnds["b"]) - losses
        cur_after = _cursor_pos()
        cursor_delta = abs(cur_after[0] - cur_before[0]) + abs(cur_after[1] - cur_before[1])

        return dict(
            ok=bool(
                obs0.get("ok")
                and m1 is not None
                and m2 is not None
                and code1_in_content
                and code2_in_content
                and (obs2 or {}).get("contentTextSource") == "uia_document_tree"
                and (obs2 or {}).get("contentTextComplete") is True
                and paged_trunc_honest
                and paged_code2_in_second
                and form["ok"]
                and fg_before == hwnds["b"] == _user32.GetForegroundWindow()
                and losses == 0 and covered and not raised.is_set()
                and not focus_stolen
                and cursor_delta == 0
            ),
            chromeExe=chrome_exe,
            initialObserve=dict(
                ok=obs0.get("ok"),
                documentFound=obs0.get("documentFound"),
                webContentControlCount=obs0.get("webContentControlCount"),
                elapsedMs=obs0.get("elapsedMs"),
                mail1RowFound=m1 is not None,
                mail2RowFound=m2 is not None,
                initialHadCodes=(CODE_1 in (obs0.get("contentText") or "") or CODE_2 in (obs0.get("contentText") or "")),
            ),
            mail1Short=dict(
                ok=bool(act1 and act1.get("ok")),
                code1InContentText=code1_in_content,
                contentTextLength=(obs1 or {}).get("contentTextLength"),
            ),
            mail2LongSingleParagraph=dict(
                ok=bool(act2 and act2.get("ok")),
                code2InContentText=code2_in_content,
                contentTextLength=(obs2 or {}).get("contentTextLength"),
                contentTextComplete=(obs2 or {}).get("contentTextComplete"),
                contentTextSource=(obs2 or {}).get("contentTextSource"),
                pagedTruncationHonest=paged_trunc_honest,
                pagedPage1Reasons=(obs2_page1 or {}).get("contentTextTruncatedReasons"),
                pagedPage2HitCode2=paged_code2_in_second,
            ),
            form=form,
            editorInitiallyForeground=fg_before == hwnds["b"],
            focusLossEvents=losses,
            initiallyCovered=covered,
            chromeRaised=raised.is_set(),
            focusStolenByChrome=focus_stolen or losses != 0,
            cursorDeltaPx=cursor_delta,
        )
    finally:
        stop.set()
        try:
            chrome_proc.terminate()
            chrome_proc.wait(timeout=3)
        except Exception:
            try:
                chrome_proc.kill()
            except Exception:
                pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="", help="可选：JSON 实测回执写盘路径")
    args = parser.parse_args()

    tmp_dir = Path(tempfile.mkdtemp(prefix="modot-chrome-focus-verify-"))
    srv, mail_url = _start_mail_server()
    pair_proc, hwnds = _spawn_win32_pair(tmp_dir)
    backend = HostDesktopBackend(python_exe=sys.executable)
    try:
        time.sleep(0.25)
        focus_res = test_win32_simulated_focus(backend, tmp_dir, hwnds)
        chrome_res = test_external_chrome_background_mail(backend, tmp_dir, hwnds, mail_url)
        summary = dict(win32SimulatedFocus=focus_res, externalChromeBackgroundMail=chrome_res)
        text = json.dumps(summary, ensure_ascii=False, indent=2)
        if args.output:
            Path(args.output).write_text(text, encoding="utf-8")
        print(text)
        # 严格同时要求两组实测全部通过才返回 0
        return 0 if (focus_res.get("ok") and chrome_res.get("ok")) else 1
    finally:
        backend.close()
        try:
            pair_proc.kill()
            pair_proc.wait(timeout=2)
        except Exception:
            pass
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
