#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_t_cost.py —— 成本换算探针

验的不是"能不能乘"，而是三件会让数字骗人的事：
  A 单位：每 100 万 token（写成每 1K 会差三个数量级，而且看起来只是小数位不对）
  B 缺字段不算零：没配单价 / 没有 token 数 ⇒ **不计价**并计数，不混进合计
  C 逐轮算，不按总量乘一次：同一会话里模型可能换过（降级链、自我/本我）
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

_TMP = Path(tempfile.mkdtemp(prefix="_probe_cost-"))
os.environ["HARNESS_PRICES"] = str(_TMP / "prices.json")
os.environ["HARNESS_DATA"] = str(_TMP)          # all_sessions 从数据根扫 runs/
NL = chr(10)

from loop import cost as C      # noqa: E402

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


print("A 换算与单位")
_r = C.set_price("m-a", 3, 6)
chk("A1 配得进去", _r.get("ok"), _r)
c = C.turn_cost("m-a", 1_000_000, 1_000_000)
chk("A2 100 万入 + 100 万出 = 3 + 6 = 9（单位是每 100 万）",
    abs((c.get("cost") or 0) - 9.0) < 1e-9, c)
c2 = C.turn_cost("m-a", 1000, 500)
chk("A3 1000 入 / 500 出 = 0.003 + 0.003 = 0.006",
    abs((c2.get("cost") or 0) - 0.006) < 1e-9, c2)
chk("A4 币种跟着走", c2.get("currency") == "USD", c2)

print("B 缺字段不算零")
c3 = C.turn_cost("没有这个模型", 1000, 1000)
chk("B1 没配单价 ⇒ cost 是 None（不是 0）", c3.get("cost") is None, c3)
chk("B2 而且说清为什么", "没配单价" in (c3.get("why") or ""), c3)
c4 = C.turn_cost("m-a", None, None)
chk("B3 没有 token 数 ⇒ 也不计价（按 0 算会让合计偏低，而偏低没人怀疑）",
    c4.get("cost") is None and "token" in (c4.get("why") or ""), c4)

print("C 逐轮算")
_s = _TMP / "runs" / "app-20260101-000000"
_s.mkdir(parents=True, exist_ok=True)
_ev = [
    {"type": "llm", "turn": 1, "model": "m-a",
     "prompt_tokens": 1_000_000, "completion_tokens": 0},
    {"type": "llm", "turn": 2, "model": "m-b",          # 换过一个模型
     "prompt_tokens": 0, "completion_tokens": 1_000_000},
    {"type": "llm", "turn": 3, "model": "没配的模型",
     "prompt_tokens": 500_000, "completion_tokens": 0},
    {"type": "tool", "turn": 3, "name": "read_file"},
]
C.set_price("m-b", 1, 2)
(_s / "events.jsonl").write_text(
    NL.join(json.dumps(x, ensure_ascii=False) for x in _ev) + NL, encoding="utf-8")
_r2 = C.session(_s)
chk("C1 只看 llm 事件（tool 不算）", _r2["turns"] == 3, _r2["turns"])
chk("C2 两个模型各按各的单价算：3 + 2 = 5",
    abs(_r2["total"] - 5.0) < 1e-9, _r2["total"])
chk("C3 没配单价的那轮**不在合计里**，但被数出来了",
    _r2["unpriced_n"] == 1 and "没配的模型" in (_r2["unpriced"] or {}), _r2["unpriced"])
chk("C4 而且明说「合计不含它们」", "不含" in (_r2["note"] or ""), _r2["note"])
chk("C5 没有 events 的会话不炸",
    C.session(_TMP / "runs" / "nope")["turns"] == 0)

print("D 多会话合计")
_r3 = C.all_sessions()
chk("D1 只有一个会话", _r3["sessions"] == 1, _r3["sessions"])
chk("D2 合计对得上", abs(_r3["total"] - 5.0) < 1e-9, _r3["total"])
chk("D3 未计价轮数也汇总", _r3["unpriced"] == 1, _r3["unpriced"])

print("E 坏文件/边界")
Path(os.environ["HARNESS_PRICES"]).write_text("{ 这不是 json", encoding="utf-8")
_d = C.load()
chk("E1 价格文件坏了不抛，按「没有单价」处理", _d.get("models") == {}, _d)
chk("E2 但留下原因", bool(_d.get("error")), _d)
chk("E3 坏了之后 rate() 返回 None，仍不猜",
    C.rate("m-a") is None, C.rate("m-a"))
chk("E4 负数单价拒收", C.set_price("m-x", -1, 1).get("ok") is False)
chk("E5 非数字拒收", C.set_price("m-x", "abc", 1).get("ok") is False)
chk("E6 describe 一行能看", "成本" in C.describe(), C.describe())

shutil.rmtree(str(_TMP), ignore_errors=True)

print()
print(("全部通过（%d 条）" % _n) if not _bad else "✗ 有没过的（%d 条）" % _n)
sys.exit(0 if not _bad else 1)
