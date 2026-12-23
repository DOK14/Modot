# -*- coding: utf-8 -*-
"""一次性探针：习惯区的改名迁移、重名、预算条。

改名这件事的风险不在"改"，在**开关表跟不跟**：开关按标题映射，
只改文件不改表，那条习惯会悄悄变回"默认开"，而人以为自己只是改了个名字。
所以每条都验"改完之后注入里还有没有它"。
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

W = Path(tempfile.mkdtemp(prefix="hab-"))
os.environ["HARNESS_HABITS"] = str(W / "H.md")
os.environ["HARNESS_HABITS_INDEX"] = str(W / "i.json")
from loop import habits as H               # noqa: E402

ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


H.path().write_text(
    "# 我的习惯\n\n## 说话\n\n### 甲\n甲的内容。\n\n### 乙\n乙的内容。\n\n"
    "## 动手\n\n### 丙\n丙的内容。\n", encoding="utf-8")

# ── A 改名 + 开关迁移 ──
H.toggle("甲")                                  # 关掉「甲」
chk("A0 关掉「甲」之后它真的不注入了", "甲的内容" not in H.read()["text"])
r = H.rename("甲", "甲改")
chk("A1 改名成功", r.get("ok") is True, r)
chk("A2 开关跟着搬了（off 里是「甲改」不是「甲」）",
    "甲改" in (r.get("index") or {}).get("off", [])
    and "甲" not in (r.get("index") or {}).get("off", []), r.get("index"))
txt = H.read()["text"]
chk("A3 ★ 改完之后**仍然不注入**（开关没丢，人就还是关着的状态）",
    "甲改" not in txt.replace("## ", ""), txt[:60])
chk("A4 文件里标题换了、正文没动",
    "### 甲改" in H.path().read_text(encoding="utf-8")
    and "甲的内容。" in H.path().read_text(encoding="utf-8"))

# ── B 拒绝的三种 ──
chk("B1 新标题已被占用 ⇒ 拒绝（两条同名会一起开一起关）",
    H.rename("乙", "丙").get("ok") is False)
chk("B2 旧标题不存在 ⇒ 拒绝", H.rename("没有这条", "x").get("ok") is False)
chk("B3 新旧同名 ⇒ 拒绝", H.rename("乙", "乙").get("ok") is False)

# ── C 重名要报出来 ──
H.path().write_text("## 组\n\n### 重\n第一处。\n\n### 重\n第二处。\n", encoding="utf-8")
o = H.outline()
chk("C1 两条同名 ⇒ `dups` 报出来（否则界面上看不出为什么点一个另一个也变）",
    o.get("dups") == ["重"], o.get("dups"))
chk("C2 重名时改名被拒（先改掉一条再说）", H.rename("重", "新").get("ok") is False)

# ── D 预算：软上限不丢、硬上限才丢且明说 ──
H.path().write_text(
    "## 一组\n\n### 一\n" + "长" * 300 + "\n\n### 二\n" + "长" * 300 + "\n\n"
    "## 二组\n\n### 三\n" + "长" * 300 + "\n", encoding="utf-8")
H.save_index({"mode": "all", "on": [], "off": []})
r = H.read({"habits_max_chars": 100, "habits_hard_chars": 100000})
chk("D1 超软上限 ⇒ 一条没丢（只说该整理了）",
    len(r["groups"]) == 2 and "没有截掉任何一条" in r["text"], len(r["text"]))
r2 = H.read({"habits_max_chars": 100, "habits_hard_chars": 700})
chk("D2 超硬上限 ⇒ 按组从后往前丢，并**明说丢了哪组**",
    r2["over_hard"] and any("二组" in d for d in r2["dropped"]), r2["dropped"])
# ★ 只写进 `dropped` 字段不够：那是给界面看的，**模型看不到**，于是它会以为
#   自己拿到了全部规则。丢掉的组必须在注入文本里说一句（2026-10-26 审计发现）。
chk("D2b 丢掉的组要写进**注入文本**（不然模型以为规则齐了）",
    "没有带" in r2["text"] and "二组" in r2["text"], r2["text"][-80:])
o2 = H.outline({"habits_max_chars": 100, "habits_hard_chars": 100000})
# ★ 这条原来用的配置是 hard=100，那时二组已经被砍掉，只剩两条 —— 断言"top 有 3 条"
#   是**判据自己写错**，不是实现错。要看"最长的三条"就得让三条都开着。
chk("D3 预算条要给出百分比和最长的三条（不然超了不知道删谁）",
    o2["pct"] > 100 and len(o2["top"]) == 3
    and o2["top"][0]["chars"] >= o2["top"][-1]["chars"], (o2["pct"], o2["top"]))

# ── E 增 / 删 / 改正文 / 死条目 ──
H.save_index({"mode": "all", "on": [], "off": []})
H.path().write_text("## 组\n\n### 甲\n甲内容\n", encoding="utf-8")
_okadd = H.add("乙", "乙内容", "组")
_h = H.path().read_text(encoding="utf-8")
chk("E1 加一条：写进文件、落在指定组、只多一个空行（不重排全文）",
    _okadd.get("ok") is True and "### 乙" in _h and _h.count("## 组") == 1
    and "\n\n\n" not in _h, repr(_h))
chk("E2 加一条到不存在的组 ⇒ 自动建组", H.add("丙", "丙内容", "新组").get("ok")
    and "## 新组" in H.path().read_text(encoding="utf-8"))
chk("E3 改正文只动正文，标题和开关表都不动",
    H.edit_body("乙", "改过的乙").get("ok")
    and "改过的乙" in H.path().read_text(encoding="utf-8")
    and "乙" in [t for t in H._titles()])

H.toggle("乙")
chk("E4 删一条 ⇒ **开关表那条一起删**（否则表里留死名字，"
    "下次写同名习惯会被上一条的状态接管）",
    H.remove("乙").get("ok") and "乙" not in (H.load_index().get("off") or [])
    and "乙" not in H._titles(), H.load_index())

H.save_index({"mode": "all", "on": [], "off": ["早就不存在的"]})
_o = H.outline()
chk("E5 死条目要报出来（`dead`），并给一个能清的入口", _o["dead"] == ["早就不存在的"],
    _o.get("dead"))
chk("E6 清死条目之后表干净、文件一个字不动",
    H.prune().get("removed") == ["早就不存在的"]
    and H.load_index().get("off") == [] and "甲内容" in H.path().read_text(encoding="utf-8"))

# ★ 加一条同名于死记录的习惯：那条死记录会让新写的**静默不生效**
H.save_index({"mode": "all", "on": [], "off": ["旧名"]})
H.add("旧名", "复活的一条")
chk("E7 新写一条，而表里有个同名死记录 ⇒ 新这条必须是**开的**"
    "（否则人会以为「我写了怎么没反应」）",
    "复活的一条" in H.read()["text"], H.load_index())

# 白名单模式下新写的条目默认没人勾 ⇒ 同样"写了没反应"
H.save_index({"mode": "only", "on": [], "off": []})
_r = H.add("丁", "丁内容")
chk("E8 mode=only 下新加的一条会被**显式勾上**（返回 activated）",
    _r.get("activated") is True and "丁内容" in H.read()["text"], _r)

for k in ("HARNESS_HABITS", "HARNESS_HABITS_INDEX"):
    os.environ.pop(k, None)
shutil.rmtree(W, ignore_errors=True)
print("\n结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
