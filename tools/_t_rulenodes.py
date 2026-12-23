# -*- coding: utf-8 -*-
"""一次性探针：规则区按**节点**挑（档位只管默认集，人勾的记在项目里）。

要钉住的三件事：
1. 全选必须**一字不差**等于整层拼 —— 否则"full = 全带"这句话就是假的；
2. 例外是**相对档位**的（在 full 里关掉，不该把 lean 也带关）；
3. 层引言跟着层走，不是选项。
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

W = Path(tempfile.mkdtemp(prefix="rules-"))
MEM = W / "mem"
(MEM / "tree").mkdir(parents=True)
(MEM / "tree" / "L1.收束与验收.md").write_text(
    "# 收束与验收\n\n这一段是层引言，说明这层在讲什么。\n\n"
    "## 契约在开工前定\n契约内容。\n\n## 验收本身要可核\n要可核。\n", encoding="utf-8")
(MEM / "tree" / "L3.守卫与判据.md").write_text(
    "# 守卫与判据\n\n这层讲门禁。\n\n## 门禁不是沙箱\n说清楚。\n\n## 四档默认中间\n四档。\n",
    encoding="utf-8")
os.environ["HARNESS_RULES"] = str(W / "rules.json")

from loop import charter as CH          # noqa: E402
from loop import rulenodes as RN        # noqa: E402

CFG = {"roots": [str(MEM)], "charter": ["L1.收束与验收", "L3.守卫与判据"],
       "context_limit": 150000, "charter_ratio": 0.5, "active_mode": "full",
       "modes": {"off": {"layers": []},
                 "lean": {"layers": ["L1.收束与验收"]},
                 "full": {"auto": True, "max_chars": 16000}}}
ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


IDS = CH.all_node_ids(MEM)
LEG = CH.mode_base_ids(CFG, MEM, "lean")
print("可勾节点 %d 个：%s" % (len(IDS), IDS))

# ── A 默认集 ──
chk("A1 full = 全部节点", len(CH.active_nodes(CFG, MEM, "full")) == len(IDS))
chk("A2 lean = 预勾那两条（旧 lean 那层平移过来，不是重新判断）",
    sorted(CH.active_nodes(CFG, MEM, "lean")) == sorted(LEG) and len(LEG) == 2, LEG)
chk("A3 off = 空", CH.active_nodes(CFG, MEM, "off") == [])

# ── B 全选必须一字不差 ──
_old = CH.build(CFG, layers=["L1.收束与验收", "L3.守卫与判据"])["text"]
_new = CH.build(CFG, mode="full")["text"]
chk("B1 ★ full 拼出来和「整层拼」**一字不差**（少了这条，全带就是句空话）",
    _old == _new, len(_old))

# ── C 例外是相对的 ──
# ★ 每次翻都要按**那个档位自己的**默认集算（第一次这里传了 lean 的集，
#   于是"关掉 full 里的一条"被当成"打开 lean 里的一条"，红得很没道理）。
def toggle(node_id, mode):
    return RN.toggle(MEM, node_id, mode, IDS, CH.mode_base_ids(CFG, MEM, mode))


_hide = "L3.守卫与判据::门禁不是沙箱"
toggle(_hide, "full")
chk("C1 full 关掉一条 ⇒ full 少它", _hide not in CH.active_nodes(CFG, MEM, "full"))
chk("C2 ★ 而且**不影响 lean**（例外按档位分；一份全局例外会让"
    "「关一次」和「关两次」得到不同结果，谁也解释不了）",
    "L1.收束与验收::契约在开工前定" in CH.active_nodes(CFG, MEM, "lean")
    and _hide not in CH.active_nodes(CFG, MEM, "lean"))

_add = "L3.守卫与判据::四档默认中间"
toggle(_add, "lean")
chk("C3 lean 打开一条不在预勾里的 ⇒ 它在，而且档位还是 lean",
    _add in CH.active_nodes(CFG, MEM, "lean"))
chk("C4 同一条在 full 里照旧在（两个档位各自记，不互相覆盖）",
    _add in CH.active_nodes(CFG, MEM, "full"))

# ── C5 翻回默认不留记录 ──
toggle(_hide, "full")          # 刚才关掉的，现在开回来
_exc = RN.load(MEM)["modes"].get("full") or {}
chk("C5 ★ 翻回默认状态 ⇒ 两边都不留记录（留一条没用的 on，人分不清"
    "「我特意开的」和「它本来就在」）",
    _hide not in (_exc.get("on") or []) and _hide not in (_exc.get("off") or []), _exc)

# ── D 换档位不丢设置 ──
# ★ 档位只存在**配置**里（`switch_mode` 是唯一入口，它带着"升档要确认"那条判断）。
#   勾选表只记例外 —— 让表里再存一个 active，就是两份真源。
_CFGP = W / "cfg.json"


def use(mode):
    CH.switch_mode(dict(CFG), mode, force=True, path=_CFGP)
    return CH.load_config(_CFGP)


_C1 = use("lean")
chk("D1 切到 lean ⇒ 生效档位是 lean", CH.effective_mode(_C1) == "lean")
_C2 = use("off")
chk("D2 off ⇒ 一条不带", CH.active_nodes(_C2, MEM) == [])
_C3 = use("lean")
chk("D3 切回 lean ⇒ **上次的设置还在**（这是用户要的「下次打开保留」）",
    _add in CH.active_nodes(_C3, MEM))

# ── E 层引言跟着层走 ──
# ★ 先把表清干净：上面 C3 刚往 lean 里加了一条 L3 的节点，
#   不清就测不出"这层没被选中时引言该不该出现"（第一次就是这么红的，是判据脏了）。
RN.save(MEM, {"active": "lean", "modes": {}})
_secs = CH.layer_sections(MEM, "L3.守卫与判据")
_fixed = [x for x in _secs if x.get("fixed")]
chk("E1 层引言被标成固定项，且**不在可勾清单**里（它是这层的上下文，不是选项）",
    len(_fixed) == 1 and _fixed[0]["id"] not in CH.all_node_ids(MEM), _fixed)
_has_intro = "这层讲门禁" in CH.build(CFG, mode="lean")["text"]
chk("E2 ★ lean 只勾了「收束与验收」那一层 ⇒ **不带**守卫那层的引言",
    not _has_intro, "把关掉的层的引言也带上了")
_full_txt = CH.build(CFG, mode="full")["text"]
chk("E3 full 下每层的引言都在（勾了这层任何一条就得带上它）",
    "这层讲门禁" in _full_txt and "这一段是层引言" in _full_txt)

# ── F 上限：**层**这一级管（`auto` + `max_chars`），不是按节点乱裁 ──
# ★ 上一版我按"文件顺序"裁节点，把 `priority` 换成了"谁先写"—— 那是个假的名字。
#   现在：层先按 priority 装到上限为止，节点再在装进来的层里挑。
_CFG_TIGHT = dict(CFG, modes={"full": {"auto": True, "max_chars": 30}})
_r1 = CH.build(_CFG_TIGHT, mode="full")
chk("F1 上限紧到一层都装不下 ⇒ 规则区为空（只剩习惯），不硬塞",
    [p["name"] for p in _r1["parts"]] == ["习惯（跨项目）"],
    [p["name"] for p in _r1["parts"]])
# 上限夹在"第一层装得下、第二层装不下"之间 —— 这个数不能拍，要按真实层字数算
_c1 = CH.layer_chars(MEM, "L1.收束与验收")
_CFG_ONE = dict(CFG, modes={"full": {"auto": True, "max_chars": _c1 + 1}})
_r2 = CH.build(_CFG_ONE, mode="full")
chk("F2 上限只够一层的量 ⇒ 装到那一层就停（老规则：停，不跳着装）",
    [p["name"] for p in _r2["parts"]] == ["习惯（跨项目）", "L1.收束与验收"],
    ([p["name"] for p in _r2["parts"]], _c1))

# ── G 表坏了 / 键不对 ──
Path(os.environ["HARNESS_RULES"]).write_text("{ 这不是 json", encoding="utf-8")
chk("G1 表坏了 ⇒ 按空表走，不崩（带出来的还是全量默认集，不是空的）",
    RN.load(MEM)["modes"] == {}
    and len(CH.active_nodes(CFG, MEM, "full")) == len(IDS))
_rcg, _whyg, _ = CH.switch_mode(dict(CFG), "乱七八糟", force=True, path=W / "bad.json")
chk("G2 切一个不存在的档位 ⇒ 明确拒绝（rc=3，且说清可选哪些）",
    _rcg == 3 and "没有这个档位" in _whyg, (_rcg, _whyg))

# ── H active_layers 是派生值 ──
_l = CH.active_layers(dict(CFG, active_mode="lean"), MEM)
chk("H1 档位涉及的层 = 至少有一个节点被选中的层",
    _l == ["L1.收束与验收"], _l)

os.environ.pop("HARNESS_RULES", None)
shutil.rmtree(W, ignore_errors=True)
print("\n结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
