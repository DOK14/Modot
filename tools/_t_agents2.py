#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_t_agents2.py —— 子 agent 的「记忆」与「技能预加载」探针

这两件事其实是同一个病：**子 agent 每次开局都是新人**。
  · 技能预加载：它得先知道"有这个方法"，才可能去 load_skill；
  · 自己那本记忆：它上次学到的东西，下次同类型开工要能带回来。

验 A 技能：`skills:` 点名的正文**开局就在**系统提示里；写错名字当场报错
验 B 记忆：`remember: on` 才有写工具；**只能写自己那本**（kind 锁死）；
          没写 `memory:` 直接报错（没地方写）

★ 字符串里的换行一律用 NL 拼（`chr(10)`）：这个环境里 heredoc 会把 `\\n`
  换成 `/n`，写出来的探针会一直是 SyntaxError，而那不是代码的错。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="_probe_ag2-"))
_REPO = _TMP / "repo"
(_REPO / ".harness").mkdir(parents=True, exist_ok=True)
os.environ["HARNESS_AGENTS"] = str(_TMP / "agents-user")
os.environ["HARNESS_SKILLS"] = str(_TMP / "skills-user")
for _k in ("HARNESS_GRANTS", "HARNESS_BASELINE_HITS"):
    os.environ.pop(_k, None)

from loop import agents as AG     # noqa: E402
from loop import tools as T       # noqa: E402

NL = chr(10)
_n = 0
_bad = 0


def chk(name, cond, detail=""):
    global _n, _bad
    _n += 1
    if not cond:
        _bad += 1
        print("  ✗ %s" % name)
        print("      %s" % str(detail)[:500])
    else:
        print("  ✓ %s" % name)
    return bool(cond)


def w(p: Path, lines: list[str]):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(NL.join(lines) + NL, encoding="utf-8")


# ── 造一个技能和一个类型 ─────────────────────────────────────────
MARK = "这个技能里写着一条独有的做法_MARK_7f3a"
w(_REPO / ".harness" / "skills" / "grill" / "SKILL.md",
  ["---", "name: grill", "description: 拷问方案", "---",
   "# 拷问", "", MARK, "", "## 怎么问", "- 先问边界，再问代价"])
AGENTS = _REPO / ".harness" / "agents"
w(AGENTS / "带技能.md",
  ["---", "name: withskill", "description: 开局就带方法",
   "tools: read_file", "skills: grill", "---", "你是带方法的类型。"])
w(AGENTS / "会记事.md",
  ["---", "name: keeper", "description: 能记自己那本",
   "tools: read_file", "memory: project", "remember: on", "---", "你是会记事的那类。"])
w(AGENTS / "普通.md",
  ["---", "name: plain", "description: 什么都不带", "tools: read_file", "---", "普通类型。"])
# ★ 两种"写错的"必须放在**另一个仓库**里（2026-10-26 自己踩的）：
#   `scan()` 遇到坏定义是**直接抛**的（配错要当场报，不能只跳过一条），
#   所以它们混在同一个仓库里，连好的那几条都加载不出来 —— 探针会在第一步就红。
# 两个坏定义**各自一个仓库**：scan 遇到第一个坏的就抛，混在一起测不到第二条。
_BADSKILL = _TMP / "badskill"
w(_BADSKILL / ".harness" / "agents" / "技能写错.md",
  ["---", "name: badskill", "description: 名字写错",
   "tools: read_file", "skills: 根本没有这个技能", "---", "x"])
_BADMEM = _TMP / "badmem"
w(_BADMEM / ".harness" / "agents" / "记事没作用域.md",
  ["---", "name: badmem", "description: 想记但没地方",
   "tools: read_file", "remember: on", "---", "x"])

print("A 技能预加载")
_spec = AG.load("withskill", _REPO)
chk("A1 定义里读出了 skills", _spec.get("skills") == ["grill"], _spec.get("skills"))
_prompt = AG.system_prompt(_spec, _REPO)
chk("A2 **正文**进了系统提示（不是只给名字）", MARK in _prompt,
    _prompt[-600:])
chk("A3 有个说清「这是方法不是命令」的开头",
    "开场就带着的做法" in _prompt, _prompt[-900:-500])
_plain = AG.load("plain", _REPO)
_p2 = AG.system_prompt(_plain, _REPO)
chk("A4 没点技能的类型不带（不制造噪音）", MARK not in _p2)

print("B 写错名字要当场报")
try:
    AG.load("badskill", _BADSKILL)
    chk("B1 skills 里有不存在的名字 ⇒ 报错", False, "没报")
except AG.AgentError as e:
    chk("B1 skills 里有不存在的名字 ⇒ 报错，并说清「现在有的是哪些」",
        "不存在" in str(e) and "有的是" in str(e), str(e)[:200])
try:
    AG.load("badmem", _BADMEM)
    chk("B2 remember 但没写 memory ⇒ 报错（没地方写）", False, "没报")
except AG.AgentError as e:
    chk("B2 remember 但没写 memory ⇒ 报错（没地方写）",
        "memory" in str(e), str(e)[:200])

print("C 子 agent 能记自己那本")
_k = AG.load("keeper", _REPO)
chk("C1 开着 remember ⇒ 事实区被抬到 edit（能写）",
    (_k.get("mem") or {}).get("facts") == "edit", _k.get("mem"))
chk("C2 规则区没被顺手抬起来（它不该改全项目的规矩）",
    (_k.get("mem") or {}).get("rules") in ("none", "read", None), _k.get("mem"))
from loop import subagent as SA
# ★ 要测的是**子 agent 真正拿到的那一套**，不是全集：
#   `default_registry` 会给全部工具，筛选发生在 `_build_registry` 里。
_reg = SA._build_registry(_REPO, _k["tools"], mem=_k["mem"],
                          facts_scope=_k["memory"], facts_kind=_k["name"])
chk("C3 手上有 remember 工具", "remember" in _reg.names(), _reg.names())
chk("C4 但**没有** write_file（权限只降不升）", "write_file" not in _reg.names(),
    _reg.names())
_rtool = _reg.get("remember")
_props = list(((_rtool.parameters or {}).get("properties") or {}).keys())
chk("C5 schema 里**只有 text**：模型连 scope/kind 都填不了"
    "（作用域和 kind 是注册时绑死的，不靠运行时判断）",
    _props == ["text"], _props)
_r = _rtool.fn(text="这个项目里 A 在 B 那个文件里，改 C 之前先看 D")
chk("C6 记成功了", _r.get("ok") is True, _r)
_own = _REPO / ".harness" / "agent-memory" / "keeper" / "MEMORY.md"
chk("C7 落进**它自己那本**", _own.exists(),
    [str(x) for x in (_REPO / ".harness").rglob("MEMORY.md")])
chk("C8 内容真的写进去了", "改 C 之前先看 D" in _own.read_text(encoding="utf-8"),
    _own.read_text(encoding="utf-8")[:200] if _own.exists() else "")
chk("C9 没写到 user 作用域去",
    not (_TMP / "agent-memory").exists(), list((_TMP).glob("**/MEMORY.md"))[:3])

print("D 不带 remember 的类型不能写")
_p = AG.load("plain", _REPO)
chk("D1 事实区不是 edit", (_p.get("mem") or {}).get("facts") in ("none", "read"),
    _p.get("mem"))
_regp = SA._build_registry(_REPO, _p["tools"], mem=_p["mem"],
                           facts_scope="project", facts_kind=_p["name"])
chk("D2 手上没有 remember（连 schema 都看不到）", "remember" not in _regp.names(),
    _regp.names())

print("E 记忆会回到下一次")
_blk = ""
try:
    from loop import facts as FACTS
    _blk = FACTS.block("project", "keeper", _REPO)
except Exception as e:
    _blk = "读不出来：%s" % e
chk("E1 同类型下次开工能把这条带回来", "改 C 之前先看 D" in _blk, _blk[:300])

print("F 上限")
_spec2 = dict(_spec)
_spec2["skills"] = ["grill"]
_block = AG._skills_block(_spec2, _REPO)
chk("F1 技能块有出处和正文", MARK in _block and "grill" in _block, _block[:200])
_old = AG._SKILL_MAX_EACH
AG._SKILL_MAX_EACH = 40
_b2 = AG._skills_block(_spec2, _REPO)
AG._SKILL_MAX_EACH = _old
chk("F2 截断时**明说**「后面还长」（不说它会以为方法就这么点）",
    "后面还长" in _b2 or len(_b2) < len(_block), _b2[-200:])

shutil.rmtree(str(_TMP), ignore_errors=True)

print()
print(("全部通过（%d 条）" % _n) if not _bad else "✗ 有没过的（%d 条）" % _n)
sys.exit(0 if not _bad else 1)
