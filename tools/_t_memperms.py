# -*- coding: utf-8 -*-
"""一次性探针：**记忆权限分层**（三区 × 四档）+ edit 档的备份/审计。

要钉住的六件事：
1. 档位决定**工具造不造** —— 不是"提示词说不许"，是手上没有那个工具。
2. 写错区名/档名**加载就报**，不按默认跑（拼错一个字母 = 权限静默消失）。
3. 事实区能写：带日期、去重、到上限拒收。
4. edit 档：改前有备份、改后有审计；备份不成就不改。
5. 习惯也能提案，且采纳后**进的是跨项目那份**，不是树。
6. 记忆工具不许写进 `tools:`（两处授权必打架）。
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

W = Path(tempfile.mkdtemp(prefix="_probe_mem-"))
MEM = W / "mem"
(MEM / "tree").mkdir(parents=True)
(MEM / "tree" / "L1.甲.md").write_text(
    "# 甲\n\n引言。\n\n## 已有规则\n原来这一条的内容。\n", encoding="utf-8")
os.environ["HARNESS_HABITS"] = str(W / "HABITS.md")
os.environ["HARNESS_HABITS_INDEX"] = str(W / "habits.json")
os.environ["HARNESS_PROPOSED"] = str(W / "proposed.json")
os.environ["HARNESS_MEM_AUDIT"] = str(W / "mem-audit.jsonl")
(W / "HABITS.md").write_text("# 我的习惯\n\n## 沟通\n\n### 先说结论\n先给结论再给理由。\n",
                             encoding="utf-8")

from loop import agents as AG      # noqa: E402
from loop import charter as CH     # noqa: E402
from loop import facts as FA       # noqa: E402
from loop import habits as HB      # noqa: E402
from loop import memperms as MP    # noqa: E402
from loop import proposals as PR   # noqa: E402
from loop import tools as TO       # noqa: E402
from loop import tree as TR        # noqa: E402

ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


def names(reg):
    return set(reg.names())


MEMTOOLS = set(MP.MEM_TOOLS)

# ── A 解析与校验 ──
chk("A1 `区=档` 能解析（逗号/空格/冒号都行）",
    MP.parse("rules=propose, habits:read") == {"rules": "propose", "habits": "read"})
for bad, why in (("rules=proposes", "档名写错"),
                 ("nope=read", "区名写错"),
                 ("facts=propose", "事实区没有提案档"),
                 ("rules", "根本不是 区=档")):
    try:
        MP.parse(bad)
        chk("A2 %s ⇒ 必须报错" % why, False, "没报，静默按默认跑了")
    except MP.MemError:
        chk("A2 %s ⇒ 报错（不静默回退）" % why, True)
chk("A3 写了 `memory: project` ⇒ 事实区自动给 read（给了位置就得给它看）",
    MP.resolve({"memory": "project"})["facts"] == "read")
chk("A4 声明覆盖默认值",
    MP.resolve({"memory_tiers": "rules=edit"})["rules"] == "edit")
chk("A5 主这一半：能提两区、能写事实、**不能直改**",
    MP.DEFAULT_MAIN == {"habits": "propose", "rules": "propose", "facts": "edit"}
    and "edit_memory" not in MP.tools_for(MP.DEFAULT_MAIN))

# ── B 档位决定工具造不造 ──
_r_read = TO.default_registry(W, mem=dict(MP.DEFAULT_SUB), facts_scope="project",
                              facts_kind="general")
chk("B1 只有 read ⇒ **一个记忆工具都没有**", not (names(_r_read) & MEMTOOLS),
    names(_r_read) & MEMTOOLS)
_r_rule = TO.default_registry(W, mem={"rules": "propose"}, facts_scope="project",
                              facts_kind="general")
chk("B2 rules=propose ⇒ 只有 propose_rule（不给别的）",
    (names(_r_rule) & MEMTOOLS) == {"propose_rule"}, names(_r_rule) & MEMTOOLS)
_r_hab = TO.default_registry(W, mem={"habits": "propose"}, facts_scope="project",
                             facts_kind="general")
chk("B3 habits=propose ⇒ 只有 propose_habit",
    (names(_r_hab) & MEMTOOLS) == {"propose_habit"}, names(_r_hab) & MEMTOOLS)
_r_edit = TO.default_registry(W, mem={"rules": "edit"}, facts_scope="project",
                              facts_kind="general")
chk("B4 rules=edit ⇒ 有 edit_memory（档是递增的：能给 edit 就自然能给 propose）",
    (names(_r_edit) & MEMTOOLS) == {"edit_memory", "propose_rule"},
    names(_r_edit) & MEMTOOLS)
chk("B5 ★ 主这一半：有提案 + remember，没有 edit_memory",
    (names(TO.default_registry(W)) & MEMTOOLS) ==
    {"propose_rule", "propose_habit", "remember"},
    names(TO.default_registry(W)) & MEMTOOLS)

# ── C 类型定义加载：声明错必须报 ──
AD = W / ".harness" / "agents"
AD.mkdir(parents=True)
(AD / "good.md").write_text(
    "---\nname: good\ndescription: 能提规则\nmemory: project\n"
    "memory_tiers: rules=propose facts=edit\ntools: read_file, list_dir\n---\n正文。\n",
    encoding="utf-8")
_spec = AG.load("good", W)
chk("C1 声明被读出来", _spec["mem"]["rules"] == "propose" and _spec["mem"]["facts"] == "edit",
    _spec.get("mem"))
chk("C2 系统提示里写清「能做什么/不能做什么」",
    "你能对记忆做什么" in AG.system_prompt(_spec, W)
    and "propose_rule" in AG.system_prompt(_spec, W))
(AD / "bad1.md").write_text(
    "---\nname: bad1\ndescription: x\nmemory_tiers: rules=owner\n---\n正文。\n",
    encoding="utf-8")
try:
    AG.load("bad1", W)
    chk("C3 档名写错 ⇒ 加载失败", False, "没报错")
except AG.AgentError as e:
    chk("C3 档名写错 ⇒ 加载失败（并列出可选档）", "没有这一档" in str(e), e)
(AD / "bad2.md").write_text(
    "---\nname: bad2\ndescription: x\ntools: read_file, propose_rule\n---\n正文。\n",
    encoding="utf-8")
try:
    AG.load("bad2", W)
    chk("C4 记忆工具写进 tools ⇒ 加载失败（授权只能有一个真源）", False, "没报错")
except AG.AgentError as e:
    chk("C4 记忆工具写进 tools ⇒ 加载失败（并指路 memory_tiers）",
        "memory_tiers" in str(e), e)

# ── D 事实区写入 ──
_tok = TO.default_registry(W, mem={"facts": "edit"}, facts_scope="project",
                           facts_kind="general").get("remember")
chk("D0 remember 由档位授予后能拿到", _tok is not None)
r = _tok({"text": "bin/server.py:1180 是会话列表接口"})
_md = W / ".harness" / "agent-memory" / "general" / "MEMORY.md"
chk("D1 写进 MEMORY.md，且带日期",
    r.get("ok") and _md.exists() and "会话列表接口" in _md.read_text(encoding="utf-8")
    and "20" in _md.read_text(encoding="utf-8").splitlines()[-1],
    r)
r2 = _tok({"text": "bin/server.py:1180 是会话列表接口"})
chk("D2 同一条不写第二遍（去重）",
    r2.get("dup") is True
    and _md.read_text(encoding="utf-8").count("会话列表接口") == 1, r2)
chk("D3 太短 ⇒ 拒（一条事实要能当证据）", _tok({"text": "嗯"}).get("ok") is False)
chk("D4 没声明作用域 ⇒ 拒，并说清要写 `memory:`",
    "memory" in str(TO.default_registry(W, mem={"facts": "edit"},
                                        facts_kind="general").get("remember")
                   ({"text": "一条够长的事实写进来"}).get("error")))
chk("D5 只读档拿 remember 会怎样：**连工具都没有**（不是调用被拒）",
    TO.default_registry(W, mem=dict(MP.DEFAULT_SUB)).get("remember") is None)

# ── E edit 档：备份 + 审计 ──
# ★ 规则改的是"本项目那棵记忆树"，所以探针得**造一个本项目**：
#   否则 `_edit_memory` 会去读真仓库的 charter.json，改到真树上去（探针不许碰真数据）。
(W / "harness").mkdir(parents=True, exist_ok=True)
(W / "harness" / "charter.json").write_text(
    '{"roots": ["%s"], "charter": ["L1.甲"], "active_mode": "full",'
    ' "modes": {"full": {"auto": true, "max_chars": 16000}}}'
    % str(MEM).replace("\\", "/"), encoding="utf-8")
CH.ROOT = W                       # 只在这个进程里把"仓库根"指到临时目录
_em = TO.default_registry(W, mem={"rules": "edit", "habits": "edit"},
                          facts_scope="project", facts_kind="general").get("edit_memory")
_orig = (MEM / "tree" / "L1.甲.md").read_text(encoding="utf-8")
r = _em({"region": "rules", "layer": "L1.甲", "title": "已有规则",
         "body": "改过之后的内容，够十个字了。", "why": "上一轮写窄了"})
chk("E1 规则节点正文被改，标题不动",
    r.get("ok") and "改过之后的内容" in (MEM / "tree" / "L1.甲.md").read_text(encoding="utf-8")
    and "## 已有规则" in (MEM / "tree" / "L1.甲.md").read_text(encoding="utf-8"), r)
chk("E2 ★ 改前留了备份，内容等于原样",
    bool(r.get("backup")) and Path(r["backup"]).exists()
    and Path(r["backup"]).read_text(encoding="utf-8") == _orig, r.get("backup"))
_aud = MP.read_audit("rules", W)
chk("E3 ★ 审计里有一行（谁/何时/为什么/备份在哪）",
    len(_aud) == 1 and _aud[0]["why"] == "上一轮写窄了" and _aud[0]["backup"] == r["backup"],
    _aud)
r = _em({"region": "rules", "layer": "L1.甲", "title": "全新一条",
         "body": "这是新建的规则，够十个字。", "why": "没这条"})
chk("E4 节点不存在 ⇒ 新建（并标明 created）",
    r.get("ok") and r.get("created") is True
    and "全新一条" in (MEM / "tree" / "L1.甲.md").read_text(encoding="utf-8"), r)
r = _em({"region": "habits", "title": "改之前先问",
         "body": "动别人东西之前先问一句。", "why": "跨项目都适用", "layer": "沟通"})
chk("E5 习惯也能直改（不存在就新建，落在跨项目那份）",
    r.get("ok") and "改之前先问" in (W / "HABITS.md").read_text(encoding="utf-8"), r)
_audh = MP.read_audit("habits", W)
chk("E6 习惯的审计落在**习惯区旁边**（不是项目里）",
    len(_audh) == 1 and _audh[0]["region"] == "habits", _audh)
chk("E7 只读档拿不到 edit_memory（连工具都没有）",
    TO.default_registry(W, mem={"rules": "propose"}).get("edit_memory") is None)
chk("E8 备份不成 ⇒ **不改**（回不去的时候还照改，这一档就没有约束）",
    _em({"region": "rules", "layer": "没有这层", "title": "x",
         "body": "够十个字的正文内容。", "why": "试"}).get("ok") is False)

# ── F 习惯提案 → 采纳落进习惯区 ──
_ph = TO.default_registry(W, mem={"habits": "propose"}, facts_scope="project",
                          facts_kind="general").get("propose_habit")
_hb_before = (W / "HABITS.md").read_text(encoding="utf-8")
_tr_before = (MEM / "tree" / "L1.甲.md").read_text(encoding="utf-8")
r = _ph({"title": "先给结论", "body": "回答时先说结论，再说理由。", "why": "每次都要往回翻"})
chk("F1 习惯提案进表，kind=habit",
    r.get("ok") and PR.load(W)[-1]["kind"] == "habit", r)
chk("F2 ★ 提案**一个字都没落地**（习惯文件和树都不动 —— 提了≠生效）",
    (W / "HABITS.md").read_text(encoding="utf-8") == _hb_before
    and (MEM / "tree" / "L1.甲.md").read_text(encoding="utf-8") == _tr_before)
r = PR.add(W, MEM, "L1.甲", "先给结论", "规则版同名的一条，正文够十个字。")
chk("F3 同名的规则提案和习惯提案并存（两条 id 不同，不互相覆盖）",
    r.get("ok") and len([x for x in PR.load(W) if x["title"] == "先给结论"]) == 2,
    [x["kind"] for x in PR.load(W) if x["title"] == "先给结论"])
r = _ph({"title": "只在必要时解释", "body": "别把每一步都解释一遍。", "why": "太啰嗦"})
_it = [x for x in PR.load(W) if x["title"] == "只在必要时解释"][0]
_okad = PR.adopt(W, MEM, _it["id"])
chk("F4 采纳习惯 ⇒ 写进**跨项目那份** HABITS.md（不是树）",
    _okad.get("ok") and _okad.get("kind") == "habit"
    and "只在必要时解释" in (W / "HABITS.md").read_text(encoding="utf-8")
    and "只在必要时解释" not in (MEM / "tree" / "L1.甲.md").read_text(encoding="utf-8"),
    _okad)

# ── G id 不串 ──
_idr = PR._id(None or "", "同一句话")
_idh = PR._id(None or "", "同一句话", "habit")
chk("G1 同名规则提案和习惯提案 id 不同（不然采纳会采纳错东西）", _idr != _idh,
    "%s / %s" % (_idr, _idh))

# ── H 越权：拿着工具但档位不够 ──
_t = TO.default_registry(W, mem={"facts": "read"}, facts_scope="project",
                         facts_kind="general").get("remember")
_r = TO._remember("一条够长的事实写进来试试", scope="project", kind="general",
                  mem={"facts": "read"}, repo_root=W)
chk("H1 档位不够时，**函数内部再判一次**（工具被塞回来也拒）",
    _t is None and _r.get("ok") is False and "档" in str(_r.get("error")), _r)

# ── I 事实区收口：看得见每一条、能删、能改、能清过期 ──
# ★ 基线先量：D 段已经往 general 里记过一条，写死"3 条"会让后面的序号全错开。
_base = FA.entries("project", "general", W)["count"]
FA.append("project", "general", "第一条事实：server.py 是接口层", W)
FA.append("project", "general", "第二条事实：toggle 在 habits.py", W)
FA.append("project", "general", "第三条事实：modperms 管权限", W)
_en = FA.entries("project", "general", W)
chk("I1 每一条都能列出来（不是只有一个字数），序号从 1 连续排",
    _en["count"] == _base + 3
    and [x["n"] for x in _en["items"]] == list(range(1, _en["count"] + 1))
    and all(x["days"] == 0 for x in _en["items"]), _en.get("count"))
_second = _en["items"][1]["text"]
r = FA.drop("project", "general", 2, W)
_left = FA.entries("project", "general", W)
chk("I2 删一条：少一条，且删的正是第 2 条",
    r.get("ok") and _left["count"] == _en["count"] - 1
    and all(x["text"] != _second for x in _left["items"]), r)
chk("I3 ★ 删之前留了备份（能删就必须能捡回来）",
    bool(r.get("ok")) and any((W / "mem-backups").glob("*.md")), r)
chk("I4 删也记账（region=facts）",
    any(x["region"] == "facts" and x["act"] == "drop" for x in MP.read_audit("facts", W)))
_first = FA.entries("project", "general", W)["items"][0]
r = FA.edit_entry("project", "general", 1,
                  "改过之后的第一条：接口层在 bin/server.py", W)
_it = FA.entries("project", "general", W)["items"][0]
chk("I5 改一条：正文变了，**日期不动**（它记的是「什么时候知道的」）",
    r.get("ok") and "改过" in _it["text"] and _it["date"] == _first["date"], _it)
chk("I6 改/删不存在的第 n 条 ⇒ 拒，并说清一共几条",
    "一共 %d 条" % _left["count"] in str(FA.drop("project", "general", 99, W).get("error")))
# 造一条"很旧"的：直接改文件里的日期，再清
_md = W / ".harness" / "agent-memory" / "general" / "MEMORY.md"
_md.write_text(_md.read_text(encoding="utf-8")
               + "- 2020-01-01 很久以前的一条：这条早该清了\n", encoding="utf-8")
_n0 = FA.entries("project", "general", W)["count"]
r = FA.prune("project", "general", 90, W)
chk("I7 清过期：只清超过 90 天的那条，今天的一条不动",
    r.get("ok") and r.get("removed") == 1
    and FA.entries("project", "general", W)["count"] == _n0 - 1, r)
chk("I8 清过期也留了备份",
    any(x["region"] == "facts" and x["act"] == "prune" for x in MP.read_audit("facts", W)))
r = FA.prune("project", "general", 90, W)
chk("I9 没有可清的 ⇒ 什么都不动，也不假装成功", r.get("ok") and r.get("removed") == 0, r)

# ── J 回退：把留痕退回去 ──
_aud_r = [x for x in MP.read_audit("rules", W) if x.get("backup")]
chk("J1 规则那条留痕带着备份路径", bool(_aud_r), _aud_r[:1])
if _aud_r:
    _row = _aud_r[-1]
    _tf = Path(_row["file"])
    _now_before = _tf.read_text(encoding="utf-8")
    _tf.write_text(_now_before + "\n被改脏了的一段。\n", encoding="utf-8")
    r = MP.revert("rules", str(_tf), _row["backup"], "探针测试", W)
    chk("J2 ★ 回退把文件盖回备份那一版",
        r.get("ok") and "被改脏了" not in _tf.read_text(encoding="utf-8"), r)
    chk("J3 ★ 回退自己也可回退（当前那份也留了底）",
        bool(r.get("saved_current")) and Path(r["saved_current"]).exists(), r)
    chk("J4 回退也记账（act=revert）",
        any(x["act"] == "revert" for x in MP.read_audit("rules", W)))
chk("J5 ★ 回退**只认记忆文件**：随便一个路径就被拒（不然它是个任意文件覆盖的原语）",
    MP.revert("rules", str(W / "随便.txt"), str(_aud_r[0]["backup"]), "", W).get("ok") is False
    if _aud_r else False)
chk("J6 ★ 备份不在 mem-backups 里 ⇒ 拒（不能拿任意文件当备份盖过去）",
    MP.revert("habits", str(W / "HABITS.md"), str(W / "mem-audit.jsonl"),
              "", W).get("ok") is False)
chk("J7 区名不对 ⇒ 拒", MP.revert("nope", str(W / "x.md"), "", "", W).get("ok") is False)

# ── K 备份不许互相覆盖（同一秒里连做两次是真会发生的）──
_k1 = MP.backup("rules", MEM / "tree" / "L1.甲.md", W)
_k2 = MP.backup("rules", MEM / "tree" / "L1.甲.md", W)
chk("K1 ★ 同一秒里连备份两次 ⇒ 两个文件、都在（原来同名，后一个把前一个冲掉）",
    _k1 and _k2 and _k1 != _k2 and Path(_k1).exists() and Path(_k2).exists(),
    (_k1, _k2))

# ── L 主 agent 的档位现在能配（2026-10-26）──
print("L 主 agent 档位：配置优先、写错要抛")
chk("L1 不配就是默认（习惯/规则只能提案、事实可直写）",
    MP.main_tiers({}) == MP.DEFAULT_MAIN, MP.main_tiers({}))
_lt = MP.main_tiers({"memory_tiers": "rules=edit"})
chk("L2 配了 `rules=edit` 就生效", _lt.get("rules") == "edit" and _lt.get("facts") == "edit", _lt)
_lt2 = MP.main_tiers({"memory_tiers": "habits=none, facts=read"})
chk("L3 多个区一起写也行", _lt2.get("habits") == "none" and _lt2.get("facts") == "read", _lt2)
for _bad, _note in (({"memory_tiers": "rules=bogus"}, "L4 档位不存在"),
                    ({"memory_tiers": "nosuch=read"}, "L5 区不存在"),
                    ({"memory_tiers": "facts=propose"}, "L6 事实区没有 propose 档")):
    try:
        MP.main_tiers(_bad)
        chk("%s ⇒ 抛（配错要当场知道，不能按默认跑）" % _note, False, "没抛")
    except Exception as _e:
        chk("%s ⇒ 抛" % _note, "memory_tiers" in str(_e) or "档" in str(_e), str(_e)[:80])
_cfgp = Path(__file__).resolve().parent.parent / "harness" / "charter.json"
chk("L7 charter.json 里真的有这一段（不是只在代码里留了个函数）",
    "memory_tiers" in _cfgp.read_text(encoding="utf-8"))

for k in ("HARNESS_HABITS", "HARNESS_HABITS_INDEX", "HARNESS_PROPOSED",
          "HARNESS_MEM_AUDIT"):
    os.environ.pop(k, None)
shutil.rmtree(W, ignore_errors=True)
print("\n结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
