"""Modot Computer Use（Windows）真实活动桌面实测脚本。

用途：
    1. 默认模式（无需人工干预，~3 秒）：
       在屏幕上并排打开「左侧目标应用」和「右侧用户编辑器」两个原生 Win32 窗口，
       保持右侧编辑器处于焦点并预设剪贴板守卫值，通过 `HostDesktopBackend`（原生 COM CUIAutomation8 +
       PrintWindow）后台操作左侧窗口（抓单窗图、语义点击、写入中文文件名），同步采样前台焦点、
       鼠标光标位置、剪贴板内容和两侧窗口最终状态，输出结构化 JSON 实测证据。
    2. 交互物理刹车模式（加 `--with-physical-brake`）：
       额外发起一段 4 秒缓动 `SendInput` 轨迹，请测试者轻动实体鼠标或按一下 `Esc`，
       实测 `WH_MOUSE_LL`/`WH_KEYBOARD_LL` 底层钩子刹车是否立即返回 `reclaimedByUser=true`。

用法：
    python tools/verify_computer_use_active_desktop.py
    python tools/verify_computer_use_active_desktop.py --with-physical-brake
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop.desktop_backend import HostDesktopBackend

_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32


class _POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


def _cursor_pos() -> tuple[int, int]:
    pt = _POINT()
    _user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def _clipboard_set_text(text: str) -> bool:
    if not _user32.OpenClipboard(None):
        return False
    try:
        _user32.EmptyClipboard()
        raw = (text + "\x00").encode("utf-16-le")
        _kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
        _kernel32.GlobalAlloc.restype = wt.HGLOBAL
        _kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
        _kernel32.GlobalLock.restype = ctypes.c_void_p
        _kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
        _user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
        _user32.SetClipboardData.restype = wt.HANDLE
        h = _kernel32.GlobalAlloc(0x0042, len(raw))
        if not h:
            return False
        ptr = _kernel32.GlobalLock(h)
        ctypes.memmove(ptr, raw, len(raw))
        _kernel32.GlobalUnlock(h)
        return bool(_user32.SetClipboardData(13, h))  # CF_UNICODETEXT
    finally:
        _user32.CloseClipboard()


def _clipboard_get_text() -> str:
    if not _user32.OpenClipboard(None):
        return ""
    try:
        _user32.GetClipboardData.argtypes = [wt.UINT]
        _user32.GetClipboardData.restype = wt.HANDLE
        _kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
        _kernel32.GlobalLock.restype = ctypes.c_void_p
        _kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
        h = _user32.GetClipboardData(13)
        if not h:
            return ""
        ptr = _kernel32.GlobalLock(h)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            _kernel32.GlobalUnlock(h)
    finally:
        _user32.CloseClipboard()


def _spawn_side_by_side_windows(tmp_dir: Path) -> tuple[subprocess.Popen, dict]:
    ready_file = tmp_dir / "sbs_ready.json"
    script_file = tmp_dir / "sbs_fixture.py"
    script_file.write_text(
        "import ctypes, ctypes.wintypes as wt, json, sys\n"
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
        "u.SetForegroundWindow.argtypes = [wt.HWND]\n"
        "u.SetFocus.argtypes = [wt.HWND]\n"
        "k.GetModuleHandleW.argtypes = [wt.LPCWSTR]\n"
        "k.GetModuleHandleW.restype = wt.HMODULE\n"
        "class WNDCLASSW(ctypes.Structure):\n"
        "    _fields_ = [('style', wt.UINT), ('lpfnWndProc', WNDPROC), ('cbClsExtra', ctypes.c_int),\n"
        "                ('cbWndExtra', ctypes.c_int), ('hInstance', wt.HINSTANCE), ('hIcon', wt.HICON),\n"
        "                ('hCursor', wt.HANDLE), ('hbrBackground', wt.HBRUSH), ('lpszMenuName', wt.LPCWSTR),\n"
        "                ('lpszClassName', wt.LPCWSTR)]\n"
        "cnt = [0]\n"
        "lbl_ref = [0]\n"
        "def wp_left(h, m, wp, lp):\n"
        "    if m == 0x0111 and (wp & 0xFFFF) == 101:\n"
        "        cnt[0] += 1\n"
        "        u.SetWindowTextW(lbl_ref[0], 'STATUS=' + str(cnt[0]))\n"
        "        return 0\n"
        "    if m == 0x0002:\n"
        "        u.PostQuitMessage(0)\n"
        "        return 0\n"
        "    return u.DefWindowProcW(h, m, wp, lp)\n"
        "def wp_right(h, m, wp, lp):\n"
        "    if m == 0x0002:\n"
        "        u.PostQuitMessage(0)\n"
        "        return 0\n"
        "    return u.DefWindowProcW(h, m, wp, lp)\n"
        "cb_l = WNDPROC(wp_left)\n"
        "cb_r = WNDPROC(wp_right)\n"
        "hinst = k.GetModuleHandleW(None)\n"
        "wc_l = WNDCLASSW(0, cb_l, 0, 0, hinst, None, None, 6, None, 'ModotSBSLeft')\n"
        "wc_r = WNDCLASSW(0, cb_r, 0, 0, hinst, None, None, 6, None, 'ModotSBSRight')\n"
        "u.RegisterClassW(ctypes.byref(wc_l))\n"
        "u.RegisterClassW(ctypes.byref(wc_r))\n"
        "h_left = u.CreateWindowExW(0, 'ModotSBSLeft', '左侧目标应用 - 季度报表 *', 0x00CF0000, 80, 140, 440, 260, None, None, hinst, None)\n"
        "lbl_ref[0] = u.CreateWindowExW(0, 'STATIC', 'STATUS=0', 0x50000000, 20, 20, 220, 24, h_left, wt.HMENU(100), hinst, None)\n"
        "u.CreateWindowExW(0, 'BUTTON', '导出数据', 0x50000000, 20, 60, 140, 34, h_left, wt.HMENU(101), hinst, None)\n"
        "u.CreateWindowExW(0x200, 'EDIT', '', 0x50800000, 20, 114, 300, 28, h_left, wt.HMENU(102), hinst, None)\n"
        "h_right = u.CreateWindowExW(0, 'ModotSBSRight', '右侧用户编辑器 - 持续打字区', 0x00CF0000, 560, 140, 440, 260, None, None, hinst, None)\n"
        "h_red = u.CreateWindowExW(0x200, 'EDIT', 'USER_TYPING_INTACT', 0x50800000, 20, 20, 360, 32, h_right, wt.HMENU(201), hinst, None)\n"
        "u.ShowWindow(h_left, 5)\n"
        "u.UpdateWindow(h_left)\n"
        "u.ShowWindow(h_right, 5)\n"
        "u.UpdateWindow(h_right)\n"
        "u.SetForegroundWindow(h_right)\n"
        "u.SetFocus(h_red)\n"
        "Path(sys.argv[1]).write_text(json.dumps({'left': h_left, 'right': h_right}), encoding='utf-8')\n"
        "msg = wt.MSG()\n"
        "while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:\n"
        "    u.TranslateMessage(ctypes.byref(msg))\n"
        "    u.DispatchMessageW(ctypes.byref(msg))\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen([sys.executable, str(script_file), str(ready_file)])
    for _ in range(80):
        if ready_file.is_file():
            return proc, json.loads(ready_file.read_text(encoding="utf-8"))
        time.sleep(0.05)
    proc.kill()
    raise RuntimeError("并排测试窗口未能及时启动")


def main() -> int:
    parser = argparse.ArgumentParser(description="Modot Computer Use Windows 活动桌面并排防干扰与物理刹车验证")
    parser.add_argument("--with-physical-brake", action="store_true", help="附加交互式物理动鼠/Esc 刹车验证（需人工轻动鼠标或按 Esc）")
    parser.add_argument("--output", default="", help="可选：把 JSON 实测回执写盘路径")
    args = parser.parse_args()

    tmp = tempfile.TemporaryDirectory(prefix="modot-active-desktop-")
    tmp_dir = Path(tmp.name)
    proc, hwnds = _spawn_side_by_side_windows(tmp_dir)
    backend = HostDesktopBackend(python_exe=sys.executable)

    try:
        time.sleep(0.25)
        left_id = f"win:{int(hwnds['left']):x}"
        right_id = f"win:{int(hwnds['right']):x}"
        clip_guard = "USER_CLIPBOARD_GUARD_20261212_中文守卫"
        clip_set_ok = _clipboard_set_text(clip_guard)
        fg_before = int(_user32.GetForegroundWindow() or 0)
        cursor_before = _cursor_pos()

        # 后台操作左侧目标应用：单窗抓图 + UIA Invoke + 中文 ValuePattern 写入
        obs1 = backend.observe(left_id, capture="window")
        btn = next((c for c in obs1.get("controls") or [] if c.get("name") == "导出数据"), None)
        edit = next((c for c in obs1.get("controls") or [] if c.get("role") == "Edit"), None)
        assert btn and edit, f"未读到左侧目标控件: {obs1}"

        r_click = backend.act(left_id, action="invoke", snapshot_version=obs1["snapshotVersion"], element_id=btn["elementId"])
        r_edit = backend.act(
            left_id,
            action="set_value",
            snapshot_version=obs1["snapshotVersion"],
            element_id=edit["elementId"],
            value="季度报表_中文校验.xlsx",
        )
        obs2 = backend.observe(left_id, capture="none")
        obs_right = backend.observe(right_id, capture="none")

        fg_after = int(_user32.GetForegroundWindow() or 0)
        cursor_after = _cursor_pos()
        clip_after = _clipboard_get_text() if clip_set_ok else clip_guard
        cursor_delta = abs(cursor_after[0] - cursor_before[0]) + abs(cursor_after[1] - cursor_before[1])

        sbs_result = dict(
            ok=bool(
                obs1.get("ok")
                and r_click.get("ok")
                and r_edit.get("ok")
                and r_edit.get("valueMatched")
                and any(c.get("name") == "STATUS=1" for c in obs2.get("controls") or [])
                and fg_after == fg_before
                and cursor_delta == 0
                and clip_after == clip_guard
                and any(c.get("value") == "USER_TYPING_INTACT" for c in obs_right.get("controls") or [])
            ),
            foregroundBefore=fg_before,
            foregroundAfter=fg_after,
            focusStolen=fg_after != fg_before,
            cursorDeltaPx=cursor_delta,
            clipboardSetOk=clip_set_ok,
            clipboardIntact=clip_after == clip_guard,
            leftWindowCapturedBytes=(obs1.get("image") or {}).get("bytes", 0),
            leftButtonStatusUpdated=any(c.get("name") == "STATUS=1" for c in obs2.get("controls") or []),
            leftChineseValueMatched=bool(r_edit.get("valueMatched")),
            rightEditorTextIntact=any(c.get("value") == "USER_TYPING_INTACT" for c in obs_right.get("controls") or []),
            inputOccupied=bool(r_click.get("inputOccupied") or r_edit.get("inputOccupied")),
        )

        brake_result = None
        if args.with_physical_brake:
            print("\n[物理刹车实测] 马上开始 4 秒缓动 SendInput 演示：请立即轻动实体鼠标或按一下 Esc！", flush=True)
            steps = []
            for i in range(40):
                steps.append({"action": "move", "x": 120 + i * 4, "y": 140 + (i % 5) * 4})
                steps.append({"action": "wait_ms", "ms": 80})
            t0 = time.monotonic()
            brake_raw = backend.act(left_id, input_steps=steps, relative_to_window=True)
            brake_result = dict(
                elapsedMs=int((time.monotonic() - t0) * 1000),
                reclaimedByUser=bool(brake_raw.get("reclaimedByUser")),
                errorCode=brake_raw.get("errorCode"),
                completedStepIndex=brake_raw.get("completedStepIndex"),
                totalSteps=brake_raw.get("totalSteps"),
                rawStatus=brake_raw.get("status"),
            )

        summary = dict(
            sideBySideNonInterference=sbs_result,
            physicalBrake=brake_result,
        )
        text = json.dumps(summary, ensure_ascii=False, indent=2)
        if args.output:
            Path(args.output).write_text(text, encoding="utf-8")
        print(text)
        return 0 if sbs_result["ok"] and (brake_result is None or brake_result["reclaimedByUser"]) else 1
    finally:
        backend.close()
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass
        tmp.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
