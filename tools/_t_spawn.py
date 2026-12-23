# -*- coding: utf-8 -*-
"""一次性探针：派活的白名单（`spawn:`）真的约束住了吗。

对齐的是 Claude Code 的 `tools: ..., Task(monitor, rollback)`：
**能派几层**和**能派谁**是两件事，后者才是要管的事。
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from loop import settings as SET          # noqa: E402
from loop import subagent as SUB          # noqa: E402
from loop.tools import default_registry   # noqa: E402
from loop.provider import Reply           # noqa: E402

W = Path(tempfile.mkdtemp(prefix="spw-"))
REPO = W / "repo"
(REPO / ".harness" / "agents").mkdir(parents=True)
(REPO / ".harness" / "agents" / "lead.md").write_text(
    "---\nname: lead\ndescription: 带队查一件事，可以派 explorer 和 verifier\n"
    "tools: read_file, list_dir\nspawn: explorer, verifier\n---\n你负责分工。\n",
    encoding="utf-8")
ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % detail))
    ok = ok and bool(cond)


class P:
    name, label, supports_stream = "p", "p-1", False

    def chat(self, messages, tools, should_stop=None):
        return Reply(text="ok")


CFG = W / "c.json"
CFG.write_text(json.dumps({"agents": {"max_depth": 1}}), encoding="utf-8")
SET.CONFIG = CFG
os.environ["HARNESS_MCP"] = str(W / "nomcp.json")

# lead 自己派的时候，能派的类型应该只剩 explorer / verifier
reg = default_registry(REPO, sub_provider=P(), sub_dir=W / "sub",
                       sub_depth=0, sub_kinds=["explorer", "verifier"])
t = reg.get("task")
sch = t.schema() if t else {}
enum = (((sch.get("parameters") or sch.get("input_schema") or {})
         .get("properties") or {}).get("subagent_type") or {}).get("enum")
chk("A lead 拿到 task，且 enum 只有它被授权的两个",
    t is not None and sorted(enum or []) == ["explorer", "verifier"], enum)

# 硬传一个没授权的类型 ⇒ 入口再挡一次
r = reg.get("task")({"prompt": "改点东西", "label": "试", "subagent_type": "worker"})
chk("B 硬传没授权的类型 ⇒ 被拒，且说清能派哪些",
    r.get("ok") is False and "explorer" in str(r.get("error")), r.get("error"))

# spawn 为空的类型（explorer 内置）根本拿不到 task
reg2 = default_registry(REPO, sub_provider=None, sub_dir=W / "s2",
                        sub_depth=0, sub_kinds=None)
chk("C 没传 provider ⇒ 连 task 都不注册（默认仍然派不出去）",
    reg2.get("task") is None)

# 定义文件里写 spawn 的类型能读出来
from loop import agents as AG            # noqa: E402
sp = AG.load("lead", REPO)
chk("D 定义文件的 spawn 被解析出来", sp["spawn"] == ["explorer", "verifier"], sp["spawn"])

# depth 到顶时，就算有 spawn 也不给；没到顶就要给
class Spy(P):
    def __init__(self):
        self.tools = []

    def chat(self, messages, tools, should_stop=None):
        self.tools = [t.get("name") for t in tools]
        return Reply(text="ok")


spy_top = Spy()
SUB.run("看看", spy_top, REPO, kind="lead", depth=1, sub_dir=W / "s3")
chk("E 深度到顶（depth=1 / max_depth=1）⇒ 就算声明了 spawn 也不给",
    "task" not in spy_top.tools, spy_top.tools)

spy_ok = Spy()
SUB.run("看看", spy_ok, REPO, kind="lead", depth=0, sub_dir=W / "s4")
chk("E2 没到顶 + 声明了 spawn ⇒ 拿得到（两个条件都要满足）",
    "task" in spy_ok.tools, spy_ok.tools)

os.environ.pop("HARNESS_MCP", None)
shutil.rmtree(W, ignore_errors=True)
print("\n结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
