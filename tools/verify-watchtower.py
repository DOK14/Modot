#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""观察哨的行为验收 —— 真跑一遍，不看源码猜

验七件事：
  1. 登记**永远成功**：两个委托同时登记同一路径，两边都 ok，且互相看得见；
  2. 同委托多轮不算冲突（自己不能跟自己撞）；
  3. 心跳过期就不算数（异常退出留下的假登记会自己失效）；
  4. 观察哨能认出争用，并且只投给**正在跑**的那一轮；
  5. 通知被取走后不会重复投（移动文件语义）；
  6. 冷却期内不重复投（防刷屏）；
  7. **它不拦人**：有冲突时写文件照样成功 —— 这是"目击者不是闸门"的底线。

导出物：末行「观察哨行为验收：全部通过」，`bin/accept.py` 认这一句。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="_wt_"))
os.environ["HARNESS_DATA"] = str(TMP)          # 必须在 import loop.* 之前：claims 在 import 时定根

from loop import claims as CL                   # noqa: E402
sys.path.insert(0, str(ROOT / "bin"))
import watchtower as WT                         # noqa: E402
import loop.loop as LP                          # noqa: E402
from loop import tools as T                     # noqa: E402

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


TARGET = TMP / "work" / "shared.py"
TARGET.parent.mkdir(parents=True, exist_ok=True)
TARGET.write_text("x = 1\n", encoding="utf-8")

# ── 1. 登记永远成功，且互相看得见 ──
r1 = CL.claim(TARGET, job="job-a", pid=111)
r2 = CL.claim(TARGET, job="job-b", pid=222)
chk("1a 第一个委托登记成功", r1.get("ok") is True, str(r1))
chk("1b 第二个委托也成功（不是锁，不拒绝）", r2.get("ok") is True, str(r2))
chk("1c 第二个看得见第一个", [x.get("job") for x in r2.get("others") or []] == ["job-a"],
    str(r2.get("others")))
chk("1d 冲突时带回一句能读懂的话", "job-a" in str(r2.get("note") or ""), str(r2.get("note")))

# ── 2. 同委托多轮不算冲突 ──
# ★ 这里要断言的是"不把自己列成对手"，不是"看不见别人" ——
#   第一版写成了后者，报红的是测试自己的语义，不是代码。
r3 = CL.claim(TARGET, job="job-a", pid=333)
_others = [x.get("job") for x in r3.get("others") or []]
chk("2 同委托再登记，不把自己列成对手", _others == ["job-b"], str(_others))

# ── 3. 心跳过期就不算数 ──
old = (dt.datetime.now() - dt.timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
f = CL.path_for(TARGET, "job-b")
obj = json.loads(f.read_text(encoding="utf-8"))
obj["heartbeat"] = old
f.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
names = [h.get("job") for h in CL.who(TARGET)]
chk("3 心跳过期的不算活人", "job-b" not in names, str(names))
# 复原，后面还要用
CL.claim(TARGET, job="job-b", pid=222)

# ── 4. 认出争用，只投给正在跑的那一轮 ──
JA = TMP / "runs" / "jobs" / "job-a"
(JB := TMP / "runs" / "jobs" / "job-b")
(JA / "r1").mkdir(parents=True, exist_ok=True)
(JB / "r1").mkdir(parents=True, exist_ok=True)
(JA / "r1" / "session.json").write_text(json.dumps({"status": "running"}), encoding="utf-8")
(JB / "r1" / "session.json").write_text(json.dumps({"status": "ended"}), encoding="utf-8")

s = WT.scan_once(cooldown=1800)
chk("4a 认出一组争用", s["conflicts"] == 1, json.dumps(s, ensure_ascii=False))
acted = (s["acted"] or [{}])[0]
chk("4b 只投给正在跑的 job-a", acted.get("delivered") == ["job-a"], str(acted))
box = JA / "r1" / "notices"
files = sorted(box.glob("*.json")) if box.is_dir() else []
chk("4c 通知真的落到会话目录", len(files) == 1, str(files))
if files:
    body = json.loads(files[0].read_text(encoding="utf-8"))
    chk("4d 通知里点了对方的名字", "job-b" in body.get("text", ""), body.get("text", ""))

# ── 5. 取走不重复 ──
class _S:
    dir = JA / "r1"


got1 = LP._take_notices(_S())
got2 = LP._take_notices(_S())
chk("5a 第一次取到 1 条", len(got1) == 1, str(got1))
chk("5b 第二次取到 0 条（不重复投）", got2 == [], str(got2))
chk("5c 取走的留在 read/ 里可查", len(list((JA / "r1" / "notices" / "read").glob("*.json"))) == 1)

# ── 6. 冷却期不刷屏 ──
# 上面的 scan_once 已经 mark 过，再扫一次应当跳过
s2 = WT.scan_once(cooldown=1800)
chk("6 冷却期内不重复投", s2["conflicts"] == 1 and not s2["acted"], json.dumps(s2, ensure_ascii=False))
s3 = WT.scan_once(cooldown=0)
chk("6b 冷却设为 0 就能再投（冷却不是关闭）", bool(s3["acted"]), json.dumps(s3, ensure_ascii=False))

# ── 7. 第一次撞上只警告，不拦 ──
os.environ["HARNESS_JOB"] = "job-b"
w = T._write_file("shared.py", "x = 2\n", overwrite=True, root=TMP / "work")
chk("7a 第一次撞上照样能写（保留模型自主权）", w.get("ok") is True, str(w)[:300])
chk("7b 写的时候把对手名字带回来了", "job-a" in (w.get("shared_with") or []),
    str(w.get("shared_with")))
chk("7c 文件真的被写了", (TMP / "work" / "shared.py").read_text(encoding="utf-8") == "x = 2\n")

# ── 8. 已经被提醒过还执意要写 ⇒ 拦这一次，但不停任务、不问人 ──
w2 = T._write_file("shared.py", "x = 3\n", overwrite=True, root=TMP / "work")
chk("8a 第二次执意写被拦", w2.get("ok") is False and w2.get("blocked_by") == "cross_session",
    str(w2)[:300])
chk("8b 拦但不停任务（不需要人来授权）", not w2.get("needs_human"), str(w2.get("needs_human")))
chk("8c 拦下的是**这一次写**，文件没被覆盖",
    (TMP / "work" / "shared.py").read_text(encoding="utf-8") == "x = 2\n")
chk("8d 结果里点了拦它的是谁", "job-a" in str(w2.get("error") or ""), str(w2.get("error")))
_blocks = [json.loads(x) for x in (TMP / "runs" / "watch.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
chk("8e 拦截已经外显记录", any(b.get("kind") == "write_blocked" and b.get("blocked") == "job-b"
                              for b in _blocks), str(_blocks)[-300:])
_notes = [json.loads(x.read_text(encoding="utf-8")) for x in (JA / "r1" / "notices").glob("*.json")]
chk("8f 拦人的一方也被告知「我拦了谁」", any("你拦住了" in (n.get("text") or "") for n in _notes),
    str([n.get("text") for n in _notes])[-300:])

# ── 9. 先到者可以继续（不会两边一起锁死）──
os.environ["HARNESS_JOB"] = "job-a"
wa = T._write_file("shared.py", "x = 4\n", overwrite=True, root=TMP / "work")
chk("9a 先到者第一次写", wa.get("ok") is True, str(wa)[:200])
wa2 = T._write_file("shared.py", "x = 5\n", overwrite=True, root=TMP / "work")
chk("9b 先到者被提醒过仍能继续（保护的是它的工作）", wa2.get("ok") is True, str(wa2)[:200])

# ── 10. 主动让路 ⇒ 对方立刻能写 ──
y = CL.yield_path(TARGET, "job-b", job="job-a")
chk("10a 让路登记成功", y.get("ok") is True, str(y))
os.environ["HARNESS_JOB"] = "job-b"
w3 = T._write_file("shared.py", "x = 6\n", overwrite=True, root=TMP / "work")
chk("10b 对方让路之后就能写", w3.get("ok") is True, str(w3)[:200])

# ── 11. 命令层不能成为后门 ──
T2 = TMP / "work" / "other.py"
T2.write_text("y = 1\n", encoding="utf-8")
CL.claim(T2, job="job-a")
CL.claim(T2, job="job-b", warned_about=["job-a"])
os.environ["HARNESS_JOB"] = "job-b"
c1 = T._cross_cmd_check("python " + str(T2))
chk("11a 命令里点名被拦路径 ⇒ 同样拦", c1 is not None and c1.get("blocked_by") == "cross_session",
    str(c1)[:200])
c2 = T._cross_cmd_check("python unrelated.py")
chk("11b 没点名的命令照常放行", c2 is None, str(c2))
CL.yield_path(T2, "job-b", job="job-a")
c3 = T._cross_cmd_check("python " + str(T2))
chk("11c 对方让路后命令也放行", c3 is None, str(c3))

# ── 收尾 ──
print("")
if bad:
    print("===== %d/%d 通过 · 失败 %d =====" % (ok, tot, len(bad)))
    for n, h in bad:
        print("  ✗ %s ← %s" % (n, h))
    sys.exit(1)
print("===== %d/%d 通过 =====" % (ok, tot))
print("观察哨行为验收：全部通过")
