# -*- coding: utf-8 -*-
"""一次性探针：规则提案（agent 提，人采纳）。

三条要钉住的事：
1. **提案不进注入** —— 这是"机器不写教训"唯一能松口的前提，
   否则 agent 一写就等于改了每一轮的行为。
2. **采纳才写树，且写树只走一个入口**（`tree.add_node`）。
3. 同层同名只留一条；已经在树里的直接拒。
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

W = Path(tempfile.mkdtemp(prefix="prop-"))
MEM = W / "mem"
(MEM / "tree").mkdir(parents=True)
(MEM / "tree" / "L1.甲.md").write_text(
    "# 甲\n\n引言。\n\n## 已有的\n已经在这层里的一条。\n", encoding="utf-8")
os.environ["HARNESS_PROPOSED"] = str(W / "proposed.json")

from loop import charter as CH      # noqa: E402
from loop import proposals as PR    # noqa: E402

CFG = {"roots": [str(MEM)], "charter": ["L1.甲"], "active_mode": "full",
       "modes": {"full": {"auto": True, "max_chars": 16000}}}
ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


BEFORE = CH.build(CFG, mode="full")["text"]

# ── A 加一条 ──
r = PR.add(W, MEM, "L1.甲", "新规矩", "做某件事之前要先做另一件事。", "上一轮踩过")
chk("A1 提案进表", r.get("ok") is True and PR.overview(W)["count"] == 1, r)
chk("A2 ★★ 提案**不进注入**（提了不等于生效 —— 这是提案区存在的全部意义）",
    "新规矩" not in CH.build(CFG, mode="full")["text"]
    and CH.build(CFG, mode="full")["text"] == BEFORE)
chk("A3 也**没有**写进树文件", "新规矩" not in
    (MEM / "tree" / "L1.甲.md").read_text(encoding="utf-8"))

# ── B 去重与拒绝 ──
r = PR.add(W, MEM, "L1.甲", "新规矩", "改过的正文，比刚才更长一点。", "")
chk("B1 同层同名再提 ⇒ **更新**（dup），不新增", r.get("ok") and r.get("dup")
    and PR.overview(W)["count"] == 1, r)
chk("B2 重提会记次数（同一条被反复想到，是人判断它值不值得的信号）",
    PR.load(W)[0]["times"] == 2, PR.load(W)[0]["times"])
chk("B3 树里已有同名 ⇒ 拒（不用提）",
    PR.add(W, MEM, "L1.甲", "已有的", "随便写够十个字的正文。").get("ok") is False)
chk("B4 层不存在 ⇒ 拒，并列出可选层",
    "没有这一层" in str(PR.add(W, MEM, "不存在的层", "x", "正文要够十个字才行哦").get("error")))
chk("B5 正文太短 ⇒ 拒（采纳的人要看得懂它管什么）",
    PR.add(W, MEM, "L1.甲", "短", "太短").get("ok") is False)
chk("B6 标题空 ⇒ 拒", PR.add(W, MEM, "L1.甲", "  ", "正文要够十个字才行哦").get("ok") is False)

# ── C 上限 ──
_cap = PR.overview(W)["cap"]
for i in range(_cap + 2):
    PR.add(W, MEM, "L1.甲", "批量-%d" % i, "正文要够十个字才行哦。")
_cnt = PR.overview(W)["count"]
chk("C1 队列有上限（%d 条）：超了拒收并让人先处理" % _cap, _cnt == _cap, _cnt)
chk("C2 拒收时说的是「先处理」而不是「不许提」（否决的是队列，不是眼光）",
    "先让人处理" in str(PR.add(W, MEM, "L1.甲", "再一条", "正文要够十个字才行哦。")
                        .get("error")))

# ── D 采纳 ──
_first = PR.load(W)[0]
_ok = PR.adopt(W, MEM, _first["id"])
_tree = (MEM / "tree" / "L1.甲.md").read_text(encoding="utf-8")
chk("D1 采纳 ⇒ 真的写进树", _ok.get("ok") is True and _first["title"] in _tree, _ok)
chk("D2 ★ 采纳之后**立刻进注入**（树是每轮现拼的，不用重启）",
    _first["title"] in CH.build(CFG, mode="full")["text"])
chk("D3 采纳后从表里删掉（不留「已采纳」的僵尸条目）",
    _first["id"] not in [x["id"] for x in PR.load(W)])

# ── E 不要 ──
_second = PR.load(W)[0]
_before_tree = (MEM / "tree" / "L1.甲.md").read_text(encoding="utf-8")
PR.reject(W, _second["id"])
chk("E1 「不要」只删提案，**树一个字不动**",
    _second["id"] not in [x["id"] for x in PR.load(W)]
    and (MEM / "tree" / "L1.甲.md").read_text(encoding="utf-8") == _before_tree)
chk("E2 采纳/删一个不存在的 ⇒ 明确说「可能已经处理过」",
    "已经处理过" in str(PR.adopt(W, MEM, "nope").get("error")))

# ── G 改完再采纳（2026-10-26）──
print("G 改完再采纳")
_old_body = "这条正文会被改两次，用来验「改」和「留旧」。"
_pg = PR.add(W, MEM, "L1.甲", "先读再改（改过的版本）", _old_body, why="探针")
chk("G1 先提一条", _pg.get("ok") is True, _pg)
_id = _pg["id"]
_e = PR.edit_body(W, _id, body="改后的正文：先读一遍再动手，改完自己扮一次用户走一遍。")
chk("G2 改成功", _e.get("ok") is True, _e)
_it = PR.get(W, _id)
chk("G3 读回来是新正文", "改后的正文" in (_it.get("body") or ""), _it.get("body"))
chk("G4 旧正文留着（改错了要能看见原来那句）",
    (_it.get("prev_body") or "") == _old_body, _it.get("prev_body"))
chk("G5 改过几次记下来了，且**存盘之后还在**（不是只在内存里）",
    int(_it.get("edited") or 0) == 1
    and int(PR.get(W, _id).get("edited") or 0) == 1, _it.get("edited"))
chk("G6 太短拒收（正文短到看不懂，采纳的人没法判断）",
    PR.edit_body(W, _id, body="太短").get("ok") is False)
chk("G7 什么都没改 ⇒ 拒（不产生一次空改动）",
    PR.edit_body(W, _id).get("ok") is False)
chk("G8 不存在的 id ⇒ 说清，不静默成功",
    PR.edit_body(W, "nope", body="随便写点足够长的东西吧").get("ok") is False)
chk("G9 改正文**不影响任何行为**（树一个字不动，也不因此生效）",
    (MEM / "tree" / "L1.甲.md").read_text(encoding="utf-8") == _before_tree)
import inspect as _insp
chk("G10 标题不能改（id 按 层::标题 算 —— 改标题等于换一条，"
    "提过几次/哪一轮提的就全对不上了）",
    "title" not in _insp.signature(PR.edit_body).parameters,
    list(_insp.signature(PR.edit_body).parameters))

# ── F 表坏了 ──
Path(os.environ["HARNESS_PROPOSED"]).write_text("{ 不是 json", encoding="utf-8")
chk("F1 表坏了 ⇒ 当空的走，不崩（提案坏了不该让整个任务跑不起来）",
    PR.load(W) == [] and PR.overview(W)["count"] == 0)

os.environ.pop("HARNESS_PROPOSED", None)
shutil.rmtree(W, ignore_errors=True)
print("\n结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
