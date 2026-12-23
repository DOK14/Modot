# -*- coding: utf-8 -*-
"""一次性探针：派出去的那一趟，有没有留下能追的过程。

要回答三件事：
  A 子任务自己的目录里有没有 events.jsonl / meta.json / result.md
  B 父流里有没有 spawn 和 sub_end（界面靠它们立卡片）
  C 叫停那个文件在不在链路上（写完 stop，子任务下一轮该停）
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loop.provider import Reply            # noqa: E402
from loop.session import Session           # noqa: E402
from loop.tools import default_registry    # noqa: E402

W = Path(tempfile.mkdtemp(prefix="subtr-"))
os.environ["HARNESS_MCP"] = str(W / "nomcp.json")
os.environ["HARNESS_AGENTS"] = str(W / "noagents")

ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % detail))
    ok = ok and bool(cond)


class Prov:
    name, label, supports_stream = "p", "p-1", False

    def __init__(self):
        self.n = 0

    def chat(self, messages, tools, should_stop=None):
        self.n += 1
        return Reply(text="loop/ 下面有 20 个模块，都是 py。")


sess = Session(W)
reg = default_registry(ROOT, sub_provider=Prov(),
                       sub_dir=W / "sub", sub_emit=sess.emit)
r = reg.get("task")({"prompt": "看看 loop 下有几个模块", "label": "数模块",
                     "subagent_type": "explorer"})

print("工具返回：", {k: r.get(k) for k in ("ok", "kind", "sub", "turns", "summary")})
sd = W / "sub" / "1"
chk("A1 子任务有自己的 events.jsonl", (sd / "events.jsonl").exists(),
    list((W / "sub").iterdir()) if (W / "sub").exists() else "没有 sub 目录")
chk("A2 有 meta.json，且写了类型和状态",
    (sd / "meta.json").exists()
    and json.loads((sd / "meta.json").read_text(encoding="utf-8")).get("kind") == "explorer",
    (sd / "meta.json").read_text(encoding="utf-8")[:120] if (sd / "meta.json").exists() else "")
chk("A3 有 result.md（结论全文）",
    (sd / "result.md").exists() and "20 个模块" in (sd / "result.md").read_text(encoding="utf-8"))
rows = [json.loads(x) for x in (W / "events.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
acts = [x.get("act") for x in rows]
chk("B1 父流里有 spawn（界面靠它立卡片）", "spawn" in acts, acts)
chk("B2 父流里有 sub_end（卡片收尾靠它）", "sub_end" in acts, acts)
sp = [x for x in rows if x.get("act") == "spawn"]
chk("B3 spawn 带 sub 号 / 类型 / 那句话",
    bool(sp) and sp[0].get("sub") == 1 and sp[0].get("kind") == "explorer"
    and "模块" in str(sp[0].get("label")), sp[:1])
srows = [json.loads(x) for x in (sd / "events.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
chk("A4 子流里记了它自己的动作（不是空的）", len(srows) >= 1, len(srows))

# C 叫停：人的点击发生在「卡片已经立起来、它正在跑」之间 ——
#   所以模拟的是"目录已存在 + stop 已落盘"，而不是跑完再点。
(W / "sub" / "2").mkdir(parents=True, exist_ok=True)
(W / "sub" / "2" / "stop").write_text("1", encoding="utf-8")
prov2 = Prov()
from loop import subagent as SUB        # noqa: E402
r2 = SUB.run("再看看别的", prov2, ROOT, kind="explorer",
             sub_dir=W / "sub" / "2")
chk("C1 有 stop 文件 ⇒ 一开场就停（模型一次都没被叫）",
    prov2.n == 0 and r2.get("ok") is False, str((prov2.n, r2)))

os.environ.pop("HARNESS_MCP", None)
os.environ.pop("HARNESS_AGENTS", None)
shutil.rmtree(W, ignore_errors=True)
print("\n结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
