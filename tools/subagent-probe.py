#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""子 agent 可行性探针 —— **一次性的**，不进验收链。

要回答的问题只有一句：**同一个进程里同时跑两个 LOOP.run()，会不会互相污染？**

只靠读代码能猜出三处嫌疑，但猜不算数。这里三个场景，每个都实测：
  A 读记账 —— 子 agent 读过的文件，父 agent 会不会以为自己也读过（绕过"先读后改"）
  B 停止回调 —— 停一个会不会把另一个也停了
  C 事件流 —— 两个 Session 写同一目录，序号会不会重号

★ 这三处 2026-10-23 都实测串过，当轮修掉。这个脚本留着的用途是：
  以后动了 provider / tools / session 任何一处，跑一遍确认没退回去。

用法：python tools/subagent-probe.py
"""
from __future__ import annotations

import json
import shutil
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loop import loop as LOOP                       # noqa: E402
from loop.provider import MockProvider, Reply        # noqa: E402
from loop.session import Session                    # noqa: E402
from loop.tools import default_registry             # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "runs" / "_probe_sub"


def line(t: str = "") -> None:
    print(t)


# ───────────────────── A 读记账要各记各的 ─────────────────────

def probe_read_state() -> bool:
    """父读 a、子读 b，看两边会不会互相"看见"对方读的东西。"""
    line("=" * 66)
    line("A 读记账：每个 Registry 一本账？")
    line("=" * 66)

    f1, f2 = WORK / "a.txt", WORK / "b.txt"
    f1.write_text("父的文件\n", encoding="utf-8")
    f2.write_text("子的文件\n", encoding="utf-8")

    parent = default_registry(ROOT)
    child = default_registry(ROOT)

    child.get("read_file")({"path": str(f2)})      # 子读了 b.txt
    line("  子 agent 读了 b.txt")
    line("  子的账本里：%s" % [Path(k).name for k in child.ledger])
    line("  父的账本里：%s" % ([Path(k).name for k in parent.ledger] or "（空）"))

    leaked = str(f2.resolve()) in parent.ledger
    line()
    if leaked:
        line("  ⇒ 串了。父 agent 能直接改 b.txt 而**绕过「先读后改」那道门**。")
    else:
        line("  ⇒ 各记各的。父 agent 拿不到子读过什么，那道门还在。")

    # 再验一步：父拿 edit_file 改 b.txt 应当被"没读过"拦住
    shutil.copy2(f2, WORK / "b.txt.stage")
    r = parent.get("edit_file")({"path": str(f2), "old_string": "子的文件",
                                "new_string": "父改的"})
    blocked = (not r.get("ok")) and ("必须先读" in (r.get("error") or ""))
    line("  父直接改 b.txt → %s" % ("被拦住了（对）" if blocked else "**放行了**"))
    line("    （%s）" % (r.get("error") or "")[:70])
    return leaked or not blocked


# ───────────────────── B 停止互不影响 ─────────────────────

class Slow(MockProvider):
    """每轮慢一点，好让两条循环真的重叠。

    ★ 故意**不走剧本**：走剧本的话跑到第二轮就 "剧本用完了" 抛错，
      那个错会被误读成"被对方的停止干扰了"——探针本身的错法。
    """

    def __init__(self, delay=0.12):
        super().__init__([])
        self.delay = delay
        self.calls = 0
        self.lock = threading.Lock()

    def chat(self, messages, tools, should_stop=None):
        with self.lock:
            self.calls += 1
        time.sleep(self.delay)
        return Reply(text="还差一点")


def probe_should_stop() -> bool:
    line()
    line("=" * 66)
    line("B 停止回调：停一个会不会把另一个也停了？")
    line("=" * 66)

    shared = Slow()
    child_status = {}

    def child_go():
        r = LOOP.run("子任务", shared, default_registry(ROOT),
                     lambda a: {"ok": False, "reason": "还差一点"},
                     max_turns=3)
        child_status["r"] = r["status"]

    t = threading.Thread(target=child_go)
    t.start()
    time.sleep(0.05)                     # 让子先跑一轮

    # 父用**同一个 provider 实例**，一开场就要停
    rp = LOOP.run("父任务", shared, default_registry(ROOT),
                  lambda a: {"ok": False, "reason": "还差一点"},
                  max_turns=3, should_stop=lambda: True)
    t.join()

    line("  父：%s（一开场就要求停）" % rp["status"])
    line("  子：%s" % child_status.get("r"))
    line("  两边的模型调用合计：%d" % shared.calls)
    line()
    # ★ 判据只问一件事：**子有没有跟着父停**。
    #   不能写死"子必须跑到 budget"——2026-10-26 这里假警过一次：
    #   Slow 回的是"没有工具调用的一句话"，那在 loop 里就是**最终答复**出口（success），
    #   而判据还停在"轮数用尽=budget"的旧认知上，于是把正常出口读成了串扰。
    #   ⇒ 子只要是"自己走出去的"（不是 paused）就说明互不干扰。
    ok = (rp["status"] == "paused"
          and child_status.get("r") not in (None, "paused"))
    if ok:
        line("  ⇒ 各停各的。父停了，子照常跑到自己的出口。")
    else:
        line("  ⇒ 串了：一方的停止影响到了另一方。")
    return not ok


# ───────────────────── C 事件序号不重号 ─────────────────────

def probe_session_seq() -> bool:
    line()
    line("=" * 66)
    line("C 事件流：两个 Session 写同一目录，序号会不会重号？")
    line("=" * 66)
    d = WORK / "shared_session"
    shutil.rmtree(d, ignore_errors=True)
    s1, s2 = Session(d), Session(d)
    line("  两个 Session 指向**同一个目录**（子 agent 本来该各用各的，这里故意撞）")

    def spam(s, n, tag):
        for i in range(n):
            s.emit("probe", tag=tag, i=i)

    ts = [threading.Thread(target=spam, args=(s1, 20, "A")),
          threading.Thread(target=spam, args=(s2, 20, "B"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    rows = [json.loads(x) for x in
            s1.events_path.read_text(encoding="utf-8").splitlines() if x.strip()]
    seqs = [r["seq"] for r in rows]
    dup = len(seqs) - len(set(seqs))
    line("  写了 %d 行，去重后 %d 个序号 ⇒ 重号 %d 个" % (len(rows), len(set(seqs)), dup))
    line()
    if dup:
        line("  ⇒ 重号。按 seq 排序 / 断点续读 / 去重全部失效，")
        line("    而界面上只表现为\"顺序有点乱\"。")
    else:
        line("  ⇒ 没重号，序号接得上。")
    return dup > 0


def main() -> int:
    WORK.mkdir(parents=True, exist_ok=True)
    a = probe_read_state()
    b = probe_should_stop()
    c = probe_session_seq()
    line()
    line("=" * 66)
    line("结论")
    line("=" * 66)
    line("  A 读记账串了：%s" % ("是" if a else "否"))
    line("  B 停止互相干扰：%s" % ("是" if b else "否"))
    line("  C 事件序号重号：%s" % ("是" if c else "否"))
    line()
    if a or b or c:
        line("  ⇒ 还不能跑子 agent：上面这几处会让某道防线悄悄失效，而且不报错。")
    else:
        line("  ⇒ 框架层这三处已经不互相污染，**可以**在同一进程里跑多个 agent。")
        line("    但「子 agent 怎么被父验收、能不能改文件、上下文怎么传」还没定 ——")
        line("    那些是设计问题，不是这一层能回答的。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
