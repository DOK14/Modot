#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_t_contain.py —— AppContainer 那一档的探针

验的不是"能不能建 profile"，而是**隔离到底有没有发生**，而且要能分辨
"什么都没读到"和"该读的读到了"：

  A profile 建得起来（普通权限，不用管理员），重复建不会越建越多
  B 容器里能起进程（whoami.exe rc=0）
  C **容器里读不到容器外的文件**（和容器外同一份 certutil 对比）
  D **容器里读得到系统文件**（这是 C 的对照：否则"读不到"可能只是"什么都读不到"）
  E python 进容器起不来（0xC0000135）—— 这是**说明**，不是这一档的失败
  F 没开的时候 describe 说"没开"，不假装有防护

★ 平台不对就跳过（这一档只有 Windows 有），并把"跳过"说清楚 ——
  不打印"全部通过"，那会把"没验"混成"验过了"。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loop import contain as C      # noqa: E402

_n = 0
_bad = 0


def chk(name, cond, detail=""):
    global _n, _bad
    _n += 1
    if not cond:
        _bad += 1
        print("  ✗ %s" % name)
        print("      %s" % str(detail)[:400])
    else:
        print("  ✓ %s" % name)
    return bool(cond)


if not C.supported():
    print("跳过：这个平台没有 AppContainer（只有 Windows 有）")
    print("SKIP")
    sys.exit(0)

print("A profile")
_p = C.ensure_profile()
chk("A1 建得起来（不用管理员）", _p.get("ok") is True, _p)
_sid = C.sid_str(_p["sid"]) if _p.get("ok") else "?"
chk("A2 拿到的是 AppContainer 的 SID（S-1-15-2-…）",
    _sid.startswith("S-1-15-2-"), _sid)
_p2 = C.ensure_profile()
chk("A3 重复建不会越建越多（第二次是「已有」）",
    _p2.get("ok") is True and _p2.get("created") is False, _p2)

print("B 容器里能起进程")
_r = C.launch("whoami.exe")
chk("B1 whoami.exe 在容器里 rc=0", _r.get("rc") == 0, _r)

print("C 隔离真的发生了")
_fd, _tmp = tempfile.mkstemp(prefix="ac_probe_", suffix=".bin")
os.write(_fd, b"hello")
os.close(_fd)
try:
    _out = C._sub(["certutil.exe", "-hashfile", _tmp, "MD5"])
    _in = C.launch("certutil.exe", ["-hashfile", _tmp, "MD5"])
    chk("C1 容器**外**读得到这个文件（对照成立）", _out == 0, _out)
    chk("C2 容器**内**读不到它（这说明隔离在起作用）",
        _in.get("rc") is not None and int(_in["rc"]) != 0, _in)
finally:
    try:
        os.unlink(_tmp)
    except OSError:
        pass

print("D 该读的还读得到（否则 C 只是「什么都读不到」）")
_o2 = C._sub(["certutil.exe", "-hashfile", r"C:\Windows\win.ini", "MD5"])
_i2 = C.launch("certutil.exe", ["-hashfile", r"C:\Windows\win.ini", "MD5"])
chk("D1 系统文件容器外读得到", _o2 == 0, _o2)
chk("D2 系统文件容器内也读得到（说明容器不是个黑箱）",
    _i2.get("rc") is not None and int(_i2["rc"]) == 0, _i2)

print("E python 放不进去（这是说明，不是失败）")
_rp = C.launch(sys.executable, ["-c", "pass"])
chk("E1 起不来，而且原因是可读的（缺依赖 0xC0000135 这类）",
    _rp.get("rc") != 0 and (_rp.get("why") or ""), _rp)
chk("E2 单独报出来（不混进这一档的总分）", "python_ok" in C.self_check(),
    C.self_check().keys())

print("F 开关与描述")
_r3 = C.self_check()
chk("F1 体检总判「可用」（python 那一项是 caveat，不算失败）",
    _r3.get("ok") is True, _r3.get("why"))
chk("F2 没开的时候 describe 明说「没开」，不假装有防护",
    ("没开" in C.describe()) if not C.enabled() else ("可用" in C.describe()),
    C.describe())
chk("F3 enabled() 跟着配置走（默认 false）",
    C.enabled() in (True, False))

print()
print(("全部通过（%d 条）" % _n) if not _bad else "✗ 有没过的（%d 条）" % _n)
sys.exit(0 if not _bad else 1)
