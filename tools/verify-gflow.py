#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安全 Git 工作流（gflow）的行为验收

用一个临时的裸仓库当 origin，验五件事：
  1. `start` 能从最新 main 切出 agent 分支；
  2. 别人更新了 main，`sync` 能把当前分支 rebase 上去（无冲突时）；
  3. 有冲突时 `sync` 返回 3、列出文件、**不替人解**；
  4. `finish` 遇到冲突同样停下；
  5. `finish --push` 在共享分支上被拒绝。

导出物：末行「gflow 行为验收：全部通过」，`bin/accept.py` 认这一句。
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GFLOW = ROOT / "bin" / "gflow.py"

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


def git(args, cwd, check=True):
    p = subprocess.run(["git"] + list(args), cwd=str(cwd), capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if check and p.returncode != 0:
        raise RuntimeError("git %s: %s" % (args, (p.stdout or "") + (p.stderr or "")))
    return p


def flow(args, cwd):
    return subprocess.run([sys.executable, str(GFLOW), "--cwd", str(cwd)] + list(args),
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


TMP = Path(tempfile.mkdtemp(prefix="_gf_"))
ORIGIN = TMP / "origin.git"
SEED = TMP / "seed"
WORK = TMP / "work"

subprocess.run(["git", "init", "--bare", str(ORIGIN)], check=True, capture_output=True)
subprocess.run(["git", "clone", str(ORIGIN), str(SEED)], check=True, capture_output=True)
for repo in (SEED,):
    git(["config", "user.email", "t@example.com"], repo)
    git(["config", "user.name", "tester"], repo)
(SEED / "app.txt").write_text("v1\n", encoding="utf-8")
(SEED / "other.txt").write_text("o1\n", encoding="utf-8")
git(["add", "."], SEED)
git(["commit", "-m", "base"], SEED)
git(["branch", "-M", "main"], SEED)
git(["push", "-u", "origin", "main"], SEED)

subprocess.run(["git", "clone", str(ORIGIN), str(WORK)], check=True, capture_output=True)
git(["config", "user.email", "t@example.com"], WORK)
git(["config", "user.name", "tester"], WORK)

# 1. start
r1 = flow(["start", "修-subtotal"], WORK)
chk("1a start 成功", r1.returncode == 0, (r1.stderr or r1.stdout)[-300:])
b = git(["rev-parse", "--abbrev-ref", "HEAD"], WORK).stdout.strip()
chk("1b 切到 agent 分支", b.startswith("agent/"), b)

# 我在分支上改一点
(WORK / "app.txt").write_text("v1\nwork-line\n", encoding="utf-8")
git(["add", "."], WORK)
git(["commit", "-m", "work 1"], WORK)

# 同事在 main 上改了**别的**文件
(SEED / "other.txt").write_text("o2\n", encoding="utf-8")
git(["add", "."], SEED)
git(["commit", "-m", "colleague other"], SEED)
git(["push"], SEED)

# 2. sync 无冲突
r2 = flow(["sync"], WORK)
chk("2a 无冲突时 sync 成功", r2.returncode == 0, (r2.stderr or r2.stdout)[-300:])
log = git(["log", "--oneline", "-3"], WORK).stdout
chk("2b 同事的提交已经在我前面", "colleague other" in log and "work 1" in log, log)

# 3. 制造冲突：同一行两边都改
(WORK / "app.txt").write_text("work-conflict\nwork-line\n", encoding="utf-8")
git(["add", "."], WORK)
git(["commit", "-m", "work conflict"], WORK)
(SEED / "app.txt").write_text("seed-conflict\n", encoding="utf-8")
git(["add", "."], SEED)
git(["commit", "-m", "colleague conflict"], SEED)
git(["push"], SEED)

r3 = flow(["sync"], WORK)
_out3 = (r3.stdout or "") + (r3.stderr or "")
chk("3a 有冲突返回 3", r3.returncode == 3, "rc=%s %s" % (r3.returncode, _out3[-300:]))
chk("3b 列出冲突文件", "app.txt" in _out3, _out3[-300:])
chk("3c 明说需要人来取舍，不替人解", "需要人" in _out3 and "rebase --continue" in _out3, _out3[-400:])
git(["rebase", "--abort"], WORK)

# 4. finish 遇到冲突也停
r4 = flow(["finish"], WORK)
chk("4 finish 遇冲突同样返回 3", r4.returncode == 3, "rc=%s" % r4.returncode)
git(["rebase", "--abort"], WORK)

# 5. 共享分支不许 finish --push
git(["switch", "main"], WORK)
r5 = flow(["finish", "--push"], WORK)
chk("5 共享分支拒绝 finish --push", r5.returncode == 2 and "共享分支" in (r5.stderr or r5.stdout),
    (r5.stderr or r5.stdout)[-300:])

print("")
if bad:
    print("===== %d/%d 通过 · 失败 %d =====" % (ok, tot, len(bad)))
    for n, h in bad:
        print("  ✗ %s ← %s" % (n, h))
    sys.exit(1)
print("===== %d/%d 通过 =====" % (ok, tot))
print("gflow 行为验收：全部通过")
