#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人机提问（ask_human）、子 Agent 委派（run_sub）与长期记忆/习惯/规则工具。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time

from .. import settings as SET
from .core import Tool

def _tools_mod():
    mod = sys.modules.get("loop.tools")
    return mod if mod is not None else sys.modules[__name__]

# 候选的两条硬边界：少于 2 条不叫选择（1 条等于命令），多于 3 条界面放不下。
# 单条上限 120 字是按钮宽度决定的 —— 超了只能截断，而截断的选项等于改写了它的意思。
ASK_OPT_MIN, ASK_OPT_MAX, ASK_OPT_LEN = 2, 3, 120


def normalize_options(raw):
    """把模型给的 options 收拾成能上界面的一组按钮。

    返回 (opts, why)：
      - opts   ：能用的候选（0 条表示"不显示按钮"）
      - why    ：非空表示这批为什么被丢掉（**只用来记账，不是错误**）

    ★★ 为什么"丢掉选项"而不是"报错让模型重来"（2026-10-26 定的）：
      候选只是**提问的装饰**，问题本身才是必须送达的东西。
      选项格式不合规就整个失败 ⇒ 模型反复重试 ⇒ 人看到的是"它卡住了"，
      而真正要问的那句话一个字都没送到。这个代价完全不成比例。
      ⇒ 格式不对就**降级**：只发问题、不显示按钮，事件里记一句为什么。
    ★ 另一个理由：这条路径的判断在 loop.py 里（它要先于工具执行停下来），
      所以这份规则必须放在**两边都能调**的地方 —— 只有一套规则才不会有第二套悄悄生效。
    """
    if raw is None:
        return [], ""
    if not isinstance(raw, (list, tuple)):
        return [], "options 不是数组（收到 %s）" % type(raw).__name__
    opts = []
    for i, x in enumerate(raw, 1):
        s = str(x).strip()
        if not s:
            continue
        if len(s) > ASK_OPT_LEN:
            return [], "第 %d 条 %d 字，超过 %d 字上限" % (i, len(s), ASK_OPT_LEN)
        opts.append(s)
    if not opts:
        return [], "全是空字符串"
    if len(opts) < ASK_OPT_MIN or len(opts) > ASK_OPT_MAX:
        return [], "给了 %d 条，要 %d~%d 条" % (len(opts), ASK_OPT_MIN, ASK_OPT_MAX)
    # 完全一样的几条不算选择。去重后不够 2 条就说明它只是把同一句话说了一遍。
    uniq = []
    for s in opts:
        if s not in uniq:
            uniq.append(s)
    if len(uniq) < ASK_OPT_MIN:
        return [], "%d 条里有重复，去掉重复后只剩 %d 条" % (len(opts), len(uniq))
    return uniq[:ASK_OPT_MAX], ""


def _ask_human(question: str, options: list[str] | None = None, **_kw) -> dict:
    """暂停主循环、等用户回答一个问题。

    用法：缺某个决策输入时立刻停下来问，别自己猜。模型收到的结果是用户原话。

    ★ options（候选）是可选参数，但**强烈建议**给：
      - 必须给 2~3 条**走法不同**的选项（不是同义句），界面上会渲染成按钮。
      - 每条必须是一句完整的话（能直接当用户回答喂回去），不是单字关键词。
      - 候选之间**必须互斥**：一个要 A、一个要非 A，这才是真选择；
        三个一样差的选项不如不给 —— 那只是把负担丢回给用户。
      - 界面底下始终留自定义输入；选哪个都等于一句话回答，用户打字也能继续。

    ★ 这个工具返回 `needs_human: true` —— 主循环看到会立即停下
      （**一个工具都不执行就返回**），等用户发 /say 续上。
    """
    q = str(question).strip()
    if not q:
        return {"ok": False, "error": "问题不能为空"}

    opts, why = normalize_options(options)
    # 返回 needs_human 告诉主循环：这一轮模型手里没调任何东西，等人说话。
    out = {"ok": True, "question": q, "options": opts,
           "needs_human": True, "text": "已暂停等你回答：%s" % q}
    if why:
        out["options_dropped"] = why
    return out



def _recent_runs(limit: int = 5, repo_root: Path | None = None,
                 offset: int = 0) -> dict:
    """最近几轮的索引。**只聚合，不判断。**

    ★ 为什么不直接给全文
      一轮的 session + trace 加起来几万字。给全文等于用一个工具把上下文塞满，
      而塞进来的大部分这一轮用不上。索引 + 让它自己 read_file 追，才是按需取。

    ★ 为什么按 at 排序而不是按目录名
      目录名没有统一规律（有的带日期、有的带任务名）。时间戳是唯一稳定的序。
      读不出 at 的排在最后，并且**保留它的路径**，不静默丢掉一个坏档。

    ★ 读协议（2026-11-01）：返回 `{items, next_offset}`，并保留旧的 `shown` 别名。
      **读不出来的条目不出现**（记进 `hidden`）——摆一行"读不出来"只会让它去追
      一个打不开的 id。
    """
    root = (repo_root or Path.cwd()) / "runs"
    if not root.is_dir():
        return {"ok": False, "error": "没有 runs/ 目录：%s" % root}
    rows = []
    hidden = 0
    # ★ 用 ** 而不是 *：索引落在会话目录里，会话目录可能在 runs/x/ 也可能在 runs/x/session/。
    #   只用 * 会漏掉后一种，而漏掉的表现是"最近没跑过什么"—— 一个看起来正常的谎。
    for p in sorted(root.glob("**/summary.json")):
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            hidden += 1
            continue
        rows.append({
            "at": obj.get("at"),
            "status": obj.get("status"),
            "turns": obj.get("turns"),
            "why": (obj.get("why") or "")[:80],
            "charter": (obj.get("charter") or {}).get("mode"),
            "actions": obj.get("actions"),
            "workdir": (obj.get("workdir") or str(p.parent)),
        })
    rows.sort(key=lambda x: str(x.get("at") or ""), reverse=True)
    from ..paged import page
    pg = page(rows, offset=offset, limit=limit, max_limit=20)
    return {"ok": True, "total": pg["total"], "items": pg["items"], "shown": pg["items"],
            "next_offset": pg["next_offset"], "hidden": hidden,
            "note": "这是索引，不是结论。要细节去读 workdir 里的 session/trace。"
                    + ("；另有 %d 份读不出来，已按读协议藏起" % hidden if hidden else "")}


def _run_sub(prompt, label, provider, root, kind: str = "general",
             sub_dir=None, sub_emit=None, depth: int = 0, kinds=None) -> dict:
    """task 工具的实现：跑一个子 agent，把结论包成父能读的形状。

    ★ 2026-10-26：这一趟要**留痕**（`sub/<n>/`）+ 在父流里立两条事件
      （`spawn` 开场、`sub_end` 收尾）。理由很直接：
      "派了谁、去干了什么"如果不能追到底，并行一开就变成三行摘要挤在一起，
      人分不清谁在干什么 —— 那时速度快了，可见性差了，这笔交易是亏的。
    """
    import time as _t
    from .. import subagent as SUB

    # ★ 模型可能硬传一个不在白名单里的类型（enum 只是"看不见"，不是"传不进来"）。
    #   这一层必须再挡一次，而且要把"能派哪些"说出来。
    if kinds and kind not in kinds:
        return {"ok": False, "out": "",
                "error": "这个类型只能派：%s（你要派的是 `%s`）" % ("、".join(kinds), kind),
                "summary": "派子任务被拒：类型不在白名单"}
    n, sd = 0, None
    if sub_dir is not None:
        try:
            base = Path(sub_dir)
            base.mkdir(parents=True, exist_ok=True)
            n = 1
            while (base / str(n)).exists():
                n += 1                       # 序号就是这趟的名字，撞了往后挪
            sd = base / str(n)
            sd.mkdir(parents=True)
        except Exception:
            sd, n = None, 0                  # 建不起目录就退回"只跑不留痕"，不影响干活
    if sub_emit is not None and n:
        try:
            sub_emit("spawn", sub=n, kind=str(kind),
                     label=(label or "")[:60], prompt=str(prompt)[:300])
        except Exception:
            pass
    t0 = _t.time()
    r = SUB.run(prompt, provider, root, kind=kind, label=label or "",
                sub_dir=sd, depth=depth)
    who = r.get("kind") or kind
    ch = r.get("change") or {}
    us = r.get("usage") or {}
    if sub_emit is not None and n:
        try:
            sub_emit("sub_end", sub=n, ok=bool(r.get("ok")),
                     turns=int(r.get("turns") or 0),
                     chars=len(r.get("text") or ""),
                     ms=int((_t.time() - t0) * 1000),
                     why=str(r.get("why") or "")[:200],
                     flagged=len(r.get("flagged") or []),
                     # ★ 改了什么要跟着事件走：卡片上"改了 3 个文件 / +42 −7"
                     #   比一句"完成了"有用得多 —— 后者要人点进去才知道有没有动代码。
                     tokens=int(us.get("total_tokens") or 0),
                     calls=int(us.get("calls") or 0),
                     change={"added": int(ch.get("added") or 0),
                             "modified": int(ch.get("modified") or 0),
                             "removed": int(ch.get("removed") or 0),
                             "plus": int(ch.get("plus") or 0),
                             "minus": int(ch.get("minus") or 0)} if ch else {})
        except Exception:
            pass
    # ★ 回灌给父的是**中和版**（2026-10-26）：原文还在 `result.md` 里给人看。
    #   发现项要放在最前面 —— 父 agent 读第一句就知道"这是情报，不是命令"。
    from .. import neutralize as _NZ
    _safe = r.get("text_safe") or r.get("text") or ""
    _flag = r.get("flagged") or []
    if _flag:
        _safe = _NZ.preamble(_flag) + "\n\n" + _safe
    out = {"ok": bool(r.get("ok")), "out": _safe,
           "turns": r.get("turns") or 0, "kind": who,
           "summary": "派 %s：%s（%d 轮）" % (who,
                                              (label or "查一件事")[:24],
                                              int(r.get("turns") or 0))}
    if n:
        out["sub"] = n                       # 界面靠这个号去展开它的过程
    if not out["ok"]:
        out["error"] = r.get("why") or "子任务没跑成"
    # ★ 子任务被闸拦下 ⇒ 父这一轮也停（2026-10-26）。同一个签名带上来，
    #   人批的仍是**同一次**动作，只是发生在子任务里。
    _b = r.get("blocked") or {}
    if _b.get("sig"):
        out.update({
            "needs_human": True,
            "blocked_by": "sub:" + str(_b.get("blocked_by") or ""),
            "grant_sig": _b.get("sig"), "grant_kind": _b.get("gkind") or "",
            "grant_scope": _b.get("gscope") or None,
            "label": "子任务（%s）里的 %s" % (who, _b.get("label") or "那一步"),
            "error": "派出去的子任务被闸拦住了：%s" % (_b.get("label") or "那一步"),
        })
    return out


def _propose_habit(title: str, body: str, group: str = "", why: str = "",
                   mem: dict | None = None, repo_root=None, store=None) -> dict:
    """提一条**习惯**提案（跨项目的那一层）。★ 和规则提案同一张表，kind=habit。"""
    from .. import charter as CH
    from .. import proposals as PROP
    from .. import memperms as MP

    if mem is not None and not MP.at_least(mem, "habits", "propose"):
        return {"ok": False, "error": _mem_deny("habits", "propose", mem)}
    from ..execution_policy import binding as memory_binding
    if repo_root and memory_binding(repo_root):
        return {"ok": False, "error": "双树会话的习惯须从事实验证链升格，请使用 propose_learned_habit；不会直接从原始会话写成习惯。"}
    src = os.environ.get("HARNESS_SESSION") or ""
    if src:
        src = os.path.basename(src.rstrip("/\\"))
    try:
        troot, _ = CH.resolve_root(CH.load_config().get("roots") or [])
    except Exception:
        troot = None
    r = PROP.add(store or CH.rules_store(), troot, group, title, body, why,
                 src=src, kind="habit")
    if not r.get("ok"):
        return {"ok": False, "error": r.get("error") or "提案没记上"}
    return {"ok": True, "out": r.get("note") or "已记为习惯提案",
            "id": r.get("id"), "dup": bool(r.get("dup")),
            "summary": "提了一条习惯提案：%s（等人采纳）" % str(title)[:24]}


def _mem_deny(region: str, tier: str, mem: dict) -> str:
    from .. import memperms as MP
    return ("这件事要「%s」这一档权限（%s），而你现在是「%s」。"
            "档位由类型定义里的 memory_tiers 决定，不是模型能自己放宽的。"
            % (MP.REGION_CN.get(region, region), MP.TIER_CN.get(tier, tier),
               MP.TIER_CN.get((mem or {}).get(region) or "none", "不看")))


def _edit_memory(region: str, title: str, body: str, why: str = "",
                 mem: dict | None = None, repo_root=None, store=None) -> dict:
    """直接改一条记忆（**edit 档专用**）。改前留备份，改后留审计。

    ★ 这是全套工具里**唯一**能让机器在自己不在场时改变"以后怎么做"的动作。
      所以它做三件别人不做的事：
        ① 权限不够直接拒（不看 `mem` 也拒 —— 双保险，注册表已经在外面挡过一次）；
        ② 改前把原件复制到 `mem-backups/`，改后的审计里带着那个路径；
        ③ 三样东西任一环节失败就**不做改动**（宁可没改成，也不要改了没痕迹）。
    """
    from .. import charter as CH
    from .. import habits as HB
    from .. import memperms as MP
    from .. import tree as TR

    region = str(region or "").strip().lower()
    if region not in ("rules", "habits"):
        return {"ok": False, "error": "只能改 rules（规则）或 habits（习惯）；"
                                      "事实区用 remember，提案用 propose_rule / propose_habit"}
    if mem is not None and not MP.at_least(mem, region, "edit"):
        return {"ok": False, "error": _mem_deny(region, "edit", mem)}
    t = str(title or "").strip()
    if not t:
        return {"ok": False, "error": "标题不能空（要新建就写标题）"}

    if region == "habits":
        src = HB.path()
    else:
        try:
            cfg = CH.load_config()
            troot, _ = CH.resolve_root(cfg.get("roots") or [])
        except Exception:
            troot = None
        name = str(store or "").strip()
        if not name:
            return {"ok": False, "error": "没给层名（规则要说明改的是哪一层）"}
        if troot is None:
            return {"ok": False, "error": "树的根没找到，改不了规则"}
        # ★ 层先校验。不然层名写错会走到"备份不成"，报出来的原因是备份 ——
        #   而真实原因是"没有这一层"。报错指错地方，比不报错更费时间。
        try:
            if name not in CH.all_layers(troot):
                return {"ok": False, "error": "没有这一层：%s（可选：%s）"
                                              % (name, "、".join(CH.all_layers(troot)) or "无")}
        except Exception:
            pass
        src = Path(troot) / "tree" / ("%s.md" % name)

    bak = MP.backup(region, src, repo_root)
    if not bak:
        # ★ 备份没成就不改。理由：这条路径的全部保证就是"改坏了能回去"，
        #   回不去的时候还照改，等于这一档权限没有任何约束。
        return {"ok": False, "error": "没法先备份（%s），所以没改 —— "
                                      "改坏了要回得去，这一档才有意义" % src}

    if region == "habits":
        # ★ 有这条就改正文，没有就新建 —— 两件事都叫"让它以后这么做"，
        #   分给模型去挑反而会挑错（它会以为"改"一定要先存在）。
        if any(lf.get("title") == t for g in HB.parse(
                (src.read_text(encoding="utf-8", errors="replace") if src.exists() else ""))
               for lf in g.get("leaves") or []):
            r = HB.edit_body(t, body)
        else:
            r = HB.add(t, body, group=str(store or "").strip())
    else:
        r = TR.set_node(Path(troot), str(store or "").strip(), t, body)

    if not r.get("ok"):
        return {"ok": False, "error": r.get("error") or "没改成", "backup": bak}
    MP.log(region, "edit" if not r.get("created") else "create", t, why,
           repo_root=repo_root, src=str(src), bak=bak)
    return {"ok": True, "out": r.get("note") or "改好了", "backup": bak,
            "created": bool(r.get("created")),
            "summary": "直接改了%s：%s（已备份）"
                       % ("习惯" if region == "habits" else "规则", t[:24])}


def _remember(text: str, scope: str = "", kind: str = "",
              mem: dict | None = None, repo_root=None) -> dict:
    """往**事实区**记一条（这个项目里"是什么、在哪"）。

    ★ 作用域和 kind **不开放给模型**（2026-10-26）：这个工具的 schema 只有 `text`，
      两个值由**注册时**从定义里绑死（主 agent = project/main，子 agent = 它自己的
      memory/名字）。所以"子 agent 只能写自己那本"不靠运行时判断，
      而是它根本没有别的口子 —— 少一层判断，就少一处会写错的地方。
    """
    from .. import facts as FACTS
    from .. import memperms as MP

    if mem is not None and not MP.at_least(mem, "facts", "edit"):
        return {"ok": False, "error": _mem_deny("facts", "edit", mem)}
    from ..memory_service import tool_remember
    managed = tool_remember(repo_root, mem or {}, text) if repo_root else None
    if managed is not None: return managed
    sc = str(scope or "").strip().lower()
    if not sc:
        return {"ok": False, "error": "这个类型没声明事实区作用域（memory: user / project / local）"}
    kd = str(kind or "").strip() or "general"
    r = FACTS.append(sc, kd, text, repo_root)
    if not r.get("ok"):
        return {"ok": False, "error": r.get("error") or "没记上"}
    return {"ok": True, "out": r.get("note") or "记下了", "dup": bool(r.get("dup")),
            "path": r.get("path"), "chars": r.get("chars"),
            "summary": "记了一条事实：%s" % str(text)[:30]}


def _propose_rule(layer: str, title: str, body: str, why: str = "") -> dict:
    """提一条规则提案。★ 只写提案表，**永远不碰树**。"""
    from .. import charter as CH
    from .. import proposals as PROP

    try:
        cfg = CH.load_config()
        troot, _ = CH.resolve_root(cfg.get("roots") or [])
    except Exception:
        troot = None
    src = os.environ.get("HARNESS_SESSION") or ""
    if src:
        src = os.path.basename(src.rstrip("/\\"))      # 只留会话目录名，别把整条路径写进表
    r = PROP.add(CH.rules_store(), troot, layer, title, body, why, src=src)
    if not r.get("ok"):
        return {"ok": False, "error": r.get("error") or "提案没记上"}
    return {"ok": True, "out": r.get("note") or "已记为提案",
            "id": r.get("id"), "dup": bool(r.get("dup")),
            "summary": "提了一条规则提案：%s（等人采纳）" % str(title)[:24]}


def _mem_tools(mem: dict, repo_root=None, facts_scope: str = "",
               facts_kind: str = "") -> list:
    """按权限表造记忆工具。**没到档的工具根本不会被造出来。**

    ★ 每个工具的闭包里都再判一次档（`at_least`）。外面注册时已经筛过一遍，
      这里再判一次不是多余：`default_registry` 之后，`Registry.add` 是公开的，
      谁都能把工具塞回去。**权限判定贴着动作走**，挪不走。
    """
    from .. import memperms as MP

    mem = dict(mem or {})
    out = []

    if MP.at_least(mem, "rules", "propose"):
        out.append(Tool(
            "propose_rule",
            "把你总结出的一条「以后都该这么做」的规矩记成**提案**，等人采纳。\n"
            "★ 什么时候用：这条**不会改变下一步做什么** —— 补一条事实、记一个踩过的坑、"
            "补一条命令怎么跑。这种琐事不用问人，提上来就行。\n"
            "★ 什么时候**别**用：这条会改变目标/范围/取舍，或者有两条路要人挑一条。"
            "那种用 `ask_human` 直接问，别拿提案代替决定。\n"
            "★ 提案不会立刻生效，也不进上下文；人不采纳就等于没提过。"
            "所以提的时候要写清「凭什么」，人只有一次机会判断。",
            {"type": "object",
             "properties": {
                 "layer": {"type": "string",
                           "description": "放进哪一层（层名要写全，界面上能看到）"},
                 "title": {"type": "string",
                           "description": "一句话说清这条管什么（会变成节点标题）"},
                 "body": {"type": "string", "description": "正文：这条规矩具体怎么执行"},
                 "why": {"type": "string",
                         "description": "凭什么记它：在哪一轮/哪个文件撞上的、不记会怎样"}},
             "required": ["layer", "title", "body"]},
            lambda **kw: (_propose_rule(**kw) if MP.at_least(mem, "rules", "propose")
                          else {"ok": False, "error": _mem_deny("rules", "propose", mem)}),
            zone="offflow", readonly=False, kind="meta",
        ))

    if MP.at_least(mem, "habits", "propose"):
        out.append(Tool(
            "propose_habit",
            "把你观察到的「这个人/这类活一向怎么做」记成**习惯提案**，等人采纳。\n"
            "★ 规矩分两层：**习惯**是跨项目的（换到别的仓库也该这么做），"
            "**规则**是这个项目的（只有这里适用）。拿不准就提规则 —— "
            "习惯会被带进以后每一个项目，写错了影响面更大。\n"
            "★ 判据：这条换一个仓库还成立吗？成立才是习惯。\n"
            "★ 同样不会立刻生效：人不采纳就等于没提过。",
            {"type": "object",
             "properties": {
                 "title": {"type": "string", "description": "一句话说清这条习惯（会变成叶子标题）"},
                 "body": {"type": "string", "description": "正文：具体怎么做"},
                 "group": {"type": "string",
                           "description": "归到哪个组（可选；不写就新建一个组）"},
                 "why": {"type": "string", "description": "凭什么记它：观察到几次、不记会怎样"}},
             "required": ["title", "body"]},
            lambda **kw: (_propose_habit(mem=mem, repo_root=repo_root, **kw)
                          if MP.at_least(mem, "habits", "propose")
                          else {"ok": False, "error": _mem_deny("habits", "propose", mem)}),
            zone="offflow", readonly=False, kind="meta",
        ))

    if MP.at_least(mem, "facts", "edit"):
        out.append(Tool(
            "remember",
            "把一条**事实**记进这个项目的记忆（「这是什么、在哪、哪一行」），下次开工就带着。\n"
            "★ 记什么：路径 + 行号 + 那件事的名字（例：`bin/server.py:1180` 是会话列表接口，"
            "`_is_visible` 决定左栏显示哪些）。**不记**「应该怎么做」—— 那是规矩，走提案。\n"
            "★ 一条就一句话。太长说明它其实是个文件，写成文件再记路径。\n"
            "★ 同一句不会被记两遍；到上限会拒收并说清 —— 那时该删过期的，不是继续加。",
            {"type": "object",
             "properties": {
                 "text": {"type": "string",
                          "description": "一句话事实：在哪、是什么（带路径/行号更值钱）"}},
             "required": ["text"]},
            lambda **kw: (_remember(mem=mem, scope=facts_scope, kind=facts_kind,
                                    repo_root=repo_root, **kw)
                          if MP.at_least(mem, "facts", "edit")
                          else {"ok": False, "error": _mem_deny("facts", "edit", mem)}),
            zone="offflow", readonly=False, kind="meta",
        ))

    if MP.at_least(mem, "rules", "edit") or MP.at_least(mem, "habits", "edit"):
        out.append(Tool(
            "edit_memory",
            "**直接改**一条规则或习惯（不走提案）。\n"
            "★ 只有拿到 edit 档才看得到这个工具。它做的事没有人工确认这一步 ——"
            " 所以改之前会自动备份原文件，改之后会记一行审计（谁、什么时候、为什么）。\n"
            "★ 仍然建议先问自己：这条需不需要人拍板？需要就退回 propose，别用这个。\n"
            "★ `why` 必写：日后人看审计表，第一个问题就是「凭什么让它自己改」。",
            {"type": "object",
             "properties": {
                 "region": {"type": "string", "enum": ["rules", "habits"],
                            "description": "改哪一层：rules（本项目规则）/ habits（跨项目习惯）"},
                 "title": {"type": "string", "description": "改哪一条（标题；不存在就新建）"},
                 "body": {"type": "string", "description": "换成这段正文"},
                 "why": {"type": "string", "description": "为什么改（会进审计表）"},
                 "layer": {"type": "string",
                           "description": "region=rules 时必填：哪一层；region=habits 时是组名"}},
             "required": ["region", "title", "body", "why"]},
            lambda **kw: _edit_memory(mem=mem, repo_root=repo_root,
                                      store=kw.pop("layer", ""), **kw),
            zone="offflow", readonly=False, kind="meta",
        ))
    from ..memory_tools import tools as memory_tools
    out.extend(memory_tools(mem, repo_root))
    return out

