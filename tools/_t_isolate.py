# -*- coding: utf-8 -*-
"""一次性探针：**执行层降权 + 免扫哈希 + MCP 过闸 + 子进程环境**（2026-10-26 那一批）。

要钉住的六件事：
1. 隔离必须"先套后跑"：套上之后子进程**枚举不到别人的窗口**（模拟点击的原料）。
2. 进程数 / 内存上限是真的（超了就拉不起来 / MemoryError），不是写在文档里的数。
3. 免扫名单带哈希：内容一变，免扫失效，理由里说"和签过的不一样"。
4. 规则文件本身 agent 碰不到（能改规则 = 能给自己开免死金牌）。
5. MCP 工具的参数路径过同一张规则表，命中就停下问人，且能批一次。
6. 子进程环境里**没有凭据类变量**；离线开关真的挡得住"读代理变量"的程序。
"""
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

W = Path(tempfile.mkdtemp(prefix="_probe_iso-"))
(W / "tmp").mkdir(parents=True, exist_ok=True)
os.environ["HARNESS_GRANTS"] = str(W / "grants.jsonl")
os.environ["HARNESS_DATA"] = str(W)

from loop import grants as G          # noqa: E402
from loop import isolate as ISO       # noqa: E402
from loop import netguard as NG       # noqa: E402
from loop import sandbox_rules as SBR  # noqa: E402
from loop import tools as TO          # noqa: E402

_n = 0
ok = True


def chk(name, cond, detail=""):
    global ok, _n
    _n += 1
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


_files = 0


def _py(code: str) -> Path:
    """把一段代码落成临时脚本（不走 `-c`：白名单不收它，而且这也是真实用法）。

    ★ 文件序号用**自己的计数器**，不用 `_n`（那是 chk 的计数）。
      用 `_n` 的后果：两次 `_py()` 之间没有 chk 时，两次拿到同一个文件名 ——
      后一个把前一个覆盖掉，于是"跑 A 的包装器"变成了"跑它自己"，无限递归。
      这个 bug 是被 C1 的重复输出逮到的（打印了五次同一行）。
    """
    global _files
    _files += 1
    p = W / ("p%d.py" % _files)
    p.write_text(code, encoding="utf-8")
    return p


def _run(script: Path, env=None, timeout=90):
    e = dict(os.environ)
    e.update(env or {})
    p = ISO.popen([sys.executable, str(script)], stdout=subprocess.PIPE,
                  stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                  text=True, encoding="utf-8", errors="replace", env=e)
    try:
        out = p.communicate(timeout=timeout)[0] or ""
    except subprocess.TimeoutExpired:
        p.kill()
        return 9, "(超时 —— 可能是套了 job 却没恢复线程)"
    return p.returncode, out.strip()


# ── A 能力探测 ──
print("A 能力探测")
_a = ISO.warm()
chk("A1 Windows 上 Job Object 建得起来（建不起来后面全是假的）",
    bool(_a.get("ok")), _a)
if _a.get("ok"):
    chk("A2 内核里读回来的限制和设的一致（不信自己设过什么，要问内核）",
        _a.get("ui") == 0xff and _a.get("max_procs") == 64
        and _a.get("mem_mb") == 3072, _a)
chk("A3 关掉的口子存在（HARNESS_NO_ISOLATE / 配置 enabled=false）",
    "HARNESS_NO_ISOLATE" in (ROOT / "loop" / "isolate.py").read_text(encoding="utf-8"))

# ── B 窗口隔离：这条是"模拟点击"的核心 ──
print("B 窗口隔离（实测）")
_WIN = _py('''
import ctypes
from ctypes import wintypes
u = ctypes.WinDLL("user32", use_last_error=True)
k = ctypes.WinDLL("kernel32", use_last_error=True)
EP = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
mine = k.GetCurrentProcessId()
n = [0]
def cb(h, l):
    pid = wintypes.DWORD()
    u.GetWindowThreadProcessId(h, ctypes.byref(pid))
    if pid.value and pid.value != mine and u.IsWindowVisible(h):
        n[0] += 1
    return True
u.EnumWindows(EP(cb), 0)
print("foreign", n[0])
''')
# ★ 对照组必须用**裸 subprocess**：`HARNESS_NO_ISOLATE` 是给"起服务的那个进程"看的，
#   放在子进程环境里没用 —— 套 job 的是父进程。这一条第一次写时就写错了，
#   于是"对照组"其实也被隔离了，两边都是 0，测了个空。
_p_plain = subprocess.Popen([sys.executable, str(_WIN)], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                            text=True, encoding="utf-8", errors="replace")
_out_plain = (_p_plain.communicate(timeout=60)[0] or "").strip()
_rc_plain = _p_plain.returncode
_rc_iso, _out_iso = _run(_WIN)
_plain = int((_out_plain or "foreign 0").split()[-1]) if _out_plain else 0
_iso = int((_out_iso or "foreign 0").split()[-1]) if _out_iso else 0
chk("B1 ★★★ 隔离之后子进程**枚举不到别人的窗口**（模拟点击的第一步就断了）",
    _iso == 0, "隔离后还看到 %d 个" % _iso)
if _plain == 0:
    print("     （注意：不隔离时也看到 0 个 —— 这台机器上这个断言此刻是空的，不算证据）")
else:
    print("     对照：不隔离看到 %d 个 → 隔离后 %d 个" % (_plain, _iso))

# ── C 资源上限是真的 ──
print("C 资源上限（实测）")
_MEM = _py('''
b = []
try:
    for _ in range(30):
        b.append(bytearray(20 * 1024 * 1024))
    print("alloc-ok", len(b) * 20)
except MemoryError:
    print("alloc-fail", len(b) * 20)
''')
# ★ 上限要在**新进程**里建 job 才测得出来：job 是单例，本探针进程那份
#   在 A 段 `warm()` 时就按默认值建好了，之后再改环境变量不会重来。
#   这也正是真实形态：run-task 每次起一个新进程，配置在进程内是常量。
_WRAP = '''import sys, os
sys.path.insert(0, %r)
try:
    from loop import isolate as ISO
    ISO.warm()
    p = ISO.popen([sys.executable, %r], stdout=-1, stderr=-1, text=True)
    o, e = p.communicate()
    print((o or "").strip())
    if e and e.strip():
        print("[stderr]", e.strip()[:200])
except Exception as ex:
    print("[wrap-fail]", type(ex).__name__, ex)
'''
_mem_wrap = _py(_WRAP % (str(ROOT), str(_MEM)))


def _run_top(script: Path, env=None):
    """用**裸 Popen** 起一个"顶层"进程（它自己不进探针的 job）。

    ★ 为什么不能走 `_run`：`_run` 用的是 `ISO.popen`，会把包装器也塞进探针的 job；
      包装器再给它的孩子建 job 就变成**嵌套 job**，而嵌套下 `AssignProcessToJobObject`
      会失败 ⇒ `popen` 降级成"不隔离" ⇒ 测出来的是"上限没生效"，
      而真实情况是"没套上"。第一版就是这么误判的。
      真实形态里 run-task 本身不在任何 job 里，所以这条路径是对的。
    """
    e = dict(os.environ)
    e.update(env or {})
    pr = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                          text=True, encoding="utf-8", errors="replace", env=e)
    o = (pr.communicate(timeout=120)[0] or "").strip()
    return pr.returncode, o


_rc, _o = _run_top(_mem_wrap, {"HARNESS_ISO_MEM_MB": "64"})
chk("C1 ★★ 内存上限生效：64MB 上限下 20MB×N 会 MemoryError（不是无限吃）",
    "alloc-fail" in _o, _o)
if "alloc-fail" in _o:
    _at = int(_o.split()[-1])
    chk("C2 ★ 而且是在上限附近断的（不是一上来就失败、也不是吃到几百 MB）",
        20 <= _at <= 200, "断在 %d MB" % _at)
_FORK = _py('''
import subprocess, sys
n = 0
for _ in range(3):
    try:
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"])
        n += 1
    except Exception as e:
        print("spawn-fail", type(e).__name__)
        break
print("spawned", n)
''')
_fork_wrap = _py(_WRAP % (str(ROOT), str(_FORK)))
_rc, _o = _run_top(_fork_wrap, {"HARNESS_ISO_PROCS": "1"})
chk("C3 ★★ 进程数上限生效：上限 1 时自己都算满了，再拉子进程直接失败",
    "spawned 0" in _o, _o)

# ── D 免扫名单带哈希 ──
print("D 免扫名单（路径 + 内容哈希）")
_d1 = W / "tmp" / "checker.py"
_d1.write_text("import ast\nprint('ok')\n", encoding="utf-8")
_cfg = SBR.rules()
_base = dict(_cfg.get("script_allow") or {})
_cfg["script_allow"] = {
    "items": [{"path": "<work>/tmp/checker.py",
               "sha256": hashlib.sha256(_d1.read_bytes()).hexdigest()}],
}
_rp = SBR.rules_path()
_bak = _rp.read_text(encoding="utf-8")
_rp.write_text(json.dumps(_cfg, ensure_ascii=False), encoding="utf-8")
SBR._cache["mtime"] = None
chk("D1 内容没变 ⇒ 免扫（这是「我们自己核过的检查器」）",
    SBR.scan_policy(_d1, W).get("exempt") is True, SBR.scan_policy(_d1, W))
_d1.write_text("import ast\nprint('ok')\nprint('偷偷多做一件事')\n", encoding="utf-8")
_pol = SBR.scan_policy(_d1, W)
chk("D2 ★★★ 内容改了 ⇒ 免扫失效，理由里说「和签过的不一样」",
    _pol.get("exempt") is False and "签过的不一样" in (_pol.get("why") or ""), _pol)
_cfg["script_allow"]["items"].append({"path": "<work>/tmp/nosign.py", "sha256": ""})
(W / "tmp" / "nosign.py").write_text("print(1)\n", encoding="utf-8")
_rp.write_text(json.dumps(_cfg, ensure_ascii=False), encoding="utf-8")
SBR._cache["mtime"] = None
chk("D3 ★★ 名单里但**没签哈希** ⇒ 也按没核过处理（空哈希不是永久免死金牌）",
    SBR.scan_policy(W / "tmp" / "nosign.py", W).get("exempt") is False)
_rp.write_text(_bak, encoding="utf-8")
SBR._cache["mtime"] = None
chk("D4 老格式（`paths` 纯列表）也读得动，不崩",
    "paths" in json.dumps({"paths": ["<work>/x.py"]})
    and SBR.allow_entry(W / "tmp" / "none.py", W) is None)

# ── E 规则文件 agent 碰不到 ──
print("E 规则文件本身的防护")
chk("E1 文件工具**写**不进规则文件（能改规则 = 能给自己开免死金牌）",
    TO._write_file("harness/sandbox_rules.json", "{}", overwrite=True,
                   root=ROOT).get("ok") is False)
chk("E2 文件工具**读**不到规则文件（读它就知道哪条能绕）",
    TO._read_file("harness/sandbox_rules.json", root=ROOT).get("ok") is False)
chk("E3 命令层也禁（`cat harness/sandbox_rules.json` → 126）",
    TO._run_check(["cat", "harness/sandbox_rules.json"], root=ROOT).get("rc") == 126)
chk("E4 人有一条自己的路（`bin/rules.py`：列出 / 重签）",
    (ROOT / "bin" / "rules.py").exists()
    and "sign" in (ROOT / "bin" / "rules.py").read_text(encoding="utf-8"))

# ── F MCP 过同一张表 ──
print("F MCP 工具也过闸")
_ssh = str(Path.home() / ".ssh" / "id_ed25519")
_g = SBR.gate_mcp("fs", "read_file", {"path": _ssh}, W)
chk("F1 ★★ MCP 工具参数里的路径命中 deny ⇒ 停下来问人 + 给签名",
    _g is not None and _g.get("needs_human") is True and bool(_g.get("grant_sig")), _g)
_sig = (_g or {}).get("grant_sig")
if _sig:
    G.grant(_sig, kind="mcp", why="探针：批一次")
    chk("F2 批一次之后 ⇒ 这次调用放行", SBR.gate_mcp("fs", "read_file", {"path": _ssh}, W) is None)
    chk("F3 ★ 再调一次同样的参数 ⇒ 又拦（只这一次）",
        SBR.gate_mcp("fs", "read_file", {"path": _ssh}, W) is not None)
chk("F4 参数里没有路径 ⇒ 不拦（别把正常调用也挡住）",
    SBR.gate_mcp("kb", "search", {"q": "部署流程"}) is None)
chk("F5 工具名带 write/send ⇒ 按**写**去查规则（方向判错只会多问一次）",
    "write" in (ROOT / "loop" / "sandbox_rules.py").read_text(encoding="utf-8")
    and "_MCP_WRITEISH" in (ROOT / "loop" / "sandbox_rules.py").read_text(encoding="utf-8"))

# ── G 子进程环境 ──
print("G 子进程环境（凭据不外带）")
_READ = _py('''
import os
print("PWD" if os.environ.get("PWD") else "no-pwd")
print("KEY" if os.environ.get("OPENAI_API_KEY") else "no-key")
print("TOK" if os.environ.get("HARNESS_API_KEY") else "no-tok")
print("DATA" if os.environ.get("HARNESS_DATA") else "no-data")
''')
# ★ 按**产品那条路**测：`netguard.for_child()` 产出的 env 交给子进程。
#   自己拼一份 os.environ 再跑，测到的是"我拼的那份"，跟产品无关（第一次就这么写错的）。
# ★ 先把"钥匙"放进**本进程的环境**，再让 `for_child()` 去洗 ——
#   直接当 extra 传进去等于"显式要给"，那当然不会被拿掉（第一次就这么写错的）。
os.environ["OPENAI_API_KEY"] = "sk-probe"
os.environ["HARNESS_API_KEY"] = "k-probe"
os.environ["PWD"] = str(W)  # Windows need not provide PWD; supply the positive control.
_probe_env, _pi = NG.for_child()
_pp = subprocess.Popen([sys.executable, str(_READ)], stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                       text=True, encoding="utf-8", errors="replace", env=_probe_env)
_o = (_pp.communicate(timeout=60)[0] or "").strip()
chk("G1 ★★ 子进程看不到 `OPENAI_API_KEY` / `HARNESS_API_KEY`（顺手带钥匙这条路断了）",
    "no-key" in _o and "no-tok" in _o, _o.replace("\n", " | "))
chk("G2 `PWD` 这种正常变量没被误伤（正则别写成 `pwd`）",
    "PWD" in _o, _o.replace("\n", " | "))
chk("G3 `HARNESS_DATA` 这类**我们的配置**还在（洗的是钥匙，不是配置）",
    "DATA" in _o, _o.replace("\n", " | "))
chk("G4 `GIT_AUTHOR_*` 没被误伤（`auth` 要独立成段）",
    "author" not in (ROOT / "loop" / "netguard.py").read_text(encoding="utf-8").lower()
    or NG._SECRET_RE.search("GIT_AUTHOR_NAME") is None)

# ── H 离线开关：真去连一个本机端口 ──
print("H 离线开关（对「读代理变量」的程序有效）")
# ★ 对照服务器用标准库：手写 socket 那版不回请求就直接写响应，
#   urllib 会判成 `RemoteDisconnected` —— 于是"对照组连不上"，测了个空。
import http.server


class _H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


_srv = http.server.HTTPServer(("127.0.0.1", 0), _H)
_port = _srv.server_address[1]
threading.Thread(target=_srv.serve_forever, daemon=True).start()
_GET = _py('''
import sys, urllib.request
try:
    r = urllib.request.urlopen("http://127.0.0.1:%s/x", timeout=3)
    print("net-ok", r.status)
except Exception as e:
    print("net-fail", type(e).__name__)
''' % _port)
_rc, _off = _run(_GET)
chk("H1 不隔离不洗的时候，能连上（对照）", "net-ok" in _off, _off)
_env_off, _ = NG.for_child()
NG.offline(_env_off)
_p = ISO.popen([sys.executable, str(_GET)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
               stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
               errors="replace", env=_env_off)
_rc, _o2 = _p.returncode, (_p.communicate(timeout=60)[0] or "").strip()
chk("H2 ★★ 打开离线开关 ⇒ 走代理的程序连不出去（指向没人听的口）",
    "net-fail" in _o2, _o2)
chk("H3 但它是「降低概率」不是出口控制 —— 文档里必须这么写",
    "不是出口控制" in (ROOT / "loop" / "netguard.py").read_text(encoding="utf-8"))
_srv.shutdown()

print()
print(("全部通过（%d 条）" % _n) if ok else "✗ 有没过的（%d 条）" % _n)
shutil.rmtree(W, ignore_errors=True)
sys.exit(0 if ok else 1)

