#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""读协议（分页 / 截断 / 读不到的 id 不出现）的行为验收

验五件事：
  1. `page()` 的分页形状与 next_offset；
  2. `clip()` 截断必须带原长和续读入口；
  3. `visible()` 把读不到的条目藏掉并计数；
  4. `_recent_runs` 走同一形状，且读不出来的 summary 不出现；
  5. 轮次事件接口支持 offset/limit，并给 total/next_offset。

导出物：末行「读协议行为验收：全部通过」，`bin/accept.py` 认这一句。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "bin"))

TMP = Path(tempfile.mkdtemp(prefix="_pg_"))
os.environ["HARNESS_DATA"] = str(TMP)          # 必须在 import server 之前

from loop.paged import page, clip, visible       # noqa: E402
from loop import tools as T                     # noqa: E402
import server as SV                             # noqa: E402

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


# 1. page
p1 = page(list(range(5)), offset=0, limit=2)
chk("1a 第一页两条", p1["items"] == [0, 1] and p1["next_offset"] == 2, str(p1))
p2 = page(list(range(5)), offset=4, limit=2)
chk("1b 最后一页 next_offset 为 null", p2["items"] == [4] and p2["next_offset"] is None, str(p2))
p3 = page(list(range(5)), offset=99, limit=2)
chk("1c 越界返回空页不报错", p3["items"] == [] and p3["next_offset"] is None, str(p3))

# 2. clip
c = clip("x" * 5000, limit=100, hard=200, read_pointer="file://a.txt")
chk("2a 截断带原长", c["chars"] == 5000 and c["truncated"] is True, str(c)[:200])
chk("2b 带续读入口", c["read_pointer"] == "file://a.txt", str(c["read_pointer"]))
c2 = clip("短", limit=100)
chk("2c 没截断时不给续读入口", c2["truncated"] is False and c2["read_pointer"] is None)

# 3. visible
vis, hidden = visible([{"id": 1, "ok": True}, {"id": 2, "ok": False}, {"id": 3, "ok": True}],
                      lambda x: x["ok"])
chk("3 读不到的不出现，并计数", [x["id"] for x in vis] == [1, 3] and hidden == 1, str((vis, hidden)))

# 4. _recent_runs
(TMP / "runs" / "a").mkdir(parents=True)
(TMP / "runs" / "b").mkdir(parents=True)
(TMP / "runs" / "c").mkdir(parents=True)
(TMP / "runs" / "a" / "summary.json").write_text(json.dumps({"at": "2026-01-01", "status": "ok"}),
                                                 encoding="utf-8")
(TMP / "runs" / "b" / "summary.json").write_text("{ 这不是 json", encoding="utf-8")
(TMP / "runs" / "c" / "summary.json").write_text(json.dumps({"at": "2026-01-02", "status": "ok"}),
                                                 encoding="utf-8")
rr = T._recent_runs(limit=1, repo_root=TMP)
chk("4a 分页形状", rr.get("next_offset") == 1 and len(rr["items"]) == 1, str(rr)[:300])
chk("4b 读不出来的不出现", rr.get("hidden") == 1 and rr.get("total") == 2, str(rr.get("hidden")))
rr2 = T._recent_runs(limit=1, offset=1, repo_root=TMP)
chk("4c 第二页有内容且 next_offset 为 null", len(rr2["items"]) == 1 and rr2["next_offset"] is None)
chk("4d 旧的 shown 别名还在", rr["shown"] == rr["items"])

# 5. 轮次事件接口分页
D = TMP / "runs" / "jobs" / "job-x" / "r1"
D.mkdir(parents=True)
(D / "session.json").write_text(json.dumps({"status": "ended", "turns": 3}), encoding="utf-8")
with (D / "events.jsonl").open("w", encoding="utf-8") as f:
    for i in range(1, 6):
        f.write(json.dumps({"seq": i, "act": "say", "text": "第 %d 条" % i},
                           ensure_ascii=False) + "\n")
e1 = SV._job_round_events("job-x", 1, limit=2)
chk("5a 事件第一页两条", len(e1["events"]) == 2 and e1["next_offset"] == 2, str(e1)[:200])
chk("5b total 是总数", e1["total"] == 5)
e2 = SV._job_round_events("job-x", 1, offset=4, limit=2)
chk("5c 最后一页 next_offset 为 null", len(e2["events"]) == 1 and e2["next_offset"] is None)
e3 = SV._job_round_events("job-x", 1)
chk("5d 不传 limit 保持旧行为：全给", len(e3["events"]) == 5)

print("")
if bad:
    print("===== %d/%d 通过 · 失败 %d =====" % (ok, tot, len(bad)))
    for n, h in bad:
        print("  ✗ %s ← %s" % (n, h))
    sys.exit(1)
print("===== %d/%d 通过 =====" % (ok, tot))
print("读协议行为验收：全部通过")
