#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每轮派发上限（focus_max）的行为验收

验四件事：
  1. `_cap_focus` 的截断与 deferred；
  2. 规划者一次挑多条时，L4 默认只派 1 条，其余留到下一轮；
  3. 规划者没说话时，程序兜底也遵守同一上限；
  4. focus_max=0 不限、focus_max=2 生效；deferred 会写进任务书。

导出物：末行「focus 上限行为验收：全部通过」，`bin/accept.py` 认这一句。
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


chk("1a 上限 1 截断", J._cap_focus([1, 2, 3], 1) == ([1], [2, 3]))
chk("1b 上限 0 不限", J._cap_focus([1, 2, 3], 0) == ([1, 2, 3], []))
chk("1c 不足上限不拆", J._cap_focus([1], 3) == ([1], []))

TMP = Path(tempfile.mkdtemp(prefix="_fc_"))
(TMP / "contract").mkdir(parents=True)
(TMP / "contract" / "done.json").write_text(json.dumps({
    "done": [{"claim": "第 %d 条" % i, "check": "x", "pass": "y"} for i in range(1, 5)]
}, ensure_ascii=False), encoding="utf-8")


class R:
    def __init__(self, rc, out):
        self.returncode = rc
        self.stdout = out
        self.stderr = ""


_orig = J.subprocess.run


def run_focus(job):
    memo = {"before": {}}
    return J._focus(TMP, 1, job, memo)


J.subprocess.run = lambda *a, **k: R(0, 'FOCUS {"focus":[1,2,3],"why":"x","declined":[]}\n')
f = run_focus({"crew": "l4", "focus_max": 1})
chk("2a L4 默认只派 1 条", f["ids"] == [1], str(f))
chk("2b 多挑的留到下一轮", f["deferred"] == [2, 3], str(f))
chk("2c 来源仍是规划者", f["by"] == "planner")

f0 = run_focus({"crew": "l4", "focus_max": 0})
chk("3a focus_max=0 不限", f0["ids"] == [1, 2, 3] and not f0["deferred"], str(f0))
f2 = run_focus({"crew": "l4", "focus_max": 2})
chk("3b focus_max=2 生效", f2["ids"] == [1, 2] and f2["deferred"] == [3], str(f2))

J.subprocess.run = lambda *a, **k: R(1, "")
fb = run_focus({"crew": "l4", "focus_max": 1})
chk("4a 兜底也遵守上限", fb["ids"] == [1] and fb["deferred"] == [2, 3, 4], str(fb))
J.subprocess.run = _orig

txt = J._render_focus(f, TMP)
chk("5 任务书写明留到下一轮", "留到下一轮" in txt and "第 2、3 条" in txt, txt[-400:])

print("")
if bad:
    print("===== %d/%d 通过 · 失败 %d =====" % (ok, tot, len(bad)))
    for n, h in bad:
        print("  ✗ %s ← %s" % (n, h))
    sys.exit(1)
print("===== %d/%d 通过 =====" % (ok, tot))
print("focus 上限行为验收：全部通过")
