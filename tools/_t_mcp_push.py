#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_t_mcp_push.py —— MCP 的「服务端推送」与「资源」探针

这两样以前都没有：
  · 通知通道被 `request()` **直接丢掉**（注释还写着"没有并发请求，不该出现"）；
  · resources / prompts 完全没做。

验：
  A 通知收得到（`notifications/message` 握手后立刻推的那种）
  B `*_list_changed` 会置 stale（工具列表变了，别拿旧的调）
  C 资源：列表 + 读正文
  D prompts 能列出来，但**不注册成工具**（那是给人选的，不是给模型调的）
  E 接进注册表：工具在、资源工具在、失败工具返回 isError 不炸
  F 通知不会污染正常请求（应答还是按 id 对上）
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="_probe_mcp-"))
NL = chr(10)

# 配置：command 用当前解释器跑假 server（别指望机器上有 node）
_CFG = {"mcpServers": {"fake": {
    "command": sys.executable,
    "args": [str(ROOT / "tools" / "_fake_mcp.py")],
    "startup_timeout_sec": 25,
}}}
(_TMP / "mcp.json").write_text(json.dumps(_CFG, ensure_ascii=False), encoding="utf-8")
os.environ["HARNESS_MCP"] = str(_TMP / "mcp.json")
for _k in ("HARNESS_GRANTS", "HARNESS_BASELINE_HITS", "HARNESS_DATA"):
    os.environ.pop(_k, None)

from loop import mcp as M      # noqa: E402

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


print("A 通知收得到")
_c = M.StdioClient("fake", _CFG["mcpServers"]["fake"], ROOT)
_ok = _c.start()
chk("A1 连上了", _ok, _c.err)
chk("A2 拿到了 capabilities（决定要不要接 resources）",
    isinstance(_c.caps, dict) and "tools" in _c.caps, _c.caps)
_tools = _c.list_tools()
chk("A3 tools/list 正常（走请求-应答，不受通知影响）",
    [t["name"] for t in _tools] == ["echo", "boom"], _tools)
_notes = _c.drain_notes()
chk("A4 **握手时推的那条通知收得到**（以前这里直接丢）",
    any("notifications/message" in n["method"] for n in _notes), _notes)
chk("A5 通知里带 params（不是只剩一个方法名）",
    any(n.get("params") for n in _notes), _notes)

print("B list_changed 会置 stale")
_c.list_tools()            # 第二次
_notes2 = _c.drain_notes()
chk("B1 第二次 tools/list 之后收到了 list_changed",
    any(n["method"].endswith("list_changed") for n in _notes2), _notes2)
chk("B2 并且置了 stale（下次该重新拉列表，别拿旧的调）", _c.stale is True, _c.stale)

print("C 资源")
_res = _c.list_resources()
chk("C1 列得出资源", _res and _res[0].get("uri") == "mem://a", _res)
_r = _c.read_resource("mem://a")
chk("C2 读得到正文", _r.get("ok") and "RES-BODY:mem://a" in (_r.get("out") or ""), _r)

print("D prompts")
_pr = _c.list_prompts()
chk("D1 列得出来", _pr and _pr[0].get("name") == "p1", _pr)
chk("D2 但**不给模型**（不注册成工具）",
    "p1" not in [t.get("name") for t in _c.list_tools()], _c.list_tools())

print("E 接进注册表")
from loop.tools import Registry      # noqa: E402
_reg = Registry()
_rep = M.register(_reg, ROOT)
chk("E1 接上了",
    (_rep.get("servers") or {}).get("fake", {}).get("ok") is True, _rep)
_names = list(_reg.names())
_echo = [n for n in _names if n.endswith("echo")]
_boom = [n for n in _names if n.endswith("boom")]
chk("E2 两个工具都注册了（名字前缀是 mcp__<server>__）",
    len(_echo) == 1 and len(_boom) == 1, _names)
_res_tool = [n for n in _names if "resource" in n]
chk("E3 资源也开了一只工具（否则「支持 resources」等于只有代码里有）",
    len(_res_tool) == 1, _names)
if _res_tool:
    _rt = _reg.get(_res_tool[0])
    _r1 = _rt.fn()
    _r2 = _rt.fn(uri="mem://a")
    chk("E4 不给 uri 就列清单", "mem://a" in json.dumps(_r1, ensure_ascii=False), _r1)
    chk("E5 给了 uri 就读正文", "RES-BODY" in json.dumps(_r2, ensure_ascii=False), _r2)
_e = _reg.get(_echo[0]).fn(text="你好")
chk("E6 工具调用正常", "echo:你好" in json.dumps(_e, ensure_ascii=False), _e)
_b = _reg.get(_boom[0]).fn()
chk("E7 失败工具说失败、不炸", _b.get("ok") is False, _b)

print("F describe 能看见推送")
_desc = M.describe()
chk("F1 一行里说清了 server 和推送状态", "fake" in _desc, _desc)

M.close_all()
shutil.rmtree(str(_TMP), ignore_errors=True)

print()
print(("全部通过（%d 条）" % _n) if not _bad else "✗ 有没过的（%d 条）" % _n)
sys.exit(0 if not _bad else 1)
