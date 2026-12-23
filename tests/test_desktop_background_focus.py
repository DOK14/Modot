"""Win32 双窗回归。窗口、UIA 助手和模拟指针均在未切换到屏幕的独立桌面。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
import uuid


def _attach(desk):
    if not desk or not c.windll.user32.SetThreadDesktop(w.HDESK(desk)):
        raise c.WinError()


def _open(name):
    u = c.windll.user32
    u.OpenDesktopW.restype = w.HDESK
    return u.OpenDesktopW(name, 0, False, 0x000F01FF)


def _helper(name):
    # SetThreadDesktop 只对调用线程生效，模拟指针的窗口线程也必须绑定。
    desk = _open(name)
    _attach(desk)
    from loop import desktop_helper as helper

    run = helper._Win32FocusOverlay._run_loop

    def on_desktop(overlay):
        _attach(desk)
        run(overlay)

    helper._Win32FocusOverlay._run_loop = on_desktop
    return helper.main(["--stdio"])


def _windows(name, edit_kind):
    """同一线程的两个顶层窗口，A 的控件被 B 盖住，B 的输入框持有焦点。"""
    _attach(_open(name))
    u = c.WinDLL("user32")
    k = c.WinDLL("kernel32")
    proc_type = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

    class WindowClass(c.Structure):
        _fields_ = [
            ("style", w.UINT), ("proc", proc_type), ("cls_extra", c.c_int), ("wnd_extra", c.c_int),
            ("instance", w.HINSTANCE), ("icon", w.HICON), ("cursor", w.HANDLE),
            ("background", w.HBRUSH), ("menu", w.LPCWSTR), ("name", w.LPCWSTR),
        ]

    k.GetModuleHandleW.restype = w.HMODULE
    u.DefWindowProcW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    u.DefWindowProcW.restype = c.c_ssize_t
    u.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, c.c_int, c.c_int,
                                  c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID]
    u.CreateWindowExW.restype = u.GetActiveWindow.restype = u.GetFocus.restype = w.HWND
    u.GetWindow.argtypes = [w.HWND, w.UINT]
    u.GetWindow.restype = w.HWND
    u.SendMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    instance = k.GetModuleHandleW(None)
    notifications = {(101, 0): "invoke", (103, 0x300): "set_value", (104, 0): "toggle",
                     (105, 0): "alpha", (106, 0): "beta", (107, 0): "other"}
    actions, interruptions = [], []
    armed = False

    def in_front():
        # GW_HWNDPREV。模拟指针本身也可能位于 B 上方，只比较两个应用窗口。
        above = u.GetWindow(a, 3)
        while above and above != b:
            above = u.GetWindow(above, 3)
        return above == b

    def contents(hwnd):
        buf = c.create_unicode_buffer(128)
        u.GetWindowTextW(hwnd, buf, len(buf))
        return buf.value

    @proc_type
    def wndproc(hwnd, msg, wp, lp):
        if armed:
            if msg == 0x0006:  # WM_ACTIVATE
                if hwnd == a and wp & 0xFFFF:
                    interruptions.append("A activated")
                if hwnd == b and not wp & 0xFFFF:
                    interruptions.append("B deactivated")
            elif msg == 0x0047 and not in_front():  # WM_WINDOWPOSCHANGED
                interruptions.append("A above B")
            elif msg == 0x0111:  # WM_COMMAND
                key = (wp & 0xFFFF, wp >> 16)
                if hwnd == b and key == (201, 0x200):  # EN_KILLFOCUS
                    interruptions.append("B edit lost focus")
                if hwnd == a and key in notifications:
                    actions.append(notifications[key])
            elif msg == 0x8001:  # 由窗口线程读取自己的活动窗口、焦点和控件状态
                state = dict(events=interruptions, actions=actions,
                             active=u.GetActiveWindow() == b, focused=u.GetFocus() == user_edit,
                             above=in_front(), user=contents(user_edit), value=contents(edit),
                             selected=u.SendMessageW(items, 0x0188, 0, 0),  # LB_GETCURSEL
                             checks=[u.SendMessageW(h, 0x00F0, 0, 0) for h in buttons])  # BM_GETCHECK
                print(json.dumps(state), flush=True)
                return 0
        return u.DefWindowProcW(hwnd, msg, wp, lp)

    wc = WindowClass(0, wndproc, 0, 0, instance, None, None, 5, None, name)
    if not u.RegisterClassW(c.byref(wc)):
        raise c.WinError()

    def window(cls, title, x, y, width, height, parent=None, cid=None, style=0):
        style |= 0x50000000 if parent else 0x10CF0000
        hwnd = u.CreateWindowExW(0, cls, title, style, x, y, width, height, parent, cid, instance, None)
        if not hwnd:
            raise c.WinError()
        return hwnd

    a = window(name, "A", 30, 30, 450, 395)
    window("BUTTON", "Apply", 185, 20, 145, 32, a, 101)
    items = window("LISTBOX", "", 185, 70, 145, 80, a, 102, 1)  # LBS_NOTIFY
    for text in ("First", "Second"):
        buf = c.create_unicode_buffer(text)
        u.SendMessageW(items, 0x0180, 0, c.addressof(buf))  # LB_ADDSTRING
    u.SendMessageW(items, 0x0186, 0, 0)  # LB_SETCURSEL
    # UIA 的 Select 可直接通知列表，不一定给父窗发 LBN_SELCHANGE。
    controls = c.WinDLL("comctl32")
    subclass = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM, c.c_size_t, c.c_size_t)
    controls.DefSubclassProc.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    controls.DefSubclassProc.restype = c.c_ssize_t

    @subclass
    def list_proc(hwnd, msg, wp, lp, ref, data):
        if armed and msg in (0x0185, 0x0186):  # LB_SETSEL / LB_SETCURSEL
            actions.append("select")
        return controls.DefSubclassProc(hwnd, msg, wp, lp)

    if not controls.SetWindowSubclass(items, list_proc, 1, 0):
        raise c.WinError()
    if edit_kind == "standard":
        edit = window("EDIT", "", 185, 165, 175, 28, a, 103)
    else:
        rich20 = edit_kind == "rich20"
        c.WinDLL("riched20" if rich20 else "msftedit")
        style = 0x80 if edit_kind == "single" else 0x84  # ES_AUTOHSCROLL, ES_MULTILINE
        edit = window("RichEdit20W" if rich20 else "RICHEDIT50W", "", 185, 165, 175, 28, a, 103, style)
        if edit_kind == "plain" and u.SendMessageW(edit, 0x0400 + 89, 1, 0):  # EM_SETTEXTMODE, TM_PLAINTEXT
            raise RuntimeError("RichEdit 未切换到纯文本模式")
    # BS_AUTOCHECKBOX、BS_AUTORADIOBUTTON。WS_GROUP 划分两组单选按钮。
    check = window("BUTTON", "Check", 185, 205, 145, 28, a, 104, 3)
    alpha = window("BUTTON", "Alpha", 185, 240, 145, 28, a, 105, 9 | 0x20000)
    beta = window("BUTTON", "Beta", 185, 275, 145, 28, a, 106, 9)
    other = window("BUTTON", "Other", 185, 310, 145, 28, a, 107, 9 | 0x20000)
    buttons = (check, alpha, beta, other)
    for button in (alpha, other):
        u.SendMessageW(button, 0x00F1, 1, 0)  # BM_SETCHECK
    b = window(name, "B", 150, 30, 380, 410)
    user_edit = window("EDIT", "typing", 20, 40, 180, 28, b, 201)
    u.SetActiveWindow(b)
    u.SetFocus(user_edit)
    u.BringWindowToTop(b)
    armed = True

    print(a, flush=True)
    msg = w.MSG()
    while u.GetMessageW(c.byref(msg), None, 0, 0) > 0:
        u.TranslateMessage(c.byref(msg))
        u.DispatchMessageW(c.byref(msg))


@contextmanager
def _pair(edit_kind="standard"):
    from loop import desktop_backend as backend

    name = "ModotBackground" + uuid.uuid4().hex
    u = c.WinDLL("user32")
    u.CreateDesktopW.restype = w.HDESK
    desk = u.CreateDesktopW(name, None, None, 0, 0x000F01FF, None)
    if not desk:
        raise c.WinError()

    def spawn(mode, *args):
        return subprocess.Popen(
            [sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()), mode, name, *args],
            cwd=Path(backend.__file__).resolve().parents[1], creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", bufsize=1,
        )

    host = backend.HostDesktopBackend(python_exe=sys.executable)
    try:
        # 跨进程 PostMessage 需要同一桌面，在独立线程发起，不改变测试主线程的桌面。
        with spawn("--windows", edit_kind) as app, ThreadPoolExecutor(1, initializer=_attach, initargs=(desk,)) as reader:
            try:
                def receive(hwnd=None):
                    if hwnd and not u.PostMessageW(hwnd, 0x8001, 0, 0):
                        raise c.WinError()
                    line = app.stdout.readline()
                    if not line:
                        raise RuntimeError(app.stderr.read())
                    return json.loads(line)

                hwnd = reader.submit(receive).result(timeout=5)

                def state():
                    return reader.submit(receive, hwnd).result(timeout=5)

                host._helper._proc = spawn("--helper")
                yield host, f"win:{hwnd:x}", state
            finally:
                host.close()
                app.kill()
    finally:
        u.CloseDesktop(w.HDESK(desk))


@unittest.skipUnless(sys.platform == "win32", "Windows UI Automation")
class DesktopBackgroundFocusTests(unittest.TestCase):
    def _exercise(self, action, role, name, **changes):
        for pointer in (False, True):
            with self.subTest(pointer=pointer), _pair() as (host, target, state):
                initial = dict(events=[], actions=[], active=True, focused=True, above=True,
                               user="typing", value="", selected=0, checks=[0, 1, 0, 1])
                self.assertEqual(state(), initial)
                obs = host.observe(target, capture="none")
                self.assertTrue(obs["ok"], obs)
                matches = [el for el in obs["controls"] if el["role"] == role and (not name or el["name"] == name)]
                self.assertEqual(len(matches), 1, obs["controls"])
                if pointer:
                    # A 左侧露出，模拟指针能真实显示，右侧待操作控件仍被 B 遮住。
                    focus = host.focus(target, dict(stage="preparing", relativeToWindow=True,
                                                   elementBounds=[35, 80, 40, 30], pointerXY=[55, 95]))
                    self.assertEqual(focus.get("overlayVisibility"), "visible", focus)
                    deadline = time.monotonic() + 2
                    while True:
                        overlay = host._helper.call("get_focus_overlay_state")
                        if overlay.get("isWindowVisible") or time.monotonic() >= deadline:
                            break
                        time.sleep(0.01)
                    self.assertTrue(overlay.get("isWindowVisible"), overlay)
                self.assertEqual(state(), initial)
                value = "中文_报表" if action == "set_value" else ""
                result = host.act(target, action=action, snapshot_version=obs["snapshotVersion"],
                                  element_id=matches[0]["elementId"], value=value)
                self.assertTrue(result["ok"], result)
                self.assertFalse(result["inputOccupied"])
                self.assertFalse(result["focusStolenByApp"])
                if action == "set_value":
                    self.assertTrue(result["valueMatched"])
                    self.assertEqual(result["verifiedValue"], value)
                expected = dict(initial, actions=[action], value=value)
                expected.update(changes)
                self.assertEqual(state(), expected)

    def test_invoke(self):
        self._exercise("invoke", "Button", "Apply")

    def test_select(self):
        self._exercise("select", "ListItem", "Second", selected=1)

    def test_set_value(self):
        self._exercise("set_value", "Edit", "")

    def _check_rich_text(self, kind, values):
        with _pair(kind) as (host, target, state):
            for value in values:
                with self.subTest(kind=kind, value=value):
                    obs = host.observe(target, capture="none")
                    self.assertTrue(obs["ok"], obs)
                    control = next(el for el in obs["controls"] if el["aid"] == "103")
                    reply = host.act(target, action="set_value", snapshot_version=obs["snapshotVersion"],
                                     element_id=control["elementId"], value=value)
                    # 由 A 窗口自己读取实际正文，独立于助手的 UIA 回读。
                    actual = state()
                    lines = value.replace("\r\n", "\n").replace("\r", "\n")
                    stored = lines.partition("\n")[0] if kind == "single" else lines
                    self.assertEqual(actual["value"], stored.replace("\n", "\r\n"))
                    self.assertEqual(actual["events"], [])
                    self.assertTrue(actual["active"] and actual["focused"] and actual["above"])
                    self.assertEqual(actual["user"], "typing")
                    self.assertFalse(reply["focusStolenByApp"])
                    self.assertFalse(reply["inputOccupied"])
                    self.assertEqual(reply["verifiedValue"].replace("\r\n", "\n").replace("\r", "\n"), stored)
                    self.assertIs(reply["valueMatched"], stored == lines)
                    self.assertIs(reply["ok"], stored == lines)
                    self.assertEqual(reply["status"], "control_acted" if stored == lines else "value_unconfirmed")
                    if stored != lines:
                        self.assertEqual(reply["errorCode"], "value_unconfirmed")

    def test_rich_edit_preserves_user_paragraphs(self):
        for kind in ("rich50", "rich20", "plain"):
            self._check_rich_text(kind, ("中文  ", "", "甲\n乙", "甲\r\n乙\r\n", "甲\r", "甲\n\n", "\r\n"))

    def test_single_line_rich_edit_reports_truncation(self):
        # 只有末尾一个 CR 时，旧 UIA 结果看起来和输入完全一样，实际已经截断。
        self._check_rich_text("single", ("value42", "甲\r", "甲\n乙", "甲\r\n乙"))

    def test_toggle_checkbox(self):
        self._exercise("toggle", "CheckBox", "Check", checks=[1, 1, 0, 1])

    def test_select_radio(self):
        self._exercise("select", "RadioButton", "Beta", actions=["beta"], checks=[0, 0, 1, 1])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--windows"]:
        raise SystemExit(_windows(sys.argv[2], sys.argv[3]))
    if sys.argv[1:2] == ["--helper"]:
        sys.path.insert(0, str(Path.cwd()))
        raise SystemExit(_helper(sys.argv[2]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    unittest.main()
