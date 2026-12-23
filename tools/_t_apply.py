# -*- coding: utf-8 -*-
"""一次性探针：子 agent 交出来的 diff，`git apply` 到底咬不咬得动。

这是"合并入口"的地基。第一版生成 diff 时，新增/删除的文件只把行前面加了 `+`，
看起来像 diff，**git 读不出文件名和行号范围，直接拒绝**。
所以必须真拿 git 试，不能只看字符串像不像。
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from loop import sandbox as SB            # noqa: E402

W = Path(tempfile.mkdtemp(prefix="apd-"))
REPO = W / "repo"
REPO.mkdir()
ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % detail))
    ok = ok and bool(cond)


def git(*args, **kw):
    return subprocess.run(["git", "-C", str(REPO),
                           "-c", "user.email=t@t", "-c", "user.name=t"] + list(args),
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", **kw)


(REPO / "a.txt").write_text("第一行\n第二行\n第三行\n", encoding="utf-8")
(REPO / "b.txt").write_text("要被删掉的\n", encoding="utf-8")
git("init", "-q")
git("add", "-A")
git("commit", "-qm", "init")

WS = W / "ws"
SB.create(REPO, WS)
(WS / "a.txt").write_text("第一行\n改过的第二行\n第三行\n", encoding="utf-8")
(WS / "b.txt").unlink()
(WS / "c.txt").write_text("全新文件\n第二行\n", encoding="utf-8")

d = SB.diff(REPO, WS)
print("---- diff ----")
print(d["text"])
print("---- stat ----", d["stat"])
print()

chk("stat 认出三处（改一个 / 删一个 / 新增一个）",
    d["stat"]["modified"] == 1 and d["stat"]["removed"] == 1
    and d["stat"]["added"] == 1, d["stat"])

chkk = git("apply", "--check", "--whitespace=nowarn", "-", input=d["text"])
chk("git apply --check 通过（语法/上下文都对得上）",
    chkk.returncode == 0, (chkk.stderr or "")[:400])

got = git("apply", "--whitespace=nowarn", "-", input=d["text"])
chk("git apply 真的打上了", got.returncode == 0, (got.stderr or "")[:400])
chk("改过的文件内容正确",
    (REPO / "a.txt").read_text(encoding="utf-8") == "第一行\n改过的第二行\n第三行\n",
    (REPO / "a.txt").read_text(encoding="utf-8"))
chk("删掉的文件真的没了", not (REPO / "b.txt").exists())
chk("新增的文件出现且内容对",
    (REPO / "c.txt").exists()
    and (REPO / "c.txt").read_text(encoding="utf-8") == "全新文件\n第二行\n",
    (REPO / "c.txt").read_text(encoding="utf-8") if (REPO / "c.txt").exists() else "没有")

# ★ 打过之后再打一次：应当被拒（这就是"工作区已经变了"时人要看到的提示）
again = git("apply", "--check", "--whitespace=nowarn", "-", input=d["text"])
chk("同一段 diff 再打一次会被拒（不会悄悄改坏）", again.returncode != 0,
    "居然又打上了")

shutil.rmtree(W, ignore_errors=True)
print("\n结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
