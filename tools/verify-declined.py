#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「这一轮明确不做」（declined）的行为验收

验四件事：
  1. 规划者给的 declined 能被清洗成稳定形状（字典/字符串、去空、限条数）；
  2. 它不会和 `rejected`（非法编号被丢掉）混为一谈；
  3. 上一轮的 declined 能被下一轮读到；
  4. 它真的会写进这一轮的任务书（含"为什么不做"和"只是这一轮"）。

导出物：末行「declined 行为验收：全部通过」，`bin/accept.py` 认这一句。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
import job as J  # noqa: E402

ok = 0
tot = 0
bad = []


def chk(name: str, cond, hint: str = "") -> None:
    global ok, tot
    tot += 1
    if cond:
        ok += 1
        print("✓ %s" % name)
    else:
        bad.append((name, hint))
        print("✗ %s%s" % (name, ("  ← " + hint) if hint else ""))


raw = [{"what": " 不改 UI 配色 ", "why": " 这一轮先把接口对齐 "},
       "不做部署",
       {"what": "", "why": "空的要丢掉"},
       {"why": "没有 what 的也要丢掉"}]
c = J._clean_declined(raw)
chk("1a 清洗成 {what, why}", c[0] == {"what": "不改 UI 配色", "why": "这一轮先把接口对齐"}, str(c))
chk("1b 字符串形式也收", c[1]["what"] == "不做部署", str(c))
chk("1c 空条目被丢掉", len(c) == 2, str(c))
chk("1d 最多 6 条", len(J._clean_declined([{"what": "x%d" % i} for i in range(9)])) == 6)

picked, rejected = J._pick_focus({"focus": [1, 99, "abc"]}, [1, 2])
chk("2 rejected 仍是「非法编号」，和 declined 不是一回事",
    picked == [1] and len(rejected) == 2 and "declined" not in str(rejected),
    str((picked, rejected)))

TMP = Path(tempfile.mkdtemp(prefix="_dc_"))
(TMP / "r1").mkdir(parents=True)
(TMP / "r1" / "memo.json").write_text(json.dumps({
    "focus": {"by": "planner", "ids": [1],
              "declined": [{"what": "不改数据库结构", "why": "等接口稳定"}]}
}, ensure_ascii=False), encoding="utf-8")
prev = J._prev_declined(TMP, 2)
chk("3a 下一轮读得到上一轮的 declined", prev and prev[0]["what"] == "不改数据库结构", str(prev))
chk("3b 第 1 轮没有上一轮", J._prev_declined(TMP, 1) == [])

(TMP / "contract").mkdir(exist_ok=True)
(TMP / "contract" / "done.json").write_text(json.dumps({
    "done": [{"claim": "接口可用", "check": "x", "pass": "y"},
             {"claim": "页面能开", "check": "x", "pass": "y"},
             {"claim": "文档补齐", "check": "x", "pass": "y"}]
}, ensure_ascii=False), encoding="utf-8")
f = {"by": "planner", "ids": [1, 2], "why": "先打地基",
     "declined": [{"what": "不改数据库结构", "why": "等接口稳定"}]}
txt = J._render_focus(f, TMP)
chk("4a 任务书里出现「这一轮明确不做」", "这一轮明确不做" in txt, txt[-400:])
chk("4b 带上了原因", "等接口稳定" in txt, txt[-400:])
chk("4c 说清只是这一轮，不是永远不做", "不是永远不做" in txt, txt[-400:])
chk("4d 先后提醒仍然保留", "不是「其余判据可以不看」" in txt, txt[-300:])

print("")
if bad:
    print("===== %d/%d 通过 · 失败 %d =====" % (ok, tot, len(bad)))
    for n, h in bad:
        print("  ✗ %s ← %s" % (n, h))
    sys.exit(1)
print("===== %d/%d 通过 =====" % (ok, tot))
print("declined 行为验收：全部通过")
