# -*- coding: utf-8 -*-
"""一次性探针：同一条回复里两个 task，到底并行了没有。

只数"调了几次"证明不了并行 —— 要量墙钟。两个各 0.4 秒的子任务，
串行 ≈0.8，并行 ≈0.4。差异不在代码里，在时间上。
"""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loop import loop as LOOP            # noqa: E402
from loop.provider import Reply          # noqa: E402
from loop.tools import default_registry  # noqa: E402

W = Path(tempfile.mkdtemp(prefix="par-"))
os.environ["HARNESS_MCP"] = str(W / "nomcp.json")
os.environ["HARNESS_AGENTS"] = str(W / "noagents")
ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % detail))
    ok = ok and bool(cond)


class P:
    """父：第一轮发两个 task；子：每个睡 0.4 秒。"""
    name = "par"
    label = "par-1"
    supports_stream = False

    def __init__(self, delay=0.4):
        self.turn = 0
        self.delay = delay
        self.sub_calls = 0

    def chat(self, messages, tools, should_stop=None):
        names = [t.get("name") for t in tools]
        if "task" in names:
            self.turn += 1
            if self.turn == 1:
                return Reply(tool_calls=[
                    {"id": "a", "name": "task",
                     "args": {"prompt": "查 A", "label": "A", "subagent_type": "plan"}},
                    {"id": "b", "name": "task",
                     "args": {"prompt": "查 B", "label": "B", "subagent_type": "plan"}}])
            return Reply(text="两个都回来了")
        self.sub_calls += 1
        time.sleep(self.delay)
        return Reply(text="子结论")


p = P()
reg = default_registry(W, sub_provider=p, sub_dir=W / "sub")
t0 = time.time()
r = LOOP.run("同时查两件事", p, reg, lambda: {"ok": True}, max_turns=6)
el = time.time() - t0
print("父状态：%s，子循环调用 %d 次，总耗时 %.2fs" % (r.get("status"), p.sub_calls, el))
chk("两个子任务都真的跑到了（不是只跑一个）", p.sub_calls == 2, p.sub_calls)
chk("并行：总耗时明显小于串行（0.4×2=0.8s）", el < 0.72, "%.2fs" % el)

# 并发闸：一次派 5 个，最多同时 4 个 —— 5×0.3 全并行是 0.3，闸在 4 就至少 0.6
class P5(P):
    def chat(self, messages, tools, should_stop=None):
        names = [t.get("name") for t in tools]
        if "task" in names:
            self.turn += 1
            if self.turn == 1:
                return Reply(tool_calls=[
                    {"id": str(i), "name": "task",
                     "args": {"prompt": "查 %d" % i, "label": str(i),
                              "subagent_type": "plan"}} for i in range(5)])
            return Reply(text="都回来了")
        self.sub_calls += 1
        time.sleep(0.3)
        return Reply(text="子结论")


p5 = P5(delay=0.3)
reg5 = default_registry(W, sub_provider=p5, sub_dir=W / "sub5")
t0 = time.time()
r5 = LOOP.run("同时查五件事", p5, reg5, lambda: {"ok": True}, max_turns=6)
el5 = time.time() - t0
from loop.subagent import MAX_PARALLEL
print("五个子任务：调用 %d 次，总耗时 %.2fs，闸值 %d" % (p5.sub_calls, el5, MAX_PARALLEL))
chk("五个也都跑到了", p5.sub_calls == 5, p5.sub_calls)
chk("并发闸生效：没有全并行（全并行 ≈0.3s，闸到 4 至少 ≈0.6s）",
    el5 > 0.55, "%.2fs" % el5)

for k in ("HARNESS_MCP", "HARNESS_AGENTS"):
    os.environ.pop(k, None)
shutil.rmtree(W, ignore_errors=True)
print("\n结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
