#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_t_provider_retry.py —— 「重试到底还能不能救回来」的探针

为什么单独验（2026-10-27）
    机器上配了代理时（`HTTP_PROXY=http://127.0.0.1:xxxx`），urllib 走 CONNECT 会
    **就地改写传进去的 Request**：`host` 变代理地址、`selector` 变整条 URL。
    而 `chat()` 原来是"循环外建一次、重试时反复用" ——
    于是第 1 次正常，第 2 次起必然 405。

    这意味着「重试」这条路在第一次失败之后就是废的，而人看到的错误还是那个 405。

★ 怎么验才不糊弄
    不能只验"重试代码存在"。要让**第一次真的失败**，再看第二次能不能成：
      第 1 次：抛一个"连不上"（模拟真实的那次 10054）
      第 2 次：照常发真请求
    修好之后：第 2 次成功，且 attempts == 2。
    没修之前：第 2 次会因为复用对象而 405，探针红。

★ 没有凭据就 SKIP（说清楚"没验"，不冒充通过）
"""
from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loop import provider as PR       # noqa: E402

fails: list = []


def chk(name, cond, detail=""):
    if cond:
        print("  ✓ " + name)
    else:
        print("  ✗ %s%s" % (name, ("  ← %s" % (detail,)) if detail else ""))
        fails.append(name)


try:
    pv = PR.OpenAICompatProvider(profile="HARNESS")
except Exception as e:                                  # noqa: BLE001
    print("  ⊘ 没有可用的模型配置，跳过（%s）" % e)
    print("SKIP")
    sys.exit(0)

if not (getattr(pv, "base_url", "") and getattr(pv, "api_key", "")):
    print("  ⊘ 没有 key/base_url，跳过")
    print("SKIP")
    sys.exit(0)

# 让第 1 次一定"连不上"。★ 只包 _once，不动重试逻辑本身 ——
# 要验的正是"重试能不能在同一个对象被用坏之后还救回来"。
real_once = pv._once
calls = {"n": 0}


def flaky(req, should_stop=None):
    calls["n"] += 1
    if calls["n"] == 1:
        raise urllib.error.URLError("[WinError 10054] 远程主机强迫关闭了一个现有的连接。")
    return real_once(req, should_stop)

pv._once = flaky
try:
    rep = pv.chat([PR.Msg(role="user", content="只回一个字：好")], [])
    ok_call = bool(rep and (rep.text or rep.tool_calls))
except Exception as e:                                  # noqa: BLE001
    ok_call = False
    rep = None
    print("    异常：%s: %s" % (type(e).__name__, e))

chk("★★★ 第 1 次失败之后，第 2 次真的能救回来"
    "（代理会改写复用对象，所以 Request 必须每次新建）", ok_call)
chk("★★ 确实是**两次**调用就成功（不是靠把重试关掉）", calls["n"] == 2, calls["n"])

# 反例：确认代理这条路确实存在（否则这条探针什么也没证明）
proxies = urllib.request.getproxies() if hasattr(urllib.request, "getproxies") else {}
print("  · 本机代理：%s" % (proxies or "无"))

if fails:
    print("有 %d 条没过" % len(fails))
    sys.exit(1)
print("全部通过")
