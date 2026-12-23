#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""上下文压缩的**前置实验** —— 一次性的，不进验收链。

要回答的问题只有一个：
    **把历史 assistant 消息里的 `reasoning_content` 清掉，接口会不会拒？**

为什么先问这个
    实测一个真实会话（bench/t2-answer），上下文里 74.6% 是 assistant 的 reasoning，
    工具结果只占 15.2%。所以要压，第一刀该砍 reasoning。
    但我们踩过一次坑：DeepSeek 思考模式要求 `reasoning_content` **回传**，
    不回传就 400「reasoning_content must be passed back」。

    那个 400 到底是针对"当前这一轮刚生成的 assistant 消息"，
    还是针对"历史里所有带 reasoning 的消息"？**这决定了能不能清历史。**

    猜错了代价很大：要么白做一套压缩（清完就 400），
    要么不敢清（那就压不下去）。

测法
    同一段对话（含一条带 tool_calls 的 assistant + 一条 tool 结果），跑两次：
      A 保留 reasoning   → 期望成功
      B 清掉 reasoning   → 看是不是 400
    两次都只花几百 token。

用法
    python tools/reasoning-echo-probe.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loop.provider import Msg, OpenAICompatProvider      # noqa: E402


def load_cred() -> None:
    p = Path.home() / ".workbuddy" / "harness" / "credentials.env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def build(with_reasoning: bool) -> list[Msg]:
    """一段最小但形状正确的对话：assistant 带 tool_calls，后面跟对应的 tool 结果。"""
    a = Msg("assistant", "", tool_calls=[{
        "id": "call_1", "type": "function",
        "function": {"name": "read_file", "arguments": "{\"path\": \"README.md\"}"}}])
    if with_reasoning:
        a.reasoning = "我先看一眼 README 里有没有说明这个函数怎么用。"
    return [
        Msg("user", "README 里怎么写的？"),
        a,
        Msg("tool", '{"ok": true, "content": "README 第一行是标题。"}', tool_call_id="call_1"),
        Msg("user", "好，那再说一遍它说了什么。"),
    ]


def trial(label: str, with_reasoning: bool) -> None:
    prov = OpenAICompatProvider(profile="HARNESS")
    try:
        r = prov.chat(build(with_reasoning), [])
        print("  %-14s 成功  回复：%s" % (label, (r.text or "")[:40].replace("\n", " ")))
    except Exception as e:
        msg = str(e)
        bad = "reasoning" in msg.lower()
        print("  %-14s 失败：%s" % (label, msg[:150]))
        if bad:
            print("               ⇒ **接口在意 reasoning 是否回传**，历史也不能随便清。")


def main() -> int:
    load_cred()
    if not os.environ.get("HARNESS_API_KEY"):
        print("没有 HARNESS_API_KEY，跑不了。先配凭据。")
        return 2
    print("模型：%s @ %s" % (os.environ.get("HARNESS_MODEL"),
                            os.environ.get("HARNESS_BASE_URL")))
    print()
    print("A 保留历史 reasoning：")
    trial("带 reasoning", True)
    print("B 清掉历史 reasoning：")
    trial("不带 reasoning", False)
    print()
    print("结论看上面两行。B 成功 ⇒ 历史 reasoning 可以清（压缩第一刀砍它）。")
    print("         B 失败且提到 reasoning ⇒ 只能清更早的、或者必须保留占位。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
