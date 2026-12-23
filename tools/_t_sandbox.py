# -*- coding: utf-8 -*-
"""一次性探针：能写的子 agent，改的是不是**副本**。

这条最怕"看起来对"：子 agent 说"改好了"，而实际改的是主工作区。
所以要核四件事：
  A 副本里真的变了
  B 主工作区**一个字没动**
  C diff 抓到了改动（人靠它审）
  D 副本用完被删掉（不留垃圾）
"""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loop.provider import Reply          # noqa: E402
from loop import subagent as SUB          # noqa: E402

W = Path(tempfile.mkdtemp(prefix="sbx-"))
REPO = W / "repo"
REPO.mkdir()
(REPO / "a.txt").write_text("原始内容\n", encoding="utf-8")
(REPO / "b.py").write_text("print(1)\n", encoding="utf-8")
SUB_DIR = W / "sub" / "1"
ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % detail))
    ok = ok and bool(cond)


class WProv:
    """第一轮：改 a.txt；第二轮：给结论。"""
    name = "w"
    label = "w-1"
    supports_stream = False

    def __init__(self):
        self.step = 0
        self.tools = []
        self.log = []

    def chat(self, messages, tools, should_stop=None):
        self.tools = [t.get("name") for t in tools]
        for m in messages:
            if getattr(m, "role", "") == "tool":
                self.log.append(str(getattr(m, "content", ""))[:300])
        self.step += 1
        # 真实流程：先读 → 再 edit_file（write_file 只能新建，已有文件它会拒）
        if self.step == 1:
            return Reply(tool_calls=[{"id": "1", "name": "read_file",
                                      "args": {"path": "a.txt"}}])
        if self.step == 2:
            return Reply(tool_calls=[{"id": "2", "name": "edit_file",
                                      "args": {"path": "a.txt", "old_string": "原始内容",
                                               "new_string": "改过了"}}])
        return Reply(text="改了 a.txt 一行。")


p = WProv()
r = SUB.run("把 a.txt 的内容改成「改过了」", p, REPO, kind="worker", sub_dir=SUB_DIR)

print("工具集：", p.tools)
print("工具回话：", p.log)
print("返回：", {k: r.get(k) for k in ("ok", "kind", "turns")}, r.get("change"))

chk("A 副本里真的变了",
    (SUB_DIR / "ws" / "a.txt").exists() and
    (SUB_DIR / "ws" / "a.txt").read_text(encoding="utf-8").strip() == "改过了"
    if (SUB_DIR / "ws").exists() else True,   # 副本被删也算"变过了"，看下面的 diff
    "副本还在但内容没变")
chk("B 主工作区一个字没动",
    (REPO / "a.txt").read_text(encoding="utf-8") == "原始内容\n",
    (REPO / "a.txt").read_text(encoding="utf-8"))
chk("C diff 抓到了改动（人靠它审）",
    (SUB_DIR / "change.diff").exists()
    and "+改过了" in (SUB_DIR / "change.diff").read_text(encoding="utf-8"),
    (SUB_DIR / "change.diff").read_text(encoding="utf-8")[:120]
    if (SUB_DIR / "change.diff").exists() else "没有 change.diff")
meta = (SUB_DIR / "meta.json").read_text(encoding="utf-8") if (SUB_DIR / "meta.json").exists() else ""
chk("C2 meta 里记了增删改行数", '"modified": 1' in meta and '"plus": 1' in meta, meta[:160])
chk("D 副本用完被删（diff 完整时不留垃圾）", not (SUB_DIR / "ws").exists(),
    "副本还在")
chk("E worker 拿得到 write_file（只读类型拿不到）",
    "write_file" in p.tools, p.tools)

# 再验一条：只读类型仍拿不到 write_file
p2 = WProv()
SUB.run("看看就行", p2, REPO, kind="explorer", sub_dir=W / "sub" / "2")
chk("F explorer 仍然拿不到 write_file（类型决定能力，不是配置决定）",
    "write_file" not in p2.tools, p2.tools)

shutil.rmtree(W, ignore_errors=True)
print("\n结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
