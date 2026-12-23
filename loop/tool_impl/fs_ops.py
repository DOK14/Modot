#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工作区文件读写与编辑层：路径护栏、先读后改校核、冲突声明、图片读取与统一 Diff。"""
from __future__ import annotations

import base64
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from .. import leaks as _LKS
from .. import settings as SET
from .core import (
    _bytes_in, _ledger, _read_normalized, _sha_of, _udiff, _write_normalized,
)

def _tools_mod():
    mod = sys.modules.get("loop.tools")
    return mod if mod is not None else sys.modules[__name__]

def _read_image(path: str, max_mb: float = 4.0) -> dict:
    """把一张本地图片读成模型能看的形式。

    ★ 图片**不能**走普通工具结果的通道：工具结果会被压成 4000 字的一行文本，
      图片 base64 动辄几百 KB,塞进去必然被截断 —— 而截断后的 base64
      不是"少看一点图"，是一张**坏图**（解码失败，模型那边直接报错）。
      ⇒ 所以这里只返回一个 image 字段，由 loop 把它**摘出来**，
        另起一条 user 消息送进上下文（图片只能以 user 角色进对话）。
    """
    try:
        q = Path(str(path)).expanduser()
        if not q.is_absolute():
            q = (Path.cwd() / q)
        q = q.resolve()
        if not q.exists():
            return {"ok": False, "error": "没有这个文件：%s" % q}
        size = q.stat().st_size
        if size > max_mb * 1024 * 1024:
            return {"ok": False,
                    "error": "图太大（%.1f MB），上限 %.0f MB。先裁小或换成 jpg"
                             % (size / 1048576, max_mb)}
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp", ".gif": "image/gif"}.get(q.suffix.lower())
        if not mime:
            return {"ok": False, "error": "只认 png / jpg / webp / gif，这个是 %s"
                                          % (q.suffix or "无扩展名")}
        b64 = base64.b64encode(q.read_bytes()).decode()
        return {"ok": True, "path": str(q), "bytes": size,
                "note": "图已经在你看得见的上下文里了，直接描述你看到的内容",
                "image": {"name": q.name, "path": str(q), "bytes": size,
                          "data_url": "data:%s;base64,%s" % (mime, b64)}}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _protected(p: Path, action: str = "write"):
    """踩到底线了吗（凭据 / 系统关键写 / **给自己放权**）→ 是就返回一个"不给"的结果。

    ★ 为什么必须挡：许可表和规则文件如果 agent 自己能写，那"停下来问"就变成
      "它自己给自己批一张条子"；而私钥、浏览器 Cookie 这类东西读一次就泄露了。
      这是整条链上唯一一处"被绕了也不会报错"的地方，所以宁可多一道。

    ★ 为什么 action 要分开（2026-10-26）：读和写不是一回事 ——
      读 `C:/Windows/...` 是排查问题要用的（放行），写它是另一件事（拒绝）。
      一刀切会把"排查系统问题"这条路堵死，而用户明确说过那条路要留。
    """
    try:
        from .. import baseline as BL
        h = BL.hit(action, p)
        if h:
            BL.record(h, src="file:" + str(action))
            return {"ok": False, "error": "这个文件不归 agent 管：%s" % p,
                    "why": BL.text(h),
                    "hint": "要改它请人来做（`python bin/grant.py` / `bin/rules.py` 就是给人用的）；"
                            "要读，请人贴给你。"}
    except Exception:
        return {"ok":False,"error":"文件安全检查失败，未读取或修改文件"}
    try:
        # Extra protection for explicit control-plane files.
        from .. import grants as G
        if G.is_protected(p):
            return {"ok": False,
                    "error": "这个文件不归 agent 管：%s" % p,
                    "why": "它是安全状态（许可表 / 接口钥匙 / 凭据）。"
                           "能读就能伪造授权，能写就等于自己给自己批条子。",
                    "hint": "要改它请人来做（`python bin/grant.py` 就是给人用的）。"}
    except Exception:
        return {"ok":False,"error":"安全状态检查失败，未读取或修改文件"}
    return None


def _abs(path: str, root=None) -> Path:
    """相对路径一律按**工作区根**解析，不按进程 cwd。

    ★ 为什么非改不可（2026-10-26）：以前这些工具直接用 `Path(path)`，
      而进程 cwd 通常是主工作区。主循环里两者恰好相等，所以一直没露。
      但子 agent 的 root 是**隔离副本**，它说"写 a.txt"就落到了主工作区 ——
      隔离被绕过，而 policy 拿副本做边界，于是写入被拦、子 agent 以为自己改了。
      那种错不报错，只是"什么都没发生"，最难查。
    """
    p = Path(path)
    if root is None or p.is_absolute():
        return p
    return Path(root) / p


def _list_dir(path: str = ".", root=None, limit: int = 200) -> dict:
    """列一个目录。**必须有这个工具**（2026-10-26 发现它一直在允许清单里、却没实现）：
    子 agent 的定义里写着 `tools: read_file, list_dir`，而 `list_dir` 从来没有被注册过 ——
    筛选那一步把不存在的名字静默丢掉，于是它们少了一只手，且没有任何提示。
    """
    from pathlib import Path as _P
    d = _P(path)
    if not d.is_absolute():
        d = _P(root or ".") / d
    try:
        d = d.resolve()
    except OSError:
        pass
    if not d.is_dir():
        return {"ok": False, "error": "不是一个目录：%s" % path}
    base = _P(root or ".").resolve()
    out = []
    try:
        for x in sorted(d.iterdir(), key=lambda y: (not y.is_dir(), y.name.lower())):
            try:
                st = x.stat()
            except OSError:
                continue
            try:
                rel = str(x.relative_to(base)).replace("\\", "/")
            except ValueError:
                rel = str(x)
            out.append({"name": x.name, "path": rel,
                        "dir": x.is_dir(), "size": 0 if x.is_dir() else st.st_size})
            if len(out) >= max(1, min(int(limit or 200), 500)):
                break
    except OSError as e:
        return {"ok": False, "error": "读不了这个目录：%s" % e}
    return {"ok": True, "path": str(d), "entries": out, "count": len(out),
            "note": "" if out else "空目录"}


def _code_search(query: str, limit: int = 8, root=None) -> dict:
    """按词找代码。索引不存在就**当场建一次**（几秒），别让人先去跑别的命令。"""
    from .. import index as IX
    return IX.search(query, limit=limit, root=root)


def _code_outline(path: str = "", root=None) -> dict:
    from .. import index as IX
    return IX.outline(path or None, root=root)


def _code_reindex(root=None) -> dict:
    from .. import index as IX
    return IX.build(root)


def _read_file(path: str, max_chars: int = 0, offset: int = 0, line: int = 0,
               ledger: dict | None = None, root=None) -> dict:
    p = _strip_stage(_abs(path, root))
    _pp = _protected(p, "read")
    if _pp:
        return _pp
    if not p.exists():
        return {"ok": False, "error": "文件不存在：%s" % path}
    t, style, nbytes = _read_normalized(p)
    # ★★ 单位必须说清（2026-10-27 实测的坑）：`grep -n` / `code_search` 给的是**行号**，
    #   而这个工具的 `offset` 是**字符**偏移。一个 agent 拿行号当偏移传，
    #   工具不报错、照样返回另一段内容 —— 于是它一直在读错位置，
    #   10 轮全花在"找那个判据组"，一个字没写。
    #   ⇒ 两件事：①多给一个 `line`（真正按行）；②offset 越界就**报错**，不夹逼。
    if int(line or 0) > 1:
        _all = t.splitlines(keepends=True)
        if int(line) > len(_all) + 1:
            return {"ok": False,
                    "error": "这个文件只有 %d 行，没有第 %d 行（offset 是字符数，不是行号）"
                             % (len(_all), int(line))}
        offset = sum(len(x) for x in _all[:int(line) - 1])
    lo = max(0, offset)
    if lo > len(t):
        return {"ok": False,
                "error": "offset 是**字符**偏移，这个文件全文只有 %d 字，%d 已经越界。"
                         "你手上那个数如果来自 grep / code_search，那是**行号**，"
                         "请改用 line 参数。" % (len(t), lo)}
    # ★★ 读文件**不设长度上限**（2026-10-27 用户：「我不是说不要在读取和输出上做任何限制吗」）。
    #   原来默认 4000 字，实测模型还会自己再压到 2500 / 1500 —— 它读到一半、看不到后面，
    #   而"只读到一部分不算读过"这道门又要求它必须读到要改的地方，于是每一轮都在付利息。
    #   ⇒ `max_chars` **不再截断**（参数留着只为兼容旧调用，传了也照全文给）；
    #     起点仍由 `line` / `offset` 决定 —— 少读不行，多读没关系。
    hi = len(t)
    chunk = t[lo:hi]
    full = (lo == 0 and hi >= len(t))

    # ★ 读到哪儿就记到哪儿 —— 不是"读全才算读过"。
    #   大文件不可能为了改一个字读全 10000 字；但**改哪儿就必须读到哪儿**。
    #   所以记区间，edit 时按位置判。
    #   这个区别是踩出来的：最早写成"部分读不记账"，结果 need-read 那道门成了死代码 ——
    #   而它恰恰是最该活着的那道。
    key = str(p.resolve())
    cur_sha = _sha_of(p)
    _st = _ledger(ledger)
    st = _st.get(key)
    if not st or st.get("sha") != cur_sha:
        st = {"sha": cur_sha, "ranges": []}
        _st[key] = st
    if (lo, hi) not in st["ranges"]:
        st["ranges"].append((lo, hi))
    covered = min(len(t), sum(b - a for a, b in st["ranges"]))

    # ★ 内容检测（2026-10-26）：这一段是要**进模型上下文**的，所以在这里就遮。
    #   路径规则管不到这种情况 —— `notes.txt` 这个文件名一点都不敏感，
    #   敏感的是里面躺着一把 key。遮掉的是**值**，名字留着，人照样看得懂。
    safe, _lk = _LKS.redact(chunk)
    _note = ("" if full else
             "这次给的是第 %d–%d 字（全文 %d 字）。累计读过 %d 字；"
             "**要改的位置必须在读过的区间里**，否则会被拦。" % (lo, hi, len(t), covered))
    if _lk:
        _note = ((_note + "　") if _note else "") + (
            "%s（%s）。**遮掉的地方不能用来当 edit 的原文** —— 那不是文件里的字。"
            "要看真值得人自己看。" % (_LKS.summary(_lk), _LKS.where(_lk)))
    return {"ok": True, "path": str(p), "chars": len(safe), "total_chars": len(t),
            "offset": lo, "content": safe, "truncated": not full,
            "leaks": ({"count": len(_lk),
                       "kinds": sorted({x["kind"] for x in _lk}),
                       "lines": [x["line"] for x in _lk][:12]} if _lk else None),
            "eol": style, "read_ranges": st["ranges"], "covered_chars": covered,
            "note": _note}



def _closest_block(content: str, needle: str, span: int = 3) -> str:
    """找不到原文时，把文件里**最接近**的那一段贴出来。

    ★ 这是 Octomind 那个观点：每个报错都是一次提示词。
      只说 "not found" 等于什么都没说 —— 模型只能瞎猜着改下一版，
      然后失败、再猜。贴出最接近的一段，它自己就能看出差在哪。
    """
    lines = content.splitlines()
    head = (needle.strip().splitlines() or [""])[0].strip()
    if not head or not lines:
        return ""
    best_i, best_r = -1, 0.0
    for i, ln in enumerate(lines):
        r = difflib.SequenceMatcher(None, head, ln.strip()).ratio()
        if r > best_r:
            best_i, best_r = i, r
    if best_i < 0 or best_r < 0.5:
        return ""
    lo, hi = max(0, best_i - span), min(len(lines), best_i + span + 1)
    out = []
    for i in range(lo, hi):
        out.append(("%s %4d| %s" % ("→" if i == best_i else " ", i + 1, lines[i])))
    return "\n".join(out)


def _strip_stage(p):
    """把 `x.stage` 折回 `x`。

    ★ 读和改必须**用同一把钥匙**（2026-10-27）：只在 `edit_file` 里剥后缀，
      `read_file` 还按 `x.stage` 记账，于是"读过"和"要改"对不上 ——
      人会看到「改之前必须先读 x.stage」，而它明明刚读过。
    """
    if str(p).endswith(".stage"):
        return Path(str(p)[:-len(".stage")])
    return p


def _resign_if_allowed(p) -> dict | None:
    """写完之后：这个脚本本来就在免扫名单里 ⇒ 把签名更新成刚写的内容。

    ★ 实现只有一份，在 `ruleedit.resign_after_write`（另一个写入口是
      `swap.py commit`，它也调那一个）。这里只做转手，不再写第二遍逻辑。
    """
    from .. import ruleedit as RE
    return RE.resign_after_write(p)


def _note_claim(p: Path, warned_about=None) -> dict:
    """写完之后记一笔"我在动这个文件"，并把"还有谁在动"带回给模型。

    ★ 为什么放在**成功之后**而不是动手之前：写前登记会在"被门拦下 / 内容非法 /
      文件已存在"这些失败里留下一条假的"我正在改它" —— 假登记比没登记更坏，
      它会让另一个委托误以为有人正在改一个其实没人碰的文件。
    ★ 为什么异常吞掉：登记是**旁路**。它坏了不该让写文件本身失败，
      否则等于"监控挂了所以活干不了"。
    """
    try:
        from .. import claims as _CL
        return _CL.claim(p, warned_about=warned_about) or {}
    except Exception:
        return {}


def _cross_check(p: Path) -> dict:
    """写之前问一句：这条路径上有没有别的委托在动，我是不是已经被提醒过了。

    返回 {allow, warn?, blockers?, incumbent?}。**allow=False 只是不执行这一次写**，
    不停任务、不问人 —— 让模型自己换条路走。

    两 Strike 的理由（2026-11-01 用户定）：
      第一次撞上 → 只警告，让模型自己决定让不让，保留它的自主权；
      已经被提醒过还要写 → 才拦。这时保护的是**对方正在进行的工作**，
      不是文件本身，所以先到者可以继续，后到者被拦 —— 不会两边一起锁死。
    """
    try:
        from .. import claims as CL
        job, _ = CL.ident()
        prev = CL.own(p) or {}
        others = [h for h in CL.who(p) if h.get("job") != job]
        blockers = [h for h in others if job not in (h.get("yield_to") or [])]
        if not blockers:
            return {"allow": True}
        names = sorted({str(h.get("job")) for h in blockers if h.get("job")})
        warned = set(prev.get("warned_about") or [])
        if not (warned & set(names)):
            return {"allow": True, "warn": names}
        my_ts = CL.ts_of(prev) if prev else 0.0
        their_ts = min(CL.ts_of(h) for h in blockers)
        if my_ts and their_ts and my_ts < their_ts:
            return {"allow": True, "warn": names, "incumbent": True}
        return {"allow": False, "blockers": names}
    except Exception:
        return {"allow": True}


def _cross_block(p: Path, xc: dict) -> dict:
    """这一次写不执行。记录外显、通知对方，但**不停任务、不要人授权**。"""
    holders = xc.get("blockers") or []
    me = "?"
    try:
        from .. import claims as CL
        me, _ = CL.ident()
        CL.record_block(p, holders, me)
        for h in holders:
            CL.notify(h, "你拦住了 %s 对 `%s` 的写入（它已经被提醒过一次仍要写）。"
                         "你的登记仍然有效，你的工作没有被它覆盖。"
                         "如果你这段已经做完，可以让路给它。" % (me, p),
                      kind="you_blocked", path=str(p))
    except Exception:
        pass
    return {"ok": False, "blocked_by": "cross_session",
            "error": "这次写被拦下了：%s 也在改这个文件，而你已经被提醒过一次。"
                     % "、".join(holders),
            "blockers": holders,
            "why": "保护的是对方正在进行的工作，不是文件本身。"
                   "你的任务没有停，可以先做别的部分。",
            "hint": "在回复里说明这次写被拦了、被谁拦的。对方让路之后你再改它；"
                    "不要换个写法硬写同一个文件。"}


def _cross_cmd_check(flat: str, root=None):
    """命令层的同一道闸：`write_file` / `edit_file` 拦得住正门，`run_check` 不能是后门。

    做法**不是解析 shell**（那会没完没了）：先算出"我已被提醒过、且按规则会被拦"
    的那几条路径（通常为空，为空就零成本放行），再把命令里像路径的 token
    **规范化之后**跟它们比。

    ★ 为什么必须两边都规范化：登记里存的是 `Path.resolve()` 的结果，
      命令里写的可能是相对路径、可能是 Windows 的 8.3 短名。
      只做子串匹配，会漏掉"写法不同但是同一个文件"的情况（实测踩到）。
    """
    try:
        from .. import claims as CL
        cands = []
        for rec in CL.own_all():
            p = rec.get("path")
            if not p:
                continue
            xc = _cross_check(Path(p))
            if not xc.get("allow"):
                cands.append((Path(p), xc))
        if not cands:
            return None
        base = Path(root) if root else Path.cwd()
        tokens = set()
        for tok in re.split(r"[\s\"']+", str(flat or "")):
            tok = tok.strip()
            if not tok or tok.startswith("-"):
                continue
            if "/" not in tok and "\\" not in tok:
                continue
            try:
                q = Path(tok)
                if not q.is_absolute():
                    q = base / q
                tokens.add(str(q.resolve()).lower())
            except Exception:
                continue
        if not tokens:
            return None
        for p, xc in cands:
            if str(p.resolve()).lower() in tokens:
                out = dict(_cross_block(p, xc))
                out.update({"rc": 126, "cmd": str(flat)[:200]})
                return out
        return None
    except Exception:
        return None


def _share_keys(cl: dict) -> dict:
    """把登记结果压成返回值里的两个字段。没冲突就一个字段都不加（不占上下文）。"""
    if not cl or not cl.get("ok") or not cl.get("others"):
        return {}
    return {"shared_with": sorted({str(h.get("job")) for h in cl["others"] if h.get("job")}),
            "share_note": cl.get("note") or ""}


def _write_file(path: str, content: str, overwrite: bool = False,
                ledger: dict | None = None, root=None) -> dict:
    """新建文件。**不覆盖已有文件** —— 除非显式 overwrite。

    ★ 为什么默认不许覆盖：
      整体覆盖一个已被下游读过的文件，diff 会大到没人看得出你改了什么。
      要改已有文件用 `edit_file`（逐字匹配，diff 只有几行）。
      Claude Code 也是这个分工：Write 管新建/全量重建，Edit 管局部修改。
      区别是我们把"全量重建已有文件"设成要显式开口，因为它对读者的代价太大。
    """
    # ★ 遮过的内容不许写回（2026-10-26 内容检测的前提）：被遮掉的文本不是原文，
    #   原样写回去等于把占位符变成文件里真正的内容 —— 文件就坏了，而且坏得很安静
    #   （下次读的时候像"这里本来就有个占位符"，没人会怀疑）。
    if _LKS.has_mask(content):
        return {"ok": False,
                "error": "内容里有被遮掉的凭据占位符，不能原样写回（会把文件写坏）",
                "why": "读文件时命中了疑似凭据，值被换成了占位符。"
                       "要写真正的内容，请人把需要的那部分给你，或者写一份不含凭据的版本。",
                "blocked_by": "leaks"}

    p = _abs(path, root)
    _pp = _protected(p, "write")
    if _pp:
        return _pp
    _xc = _cross_check(p)
    if not _xc.get("allow"):
        return _cross_block(p, _xc)
    if p.exists() and not overwrite:
        return {"ok": False,
                "error": "文件已存在：%s。write_file 不覆盖已有文件。" % path,
                "why": "整体覆盖一个下游在读的文件，diff 会大到没人看得出你改了什么 —— 那还不如不改。",
                "hint": "改已有文件请用 edit_file（逐字匹配）。确实要重建，显式传 overwrite=true。"}
    p.parent.mkdir(parents=True, exist_ok=True)
    # 覆盖已有文件时保留它原本的行尾风格；新建就用 LF
    style = "lf"
    _old = ""
    if p.exists():
        try:
            _old, style, _ = _read_normalized(p)
        except Exception:
            _old = ""
    _write_normalized(p, content, style)
    _cl = _note_claim(p, warned_about=_xc.get("warn"))
    # 覆盖式写更要知道改了什么 —— 它的 diff 通常最大，最需要人看一眼
    _d = _udiff(_old, content, str(p)) if _old else None
    _ledger(ledger)[str(p.resolve())] = {"sha": _sha_of(p), "ranges": [(0, len(content))]}
    out = {"ok": True, "written": str(p), "bytes": _bytes_in(content, style),
           "lines": content.count("\n") + (0 if content.endswith("\n") else 1),
           "eol": style, **_share_keys(_cl)}
    if _d:
        out.update({"diff": _d["text"], "diff_add": _d["add"], "diff_del": _d["del"]})
    _rs = _resign_if_allowed(p)
    if _rs:
        out["resigned"] = _rs
    return out


def _edit_file(path: str, old_string: str, new_string: str,
               replace_all: bool = False, ledger: dict | None = None,
               root=None, no_stage: bool = False,
               no_stage_why: str = "") -> dict:
    """逐字匹配替换。**只改镜像**，不碰原件。

    四道门，任意一道不过就不改：
      ① 这个文件必须有进行中的镜像（否则就是直接改原件 → 没有退路）
      ② 改之前必须读过，且读完之后文件没变
      ③ old_string 必须逐字出现（空白、缩进都算）
      ④ 必须只出现一次，否则不知道你要改哪处
    """
    p = _abs(path, root)
    # ★ 传进来的可能就是镜像名（`x.stage`）：再拼一次 `.stage` 会变成 `x.stage.stage`，
    #   永远不存在。而那时报的是"文件不存在"或"没有进行中的镜像"——
    #   两条都在**指着错的原因**，实际只有一句：路径要写**原文件名**，后缀由工具自己加。
    #   2026-10-27 实测：模型连错两次、烧掉三轮才自己猜出来。
    p = _strip_stage(p)
    _pp = _protected(p, "write")
    if _pp:
        return _pp
    _xc = _cross_check(p)
    if not _xc.get("allow"):
        return _cross_block(p, _xc)
    if not p.exists():
        return {"ok": False, "error": "文件不存在：%s。新建文件请用 write_file。" % path}

    # ★ 隔离副本里没有镜像这一层（2026-10-26）：主工作区那份原件就在隔壁，
    #   副本本身就是退路。只绕过检查是不够的 —— 后面读写的都是 stage，
    #   所以这里直接把 stage 指向原文件本身。（原来只改检查，结果读一个不存在的 .stage，
    #   子 agent 一句话都改不了，而报错看起来像"文件不存在"。）
    # ★ 同 `write_file`：遮过的内容不许当原文用（2026-10-26）。
    #   这里判的是 `new_string` —— 它是"要写进去的东西"。`old_string` 不判：
    #   它多半来自被遮过的读结果，本来就不可能匹配上，会走"找不到 old_string"那条。
    if _LKS.has_mask(new_string):
        return {"ok": False,
                "error": "要写入的内容里有被遮掉的凭据占位符，不能写（会把文件写坏）",
                "why": "这一段的原文命中了疑似凭据，被读出来时值已经换成了占位符。",
                "blocked_by": "leaks"}

    # ★ 传进来的可能就是镜像名（`x.stage`）：再拼一次 `.stage` 会变成 `x.stage.stage`，
    #   永远不存在，而报错写的是"没有进行中的镜像"—— 指着要求人先 stage，
    #   实际是"你不该带后缀"（2026-10-27 实测：模型连错两次、烧三轮才自己猜出来）。
    if str(p).endswith(".stage"):
        p = Path(str(p)[:-len(".stage")])
    stage = p if no_stage else p.with_name(p.name + ".stage")
    if not stage.exists() and not no_stage:
        return {"ok": False,
                "error": "这个文件没有进行中的镜像 —— 不能直接改原件。",
                "why": "改原件就没有退路；而且它不在任何「一组改动」里，出事时回滚粒度是乱的。",
                # ★ 提示要**写全**（2026-10-27 实测）：原来只写「swap.py stage <path>」，
                #   模型不知道用哪个工具、也不知道在 bin/ 下，先后试了 `bin/swap.py --help`
                #   和 `ls bin`，白烧三轮。工具名 + 完整路径 + 参数形状，一句说清。
                "hint": "先做镜像：`run_script`，script=`bin/swap.py`，"
                        "args=[\"stage\", \"%s\"]（一组文件可以一次给）。"
                        "改完用 args=[\"commit\", ...] 落回原件。" % path}

    key = str(p.resolve())
    st = _ledger(ledger).get(key)
    if not st:
        return {"ok": False,
                "error": "改之前必须先读：我没有你读过 %s 的记录。" % path,
                "why": "没读过就改，等于凭记忆改文件 —— 这是写类事故最常见的来源。",
                "hint": "先 read_file %s（文件大的话按 offset 分段读，但要把要改的那段读到）" % path}
    if st.get("sha") != _sha_of(p):
        # ★ 例外：镜像**刚被 commit 过**（2026-10-31 实测，一次任务里撞了 2 次）。
        #   `swap.py commit` 会把 `.stage` 覆盖到原件上 —— 而账本记的是 commit **之前**
        #   读到的 sha，于是紧接着改同一个文件必定被判「读完之后变过」，模型只能白读一遍。
        #   判据要严，不能放宽成"变了就放"：
        #     账本记的旧 sha 必须**正好等于旁边 .bak 里的内容** —— 那说明旧内容是被
        #     commit 换下来的，不是人手工改的。人改过的原件没有这个对应关系，照样拦。
        _bak = p.with_name(p.name + ".bak")
        _from_commit = False
        try:
            _from_commit = bool(_bak.exists()) and _sha_of(_bak) == st.get("sha")
        except OSError:
            _from_commit = False
        if _from_commit:
            _txt, _s, _n = _read_normalized(p)
            _ledger(ledger)[key] = {"sha": _sha_of(p), "ranges": [(0, len(_txt))]}
            st = _ledger(ledger)[key]
        else:
            return {"ok": False,
                    "error": "%s 在你读完之后变过（磁盘上和读的时候不一样了）。" % path,
                    "why": "你手里那份内容已经过期，照它去匹配很可能改到别处。",
                    "hint": "重新 read_file 一遍再改。"}

    content, style, _ = _read_normalized(stage)
    n = content.count(old_string)

    if n == 0:
        # 先看是不是只差行尾 —— 这是平台噪声，不是模型写错
        norm = lambda s: s.replace("\r\n", "\n")
        if old_string and norm(content).count(norm(old_string)) >= 1:
            return {"ok": False, "match": "eol-mismatch",
                    "error": "逐字匹配失败，但把行尾统一成 LF 之后能找到 —— 只差 CRLF/LF。",
                    "why": "多半是 Git checkout 造成的，不是你的内容错了。",
                    "hint": "把 old_string 的行尾改成和文件一致再提交一次。",
                    "closest": _closest_block(content, old_string)}
        return {"ok": False, "match": "none",
                "error": "在 %s 里找不到这段原文。" % stage.name,
                "closest": _closest_block(content, old_string),
                "hint": "上面「→」那行是文件里最接近的一段。对着它改 old_string —— 一个字都别猜。"}

    if n > 1 and not replace_all:
        return {"ok": False, "match": "multiple", "occurrences": n,
                "error": "这段原文在文件里出现了 %d 次，不知道你要改哪一处。" % n,
                "hint": "把 old_string 前后各多带一两行上下文，直到它只出现一次；"
                        "确实要全改，传 replace_all=true。"}

    idx = content.index(old_string)
    lo, hi = idx, idx + len(old_string)
    if not any(r0 <= lo and hi <= r1 for r0, r1 in st["ranges"]):
        return {"ok": False, "match": "need-read",
                "error": "要改的这段在第 %d–%d 字，**在你读过的范围之外**。" % (lo, hi),
                "why": "没看到就改，等于闭着眼动刀。",
                "hint": "read_file 带上 offset=%d 把那一段读到再改。" % max(0, lo - 500)}

    new_content = content.replace(old_string, new_string, -1 if replace_all else 1)
    _write_normalized(stage, new_content, style)
    _cl = _note_claim(p, warned_about=_xc.get("warn"))

    # ★ 改完立刻刷新「读过什么」的指纹（2026-10-30 千行工程实测）。
    #   不刷新的后果：同一个文件连改两处，第二次必被判「在你读完之后变过」——
    #   因为没有镜像的那一档（子目录工程 / job 模式）里，`stage` 就是原件，
    #   这一笔写下去 sha 就变了，而账本还停在编辑前的值。
    #   实测在一次 12 分钟的任务里，21 次工具失败有 5 次是这条，
    #   模型只能每改一处就重新 read_file 一遍，白烧上下文。
    #   镜像档里原件没动，重算出来的 sha 与原来相同 —— 对那一档无副作用。
    #   这不算「放宽」：账本记的仍是**磁盘上真实那版**的指纹，只是写的人自己不必再读一遍。
    _ledger(ledger)[key] = {"sha": _sha_of(p),
                            "ranges": [(0, len(new_content))]}

    line = content[:idx].count("\n") + 1
    # ★ 返回值里必须有"改在哪、怎么匹配上的、变了多少字节"。
    #   绝不给一个空的 ok:true —— 那正是"applied 0 of 4 edits 却报成功"的温床。
    # ★ 带上 diff（2026-10-26）。原来这一行只说"修改了 tools.py"，
    #   人要想知道改了什么，只能切到编辑器 —— 而在界面里验收这件事就断了。
    _d = _udiff(content, new_content, str(p))
    return {"ok": True, "match": "exact", "occurrences": (n if replace_all else 1),
            "edited": str(stage), "line": line, "eol": style,
            "diff": _d["text"], "diff_add": _d["add"], "diff_del": _d["del"],
            "before_bytes": _bytes_in(content, style),
            "after_bytes": _bytes_in(new_content, style),
            "note": ((no_stage_why or "改的是副本里的文件（主工作区没动）。") if no_stage
                     else "改的是镜像（%s），原件没动。下游验过满意之后，要 commit 才生效。"
                          % stage.name),
            **_share_keys(_cl)}

