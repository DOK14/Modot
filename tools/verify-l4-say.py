#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L4 运行中插话 + 可配置 Git 模板的行为验收

验四件事：
  1. `_job_say` 会把细节写进 notes.jsonl，并投给正在跑的那一轮；
  2. 下一轮 `_memo` 会把"人补充的细节"写进任务书；
  3. Git 模板可保存、可回读（不是写死在代码里）。

导出物：末行「L4 插话行为验收：全部通过」，`bin/accept.py` 认这一句。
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

TMP = Path(tempfile.mkdtemp(prefix="_say_"))
os.environ["HARNESS_DATA"] = str(TMP)

import server as SV  # noqa: E402
import job as J      # noqa: E402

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


D = TMP / "runs" / "jobs" / "job-x"
(D / "r1").mkdir(parents=True)
(D / "r1" / "session.json").write_text(json.dumps({"status": "running"}), encoding="utf-8")

code, out = SV._job_say("job-x", "别改 UI，先把接口对齐")
chk("1a 插话成功", code == 200 and out.get("ok") is True, str(out))
chk("1b 正在跑的那一轮收到了通知", out.get("delivered") is True, str(out))
notes = (D / "notes.jsonl").read_text(encoding="utf-8")
chk("1c 细节落盘", "别改 UI" in notes, notes)
box = list((D / "r1" / "notices").glob("*.json"))
chk("1d 通知文件确实在", len(box) == 1, str(box))
if box:
    body = json.loads(box[0].read_text(encoding="utf-8"))
    chk("1e 通知里是人的原话", "别改 UI" in body.get("text", ""), body.get("text", ""))

code2, out2 = SV._job_say("job-x", "   ")
chk("2 空内容被拒", code2 == 400, str(out2))

memo, text = J._memo(D, 2)
chk("3a 下一轮任务书带「人补充的细节」", "人补充的细节" in text, text[-400:])
chk("3b 原话也进去了", "别改 UI" in text, text[-400:])

code3, out3 = SV._gflow_config_save({"codeowners": "app/ @me\n", "pr_template": "## 测试\n"})
chk("4a 模板保存成功", code3 == 200 and out3.get("ok"), str(out3))
cfg = SV._gflow_config()
chk("4b 模板能回读", cfg["codeowners"] == "app/ @me\n" and cfg["pr_template"] == "## 测试\n", str(cfg))

print("")
if bad:
    print("===== %d/%d 通过 · 失败 %d =====" % (ok, tot, len(bad)))
    for n, h in bad:
        print("  ✗ %s ← %s" % (n, h))
    sys.exit(1)
print("===== %d/%d 通过 =====" % (ok, tot))
print("L4 插话行为验收：全部通过")
