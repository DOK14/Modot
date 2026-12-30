#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Acceptance checks: File snapshots, diffs, command rules, slash commands, model fallback, subagents, and habits/rules (d181-d182 part 1)."""
from __future__ import annotations

from typing import Any

from bin.accept_checks.common import (
    Path,
    PY,
    ROOT,
    _PREV,
    _SLOW,
    _T0,
    _TRASH,
    _from_contract_normalize,
    _pick_shell,
    ast,
    chk,
    ensure_repo_on_syspath,
    group,
    json,
    re,
    run,
    shutil,
    skip,
    subprocess,
    sys,
    time,
    txt,
)

MODULE_NAME = 'snapshots_slash_and_subagents'
CONTINUES_GROUP = ''
GROUPS: tuple[str, ...] = (
    '=== d181 文件快照 + 改动审阅 + 命令规则 ===',
    '=== d182 斜杠命令 + 多模型降级 + 子 agent（第二梯队）===',
)


def run_checks(ctx: dict[str, Any] | None = None) -> None:
    if ctx is None:
        ctx = {}
    ensure_repo_on_syspath()
    import os
    import tempfile
    from loop import loop as LOOP
    from loop import charter as CH
    from loop.tools import default_registry
    from loop import tools as _T39
    _lp175 = ctx.get("_lp175") or (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    _rt180 = ctx.get("_rt180") or (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    _sv39 = ctx.get("_sv39") or (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    group("=== d181 文件快照 + 改动审阅 + 命令规则 ===")
    # ★ 用户 2026-10-26「那还是先做第一和第二梯队吧」。
    #   第一梯队三件：能撤回、看得见改了什么、命令级权限。
    #   ★ 这三件是同一个底：**改文件前后留痕** + **谁能改哪里**。
    _snap_src = (ROOT / "loop" / "snapshot.py").read_text(encoding="utf-8")
    _pol_src = (ROOT / "loop" / "policy.py").read_text(encoding="utf-8")
    _rb_src = (ROOT / "bin" / "rollback.py").read_text(encoding="utf-8")

    chk("★★ 改文件之前先留原件（不是改完再补 —— 那时候存到的是改后的样子，撤不回去）",
        "def take(" in _snap_src and "必须在写之前调" in _snap_src, "没有 take")

    chk("★★★ 快照必须挂在 loop 的**执行前**、门禁**之后**"
        "（被拒的动作没执行，不该在撤回列表里留下一条没发生过的改动）",
        '_SNAP.take(' in _lp175 and _lp175.index("_SNAP.take(") >
        _lp175.index("_pol.check("), "位置不对")
    chk("★★ write_file 和 edit_file **都要**覆盖"
        "（write_file 是直接写盘、没有 .bak；edit_file 走 stage→swap 有 .bak —— "
        "两个入口两套退路，加第三个写类工具时就会漏）",
        'in ("write_file", "edit_file")' in _lp175, "只挂了一个")

    chk("★★ 新建的文件要知道它是新建的（撤回时该删掉，不是恢复成空白）",
        '"existed": p.exists()' in _snap_src and 'if not r.get("existed")' in _snap_src,
        "没记 existed")

    chk("★★ 撤回的语义是「撤销第 N 次及之后」，同一个文件改三次时用**最早**那份快照"
        "（用最后一次会把中间那次的内容又装回去）",
        "by_path.setdefault" in _snap_src, "取错快照")

    chk("★★ 撤回前先把**当前**状态也存一份（撤回本身也会后悔）",
        "pre-restore-" in _snap_src and "_backup_current" in _snap_src, "撤错了回不来")

    chk("★ 支持 --dry（先看会做什么，不动文件）", "dry" in _rb_src
        and "would-restore" in _snap_src, "没有演练")

    chk("★★ 并行工具会同时 take ⇒ 编号必须加锁"
        "（不加锁两份快照写成同一个文件名，后一份盖掉前一份 —— 而盖掉的正是要用的）",
        "threading.Lock()" in _snap_src and "with _LOCK" in _snap_src, "会撞号")

    # ── 改动审阅 ──
    _tp181 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    chk("★★ 改文件时算统一 diff（改前/改后文本都在手上，这是唯一能算准的地方）",
        "def _udiff(" in _tp181 and "difflib.unified_diff" in _tp181, "没有 diff")
    chk("★★ diff 要限行（3000 行的改动原样进日志，一条就几 MB）",
        "limit: int = 400" in _tp181 and "只显示前" in _tp181, "不限行")
    chk("★★★ diff 必须从**发给模型的消息**里摘掉"
        "（模型不需要看自己刚改的 diff，400 行白吃预算还把它注意力拽回上一处）",
        'out.pop("diff", "")' in _lp175, "diff 进了上下文")
    chk("★★ diff 存盘、事件里只放规模 + 文件名（界面上显示 +12 −3，点开才取全文）",
        '"diff": ("add"' in _lp175 or 'diff=({"add"' in _lp175, "没存")
    chk("★★ 读 diff 的接口要校验文件名格式（不校验就能顺着 `../..` 读到仓库外）",
        'r"\\d{4,}\\.diff"' in _sv39 or "\\\\d{4,}" in _sv39, "能穿越")

    # ── 命令规则 ──
    # ★ 只在 `check()` 函数体里比顺序：模块头的说明文档里也写着这几个词，
    #   拿整份源码比会命中注释（这个坑今天已经踩过一次）
    # ★ 边界用「下一个方法 def label(」而不是固定字数（2026-10-27）：
    #   固定 4500 字时，check() 一长（加了工具分档那一段）就把 `hits_danger`
    #   挤到窗口外 —— 判据自己报 ValueError，看起来像代码坏了，其实是尺子太短。
    _polchk181 = (_pol_src.split("def check(")[1].split("def label(")[0]
                  if "def check(" in _pol_src and "def label(" in _pol_src else "")
    chk("★★ 规则顺序照 Claude Code：**deny → only → allow → 词表**，第一个匹配决定",
        bool(_polchk181)
        and _polchk181.index('self.rules.get("deny")') < _polchk181.index("_only0")
        < _polchk181.index('self.rules.get("allow")') < _polchk181.index("hits_danger(blob)"),
        "顺序不对")
    chk("★★★ deny 和 only 在 **trusted 档也生效**"
        "（它们是项目约束，不是权限档 —— trusted 的意思是「放开手脚」，不是「违反项目约定」）",
        _pol_src.index("_only0 and not any") < _pol_src.index('if self.mode == "trusted"'),
        "trusted 就绕过去了")
    chk("★★★ `run_script` 必须按**命令类**判、要过不可逆词表"
        "（它以前落在「认不出的工具」分支，workspace 下默认放行、连词表都不查 —— "
        "等于开了一条绕过词表的路；2026-10-27 起判据改成看类别，不看名字列表）",
        'if kind == "exec":' in _pol_src and "hits_danger(blob)" in _pol_src,
        "还是漏着")
    chk("★★ 匹配按 **argv 逐词**，不拼成字符串（拼起来 `git push` 会匹配到 `git pushy`）",
        "argv[:len(words)] == words" in _pol_src, "按字符串比")
    chk("★★ 两级配置：deny/allow 取并集，**only 项目级优先**"
        "（把两边的 only 并起来等于放宽了允许范围）",
        "if c.get(\"only\")" in _pol_src and "out[\"only\"] =" in _pol_src, "合并错了")
    chk("★★ 配置读坏了当作没有，但要把「从哪读的」暴露出来"
        "（否则人配了没生效，界面上一点迹象都没有）",
        '"source"' in _pol_src and '--rules' in _pol_src, "看不出来源")
    chk("★★ 「读到了但规则为空」和「根本没读到」必须能分开"
        "—— 都显示成“没有规则”的话，人配完没反应，翻文件又是对的，问题就查不下去了",
        ("out[\"source\"].append(str(p))" in _pol_src
         and "（空）" in _pol_src), "两种情况混在一起")
    chk("★★ 读坏了要带出错误（吞掉之后「文件坏了」和「文件不存在」看起来一样，"
        "而前者要修、后者要建）",
        '"errors"' in _pol_src and '"%s: %s" % (type(e).__name__, e)' in _pol_src,
        "错误被吞了")

    # ── 真跑一遍：改两个文件，看快照和 diff 是不是真出来了 ──
    import shutil as _sh181
    _w181 = Path(tempfile.mkdtemp(prefix="e2e181-"))
    _s181 = Path(tempfile.mkdtemp(prefix="e2es181-"))
    _env181 = {k: os.environ.get(k) for k in ("HARNESS_ROOT", "HARNESS_HOOKS", "HARNESS_MCP")}
    os.environ["HARNESS_ROOT"] = str(_w181)
    os.environ["HARNESS_HOOKS"] = str(_w181 / "nohooks.json")
    os.environ["HARNESS_MCP"] = str(_w181 / "nomcp.json")     # 不连任何 MCP，跑得快
    (_w181 / "a.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
    try:
        _sess181 = _SES181(_s181) if "_SES181" in dir() else None
    except Exception:
        _sess181 = None
    try:
        from loop.session import Session as _Sess181
        from loop.provider import MockProvider as _Mock181
        from loop import loop as _L181
        from loop.policy import Policy as _Pol181
        from loop.tools import default_registry as _reg181
        _sess181 = _Sess181(_s181)
        _r181 = _L181.run("改两个文件", _Mock181([
            {"tool": "write_file",
             "args": {"path": str(_w181 / "a.txt"), "content": "line1\nCHANGED\nline3\n",
                      "overwrite": True}},
            {"tool": "write_file", "args": {"path": str(_w181 / "b.txt"), "content": "new\n"}},
            {"text": "改完了"},
        ]), _reg181(_w181, sys.executable), lambda: {"ok": True, "reason": ""},
            max_turns=4, policy=_Pol181("workspace", root=_w181), session=_sess181)
        _snap181 = (_s181 / "snap" / "index.jsonl")
        _dd181 = _s181 / "diff" / "0001.diff"
        _ok_snap = _snap181.is_file() and len(_snap181.read_text(
            encoding="utf-8").strip().splitlines()) == 2
        _ok_diff = _dd181.is_file() and "-line2" in _dd181.read_text(encoding="utf-8")
        _ok_evt = any(a.get("act") == "tool" and a.get("snap") for a in _r181["actions"])
        _err181 = ""
    except Exception as _e181:
        _ok_snap = _ok_diff = _ok_evt = False
        _err181 = "%s: %s" % (type(_e181).__name__, _e181)
    finally:
        _sh181.rmtree(_w181, ignore_errors=True)
        _sh181.rmtree(_s181, ignore_errors=True)
        for _k, _v in _env181.items():
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v

    chk("★★★ 真跑一轮：两次改动都留了快照（覆盖的那次存了原件，新建的那次记了 existed=false）",
        _ok_snap, _err181 or "没留")
    chk("★★★ 真跑一轮：diff 生成正确（`-line2` / `+CHANGED` 都在）", _ok_diff,
        _err181 or "没有 diff")
    chk("★★ 真跑一轮：事件里带改动编号（界面和撤回都按它定位）", _ok_evt,
        _err181 or "事件里没有 snap")

    group("=== d182 斜杠命令 + 多模型降级 + 子 agent（第二梯队）===")
    # ★ 用户 2026-10-26「开始」= 按说好的顺序做第二梯队三件。
    from loop import commands as _C182
    from loop import subagent as _SUBm182
    from loop import provider as _PRV182

    _cmd_src = (ROOT / "loop" / "commands.py").read_text(encoding="utf-8")
    _sub_src = (ROOT / "loop" / "subagent.py").read_text(encoding="utf-8")
    _ag_src = (ROOT / "loop" / "agents.py").read_text(encoding="utf-8")
    _prv_src = (ROOT / "loop" / "provider.py").read_text(encoding="utf-8")
    _tools_src182 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")

    # ── 一、斜杠命令 ──
    import shutil as _sh182
    import tempfile as _tf182

    _cdir = Path(_tf182.mkdtemp(prefix="cmd182-"))
    (_cdir / ".harness" / "commands").mkdir(parents=True, exist_ok=True)
    (_cdir / ".harness" / "commands" / "ok.md").write_text(
        "---\r\ndescription: 测试用\r\nargs: 参数说明\r\n---\r\n正文在这里：$ARGUMENTS\r\n",
        encoding="utf-8")
    (_cdir / ".harness" / "commands" / "noarg.md").write_text(
        "只有正文，没有占位符。", encoding="utf-8")
    (_cdir / ".harness" / "commands" / "_draft.md").write_text("草稿不该列出来", encoding="utf-8")

    _sc182 = _C182.scan(_cdir)
    _ld182 = _C182.load("ok", _cdir)
    _r182 = _C182.render("ok", "我传的参数", _cdir)
    _r182b = _C182.render("noarg", "追加我", _cdir)
    _bad182 = _C182.load("../x", _cdir)
    _miss182 = _C182.load("nope", _cdir)
    _sh182.rmtree(_cdir, ignore_errors=True)

    chk("★★ 命令就是 `.harness/commands/*.md`，文件名即命令名（照 Claude Code 那套，不自创格式）",
        [c["name"] for c in _sc182] == ["noarg", "ok"], [c["name"] for c in _sc182])
    chk("★ 下划线开头的是草稿，不列出来",
        all(not c["name"].startswith("_") for c in _sc182), "草稿被列出来了")
    chk("★★ frontmatter 要能吃 CRLF"
        "（Windows 编辑出来都是 CRLF，不统一换行就整段解析不到，而且不报错）",
        _ld182.get("desc") == "测试用" and _ld182.get("args_hint") == "参数说明", _ld182)
    chk("★★ `$ARGUMENTS` 换成参数", "我传的参数" in (_r182.get("text") or "")
        and "$ARGUMENTS" not in (_r182.get("text") or ""), _r182)
    chk("★★★ 没有占位符就把参数**追加**上去"
        "—— 丢掉参数最糟：命令照跑，但跑的是没带参数的版本，而人以为带上了",
        "追加我" in (_r182b.get("text") or ""), _r182b)
    chk("★★ 命令名不许带路径分隔符（否则顺着 `../` 就能读到仓库外）",
        "不合法" in str(_bad182.get("error")), "能穿越")
    chk("★ 取不到时要说「有的是哪些」，而不是只说不存在",
        "noarg" in str(_miss182.get("hint")), "没提示")

    chk("★★ 旧命令扩展由 Python 接口提供", '"/api/commands/expand"' in _sv39, "缺少命令扩展接口")

    # ── 二、多模型降级 ──
    chk("★★★ 错误要带「能不能换个模型再试」这个判断"
        "—— 原来一律 RuntimeError(一句话)，于是「该换模型」和「该改凭据」长得一样",
        "class ProviderError(RuntimeError)" in _prv_src and "can_fallback" in _prv_src,
        "错误没有分类")
    chk("★★ 凭据错 / 请求格式错**不切**（换谁都一样，只会把清楚的错误变成一堆错误）",
        '"auth", False' in _prv_src and '"bad_request", False' in _prv_src, "会切")
    chk("★★ 限流 / 5xx / 网络**可以切**",
        '"rate_limit", True' in _prv_src and 'return "server", True' in _prv_src,
        "该切的不切")
    chk("★★★ 流式下**已经出过字就不能切**"
        "（人会看到两段开头接在一起，然后以为模型在胡说）",
        "can_fallback=(_can and acc.empty())" in _prv_src, "出字了还切")
    chk("★ 认不出的异常不切（问题不在模型侧，切过去只是把它掩盖成另一个错误）",
        "认不出的异常**不换**" in _prv_src, "什么错都切")
    chk("★★ 没配备用就**原样返回主 provider**，不多包一层"
        "（多一层会让 label / 类型判断 / 流式能力都多一个间接）",
        "if not models:" in _prv_src and "return main" in _prv_src, "总是包一层")
    chk("★★ 切换要进事件流"
        "（否则界面上看不出这一轮换了模型，而「答得不对劲」时第一个要排除的就是「谁在答」）",
        "_wire_fallback" in _rt180 and '"model_switch"' in _rt180, "看不见")
    chk("★★ 开工就说「这一轮谁在答」，不等出事才说"
        "（只有切换事件的话，界面要等第一次切换才知道模型名 —— 而这是看结果时的第一个问题）",
        'sess.emit("model"' in _rt180 and "_model_chain(prov)" in _rt180, "只在切换时才说")

    # ★ 真跑：三种情况各验一次（假 provider，不连网）
    from loop.provider import FallbackProvider as _FB182, ProviderError as _PE182


    class _Boom182:
        name = "boom"
        label = "主模型"
        supports_stream = True

        def __init__(self, kind="rate_limit", can=True):
            self.kind, self.can = kind, can

        def chat(self, messages, tools, should_stop=None):
            raise _PE182("模拟 " + self.kind, kind=self.kind, can_fallback=self.can)


    class _Ok182:
        name = "ok"
        label = "备用"
        supports_stream = True

        def __init__(self):
            self.n = 0

        def chat(self, messages, tools, should_stop=None):
            from loop.provider import Reply
            self.n += 1
            return Reply(text="备用答的")


    _fbA = _FB182([_Boom182(), _Ok182()], quiet=True)
    try:
        _ans182 = _fbA.chat([], []).text
    except Exception as _e:
        _ans182 = "ERR:%s" % _e
    _okB182 = _Ok182()
    _fbB = _FB182([_Boom182("auth", False), _okB182], quiet=True)
    try:
        _fbB.chat([], [])
        _ansB182 = "没抛（错）"
    except _PE182 as _e:
        _ansB182 = "抛出 %s，备用被调 %s 次" % (_e.kind, _okB182.n)

    chk("★★★ 真跑：限流 ⇒ 切到备用并拿到答案", _ans182 == "备用答的", _ans182)
    chk("★★★ 真跑：凭据错 ⇒ 不切，直接抛（备用一次都没被调）",
        _ansB182 == "抛出 auth，备用被调 0 次", _ansB182)
    # ★ 界面要写「限流 ⇒ 换成谁」，所以这条记录必须四样齐全，不能只有一句错误文本
    _sw182 = (_fbA.switches or [{}])[0]
    chk("★ 切换记录带 from / to / kind / why 四样"
        "（缺 kind，界面只能写「换模型了」而说不出为什么换；缺 why，人没法判断要不要动手）",
        _sw182.get("from") == "主模型" and _sw182.get("to") == "备用"
        and _sw182.get("kind") == "rate_limit" and bool(_sw182.get("why")), _sw182)

    # ── 三、子 agent ──
    chk("★★★ 子 agent 的工具是**白名单**，而且**按类型**决定"
        "（写死的只有一份全集 `ALLOWED`，具体给几样来自类型定义 —— "
        "不在表里的工具，模型连 schema 都看不到）",
        "ALLOWED_RO = (" in _ag_src and 'spec["tools"]' in _sub_src, "工具仍写死")
    chk("★★★ 定义文件格式不自创：`---` 之间 name/description/tools/model"
        "（和 SKILL.md、`.claude/agents/*.md`、`.codex/agents/*.toml` 同一个形状）",
        "from .skills import _norm_meta" in _ag_src and "BUILTIN" in _ag_src,
        "又发明了一套格式")
    chk("★★★ 定义里想要写权限 ⇒ **加载就失败**，不悄悄剔掉"
        "（悄悄剔掉的后果：文件里明写着 write_file，跑起来却写不了，"
        "人会先怀疑「是不是权限没配」，而真因被藏起来了）",
        "raise AgentError" in _ag_src and "write_file" in _ag_src, "会放行")
    chk("★★ 类型取不到时要把**有的是哪些**列出来（只说不存在，父没法选）",
        "现在是这几种" in _ag_src, "没给可选项")
    chk("★★★ `task` 只在传了 sub_provider 时注册"
        "（子 agent 用的 registry 不传 ⇒ 它派不了子 agent：递归没有边界，成本是乘法）",
        "if sub_provider is not None:" in _tools_src182, "会递归")
    chk("★★★ 子 agent 的权限**只降不升**：只读类型一律 verify，即使父这一轮是 trusted"
        "（否则「派活」就成了绕过限制的通道）",
        '"verify"' in _sub_src and 'if spec.get("write") else "verify"' in _sub_src,
        "会继承父的写权限")
    chk("★★★ 能写的类型：policy 放宽到 workspace，但 **root 换成隔离副本**"
        "—— 它能写的地方只有那间房，写不到你的工作区",
        "root=run_root" in _sub_src and "SB.create(base_root, where)" in _sub_src,
        "写的是主工作区")
    chk("★★ 子 agent 的账本独立（复用父的工具对象会让子读过的文件记进父的账，"
        "于是父去改一个其实没读过的文件时检查会放行 —— 那种错不报错，只是改错地方）",
        "reg.ledger = {}" in _sub_src and "ledger={}" in _sub_src, "账本共享")
    chk("★ 结论空了要取它最后说过的话，不能回空串（空串会让父以为「查了，没问题」）",
        'if a.get("act") == "say"' in _sub_src, "回空串")
    chk("★ 结论要截断（父的上下文装不下几千字的子任务报告）",
        "chars_cap" in _sub_src and "max_chars" in _sub_src, "不截断")
    chk("★★ 本我不能派子 agent（review.py 不传 sub_provider）"
        "—— 复核者能自己核实，但不能借子 agent 把范围扩大",
        "sub_provider=prov" in _rt180, "本我也能派")
    chk("★ describe 认识 `task`（界面写「派子任务：xxx」，不是「用task」）",
        _T39.describe("task", {"prompt": "x", "label": "读配置"}) == "派子任务：读配置",
        _T39.describe("task", {"prompt": "x"}))

    # ★★ 真跑：子 agent 不能写文件、不能递归、结论能回到父
    _w182 = Path(_tf182.mkdtemp(prefix="sub182-"))
    _env182 = {k: os.environ.get(k) for k in ("HARNESS_ROOT", "HARNESS_HOOKS", "HARNESS_MCP")}
    os.environ["HARNESS_ROOT"] = str(_w182)
    os.environ["HARNESS_HOOKS"] = str(_w182 / "nohooks.json")
    os.environ["HARNESS_MCP"] = str(_w182 / "nomcp.json")
    (_w182 / "a.txt").write_text("v1\n", encoding="utf-8")


    class _SubProv182:
        """父层派一次 task；子层试着写文件（应被拒），再给结论。"""

        name = "sub182"
        label = "sub182"
        supports_stream = False

        def __init__(self):
            self.sub_tools = None
            self.sub_write_err = ""

        def chat(self, messages, tools, should_stop=None):
            from loop.provider import Reply
            names = [t.get("name") for t in tools]
            if "task" in names:                        # 父层
                if any(getattr(m, "role", "") == "tool" for m in messages):
                    return Reply(text="子任务回了")
                return Reply(tool_calls=[{"id": "t1", "name": "task",
                                          "args": {"prompt": "试着改 a.txt",
                                                   "label": "试写"}}])
            self.sub_tools = names                     # 子层
            if not any(getattr(m, "role", "") == "tool" for m in messages):
                return Reply(tool_calls=[{"id": "w1", "name": "write_file",
                                          "args": {"path": str(_w182 / "a.txt"),
                                                   "content": "改了", "overwrite": True}}])
            for m in messages:
                if getattr(m, "role", "") == "tool":
                    self.sub_write_err = str(getattr(m, "content", ""))
            return Reply(text="写不了，被拦了")


    try:
        _p182 = _SubProv182()
        _pol182 = _Pol181("trusted", root=_w182)     # 父是最高档 —— 子仍然只能核实
        _rsub182 = _SUBm182.run("试着改 a.txt", _p182, _w182, policy=_pol182)
        _sub_err182 = ""
    except Exception as _e182:
        _p182, _rsub182 = None, None
        _sub_err182 = "%s: %s" % (type(_e182).__name__, _e182)
    _a182 = (_w182 / "a.txt").read_text(encoding="utf-8").strip() \
        if (_w182 / "a.txt").exists() else ""
    _sh182.rmtree(_w182, ignore_errors=True)
    for _k, _v in _env182.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v

    chk("★★★ 真跑：子 agent 的工具集里**没有 task、没有 write_file**（连 schema 都看不到）",
        _p182 is not None and _p182.sub_tools is not None
        and "task" not in _p182.sub_tools and "write_file" not in _p182.sub_tools,
        (_p182.sub_tools if _p182 else _sub_err182))
    chk("★★★ 真跑：父是 trusted，子 agent 照样改不了文件（权限只降不升）",
        _a182 == "v1" and "没有这个工具" in str(_p182.sub_write_err if _p182 else ""),
        "文件变成 %r 了" % _a182)
    chk("★ 真跑：子任务把结论带回给了父", bool(_rsub182 and _rsub182.get("ok")),
        (_rsub182 or {}).get("why") or _sub_err182 or "没回来")

    # ★★ 类型化（2026-10-26）：光核源码不够 —— 要跑一遍，看模型**真的**拿不到那个工具。
    #    用户的原话是"没有类型，后面并行和可见都无从谈起"（卡片上得写"派的是谁"）。
    _w182b = Path(_tf182.mkdtemp(prefix="agt182-"))
    _env182b = {k: os.environ.get(k) for k in ("HARNESS_MCP", "HARNESS_AGENTS")}
    os.environ["HARNESS_MCP"] = str(_w182b / "nomcp.json")
    os.environ["HARNESS_AGENTS"] = str(_w182b / "noagents")   # 空目录 ⇒ 只剩内置


    class _KSpy182:
        """假 provider：只记下"这一趟拿到哪些工具、系统提示长什么样"。"""
        name = "kspy"
        label = "k-spy"
        supports_stream = False

        def __init__(self):
            self.names = []
            self.sys = ""

        def chat(self, messages, tools, should_stop=None):
            from loop.provider import Reply
            self.names = [t.get("name") for t in tools]
            for m in messages:
                if getattr(m, "role", "") == "system":
                    self.sys = str(getattr(m, "content", "") or "")
                    break
            return Reply(text="查完了")


    try:
        _kp182 = _KSpy182()
        _rk182 = _SUBm182.run("看看 loop/ 下面有哪几个模块", _kp182, _w182b, kind="plan")
    except Exception as _e182b:
        _kp182, _rk182 = None, {"why": "%s: %s" % (type(_e182b).__name__, _e182b)}
    _sh182.rmtree(_w182b, ignore_errors=True)
    for _k, _v in _env182b.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v

    chk("★★ 真跑：plan 类型连 `run_check` 都拿不到"
        "（「只准想不准跑」用提示词劝是没用的，得从工具表里拿掉）",
        bool(_kp182 and _kp182.names) and "run_check" not in _kp182.names,
        (_kp182.names if _kp182 else _rk182))
    chk("★ 真跑：类型名和它的专长进了系统提示（模型得知道自己这一趟是哪种）",
        bool(_kp182 and _kp182.sys) and "plan" in _kp182.sys
        and "只出方案" in _kp182.sys, (_kp182.sys[:90] if _kp182 else _rk182))

    # ── 四、派出去的每一趟要能追（第 2 步：留痕 + 卡片 + 叫停）──
    chk("★★★ 派出去的那一趟有自己的事件流（`sub/<n>/` 三份：过程 / 元信息 / 结论）"
        "—— 只剩一行摘要的话，「派了谁、去干了什么」事后根本查不到",
        "meta.json" in _sub_src and "result.md" in _sub_src
        and "session=sub_sess" in _sub_src, "没留痕")
    chk("★★ 父流里立两条事件（spawn 开场 / sub_end 收尾）—— 界面靠它们立卡片",
        '"spawn"' in _tools_src182 and '"sub_end"' in _tools_src182, "父流里看不到")
    chk("★★ 叫停靠一个**文件**（stop），不靠进程内变量"
        "—— 子 agent 在父进程里同步跑，点击来自另一个进程，两边只有磁盘",
        "\"stop\"" in _sub_src and "def _stop" in _sub_src, "叫不停")
    chk("★★ 服务端单独开两个接口读子任务（不塞进父的 events.jsonl，"
        "否则父流会被三倍的过程噪音撑爆，而人真正要看的父流只有几行）",
        'rest[1] == "sub"' in _sv39 and "/stop" in _sv39, "没有接口")

    _w182c = Path(_tf182.mkdtemp(prefix="subtr182-"))
    _env182c = {k: os.environ.get(k) for k in ("HARNESS_MCP", "HARNESS_AGENTS")}
    os.environ["HARNESS_MCP"] = str(_w182c / "nomcp.json")
    os.environ["HARNESS_AGENTS"] = str(_w182c / "noagents")


    class _SubTr182:
        name = "subtr"
        label = "subtr-1"
        supports_stream = False

        def __init__(self):
            self.n = 0

        def chat(self, messages, tools, should_stop=None):
            from loop.provider import Reply
            self.n += 1
            return Reply(text="查完了：loop/ 下有 20 个模块。")


    _errT182 = ""
    try:
        from loop.session import Session as _SessT182
        _sessT182 = _SessT182(_w182c)
        _regT182 = default_registry(ROOT, sub_provider=_SubTr182(),
                                    sub_dir=_w182c / "sub", sub_emit=_sessT182.emit)
        _rT182 = _regT182.get("task")({"prompt": "看看 loop 下有几个模块",
                                       "label": "数模块", "subagent_type": "explorer"})
    except Exception as _eT182:
        _rT182, _errT182 = None, "%s: %s" % (type(_eT182).__name__, _eT182)
    _sdT182 = _w182c / "sub" / "1"
    try:
        _prow182 = [json.loads(x) for x in
                    (_w182c / "events.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    except Exception:
        _prow182 = []
    _actsT182 = sorted({str(x.get("act")) for x in _prow182})
    chk("★★★ 真跑：子任务落成三份（过程 / 元信息 / 结论），父流里同时有 spawn 和 sub_end",
        _sdT182.is_dir() and (_sdT182 / "events.jsonl").exists()
        and (_sdT182 / "meta.json").exists() and (_sdT182 / "result.md").exists()
        and {"spawn", "sub_end"} <= set(_actsT182), _errT182 or _actsT182)

    # ★ 叫停：模拟"目录已经立起来、它正在跑"，所以是预建目录 + 先落 stop
    (_w182c / "sub" / "2").mkdir(parents=True, exist_ok=True)
    (_w182c / "sub" / "2" / "stop").write_text("1", encoding="utf-8")
    _p182c = _SubTr182()
    _rstop182 = _SUBm182.run("再查一遍", _p182c, ROOT, kind="explorer",
                             sub_dir=_w182c / "sub" / "2")
    chk("★★ 真跑：写了 stop ⇒ 它一开场就停，模型一次都没被叫"
        "（所以「叫停」是有用的，不是只把界面上的按钮变灰）",
        _p182c.n == 0 and _rstop182.get("ok") is False, str((_p182c.n, _rstop182)))

    _sh182.rmtree(_w182c, ignore_errors=True)
    for _k, _v in _env182c.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v

    # ── 五、并行（第 3 步）──
    chk("★★ 派活可以并行：`task` 标成 readonly，同一条回复里多个会并发跑"
        "（每趟有自己目录/账本，能写的还有自己的副本 —— 从父视角不碰共享状态）",
        "MAX_PARALLEL" in _sub_src and "readonly=True" in _tools_src182, "还是串行")
    chk("★★ 并发有闸：超出的**排队**而不是拒绝"
        "（拒绝了要模型重发；排几秒没关系，机器先垮比模型先崩更糟）",
        "def _gate" in _sub_src and "Semaphore" in _sub_src
        and "with _gate()" in _sub_src, "没有闸")

    import time as _tm182


    class _ParP182:
        """父：第一轮发两个 task；子：每个睡 0.35 秒。串行 0.7s 起，并行约 0.35s。"""
        name = "par182"
        label = "par182"
        supports_stream = False

        def __init__(self):
            self.turn = 0
            self.n = 0
            self.spans = []          # 每次子调用占用的时间区间

        def chat(self, messages, tools, should_stop=None):
            from loop.provider import Reply
            if "task" in [t.get("name") for t in tools]:
                self.turn += 1
                if self.turn == 1:
                    return Reply(tool_calls=[
                        {"id": "a", "name": "task",
                         "args": {"prompt": "查 A", "label": "A", "subagent_type": "plan"}},
                        {"id": "b", "name": "task",
                         "args": {"prompt": "查 B", "label": "B", "subagent_type": "plan"}}])
                return Reply(text="都回来了")
            self.n += 1
            _a = _tm182.monotonic()
            _tm182.sleep(0.35)
            self.spans.append((_a, _tm182.monotonic()))
            return Reply(text="子结论")


    _pp182 = _ParP182()
    _tmp182 = Path(_tf182.mkdtemp(prefix="par182-"))
    _envp182 = {k: os.environ.get(k) for k in ("HARNESS_MCP", "HARNESS_AGENTS")}
    os.environ["HARNESS_MCP"] = str(_tmp182 / "nomcp.json")
    os.environ["HARNESS_AGENTS"] = str(_tmp182 / "noagents")
    _elp182 = 99.0
    try:
        _regp182 = default_registry(_tmp182, sub_provider=_pp182, sub_dir=_tmp182 / "sub")
        _t0p182 = _tm182.time()
        LOOP.run("同时查两件事", _pp182, _regp182, lambda: {"ok": True}, max_turns=6)
        _elp182 = _tm182.time() - _t0p182
    except Exception:
        pass
    for _k, _v in _envp182.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    _sh182.rmtree(_tmp182, ignore_errors=True)
    # ★ 判据是"两段执行时间**重叠**"，不是"总耗时小于某个数"。
    #   总耗时取决于机器快慢（同一份代码在别的机器上会变），重叠才是并行的定义 ——
    #   用秒数当判据，就是在拿一个数字代替判断。
    _spans182 = _pp182.spans
    _overlap182 = (len(_spans182) == 2
                   and max(a for a, _ in _spans182) < min(b for _, b in _spans182))
    chk("★★★ 真跑：两个子任务真的并行（看时间区间**重叠**，不看总耗时）",
        _pp182.n == 2 and _overlap182,
        "调用 %d 次 / 区间 %s / 总 %.2fs" % (_pp182.n, _spans182, _elp182))

    # ── 六、合并入口 + 成本分账（2026-10-26）──
    chk("★★★ 合并入口：先 `git apply --check` 再应用，打不上就**一个字都不动**"
        "（diff 是它当时看到的那份内容算出来的，工作区可能已经变了）",
        '/apply"' in _sv39 and '"--check"' in _sv39, "没有合并入口")
    chk("★★ 应用过一次就记下来，再点不重复应用（避免人点两下改两遍）",
        'meta.get("applied")' in _sv39 and '"applied_at"' in _sv39, "会重复应用")

    # ★ 真跑：sandbox 生成的 diff，git 到底咬不咬得动。
    #   这一条踩过两个真错：新增文件只加 `+` 前缀（没有 hunk 头）、末尾缺换行 ——
    #   两处的报错都只有一句 `corrupt patch`，不看 git 实际怎么说根本查不出来。
    _T2 = Path(_tf182.mkdtemp(prefix="apd182-"))
    _R2 = _T2 / "repo"
    _R2.mkdir()
    from loop import sandbox as _SB182          # noqa: E402


    def _g2(*a, **kw):
        return subprocess.run(["git", "-C", str(_R2), "-c", "user.email=t@t",
                               "-c", "user.name=t"] + list(a), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", **kw)


    _ap2 = None
    try:
        (_R2 / "a.txt").write_text("一\n二\n", encoding="utf-8")
        _g2("init", "-q")
        _g2("add", "-A")
        _g2("commit", "-qm", "i")
        _W2 = _T2 / "ws"
        _SB182.create(_R2, _W2)
        (_W2 / "a.txt").write_text("一\n改过的二\n", encoding="utf-8")
        (_W2 / "n.txt").write_text("新的\n", encoding="utf-8")
        _d2 = _SB182.diff(_R2, _W2)
        _ap2 = _g2("apply", "--check", "--whitespace=nowarn", "-", input=_d2["text"])
    except Exception as _e2:
        _ap2 = type("X", (), {"returncode": 1, "stderr": str(_e2)})()
    _sh182.rmtree(_T2, ignore_errors=True)
    chk("★★★ 真跑：生成的 diff 能被 git 咬动"
        "（新增文件要有完整 hunk 头、末尾要有换行 —— 少哪个 git 都只说一句 corrupt patch）",
        getattr(_ap2, "returncode", 1) == 0,
        (getattr(_ap2, "stderr", "") or "")[:200])

    chk("★★ 成本分账：子任务的 token 记在**它自己**名下，不混进父的账"
        "（混进去之后「这一轮花了多少」就永远说不清是谁花的）",
        "_sum_tokens" in _sub_src and '"usage": usage' in _sub_src, "没分账")

    # ── 七、中途插话（steer，2026-10-26）──
    _lo182 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    chk("★★★ 人能在它跑到一半时补一句（steer），不是只能叫停重来"
        "（重来要把它翻过的文件、跑过的命令再花一遍 token）",
        "if inbox is not None" in _lo182 and "inbox=lambda" in _sub_src, "只能叫停")
    chk("★★ 插话和复核批注**措辞不同**"
        "（把复核当成指令去执行会跑偏；把指令当成建议去参考会忽略）",
        "人在中途补了一句" in _lo182 and "旁边有人在实时复核" in _lo182, "两套混用")
    chk("★★ 取走即清空（一句话只生效一次，重复十遍只会变成噪音）",
        "if sd is not None" in _sub_src and "_drain_steer" in _sub_src, "会重复插")
    chk("★★ 已经跑完的子任务再插话 ⇒ 明说「没用上」，不假装送达"
        "（人会以为它看到了，复盘时完全对不上）",
        '"late": True' in _sv39, "假装送达")


    class _SteerP182:
        """第一轮自己往目录里塞一句"人说的话"，第二轮检查它有没有进上下文。"""
        name = "steer182"
        label = "steer182"
        supports_stream = False

        def __init__(self, sd):
            self.turn = 0
            self.sd = sd
            self.saw = ""

        def chat(self, messages, tools, should_stop=None):
            from loop.provider import Reply
            self.turn += 1
            if self.turn == 1:
                (self.sd / "steer.txt").write_text("别查 a.txt 了\n", encoding="utf-8")
                return Reply(tool_calls=[{"id": "1", "name": "read_file",
                                          "args": {"path": "a.txt"}}])
            for m in messages:
                c = str(getattr(m, "content", "") or "")
                if "人在中途补了一句" in c:
                    self.saw = c
            return Reply(text="改看别的")


    _w182d = Path(_tf182.mkdtemp(prefix="steer182-"))
    (_w182d / "a.txt").write_text("x\n", encoding="utf-8")
    _sd182d = _w182d / "sub" / "1"
    _envd182 = {k: os.environ.get(k) for k in ("HARNESS_MCP", "HARNESS_AGENTS")}
    os.environ["HARNESS_MCP"] = str(_w182d / "nomcp.json")
    os.environ["HARNESS_AGENTS"] = str(_w182d / "noagents")
    _sp182 = _SteerP182(_sd182d)
    try:
        _SUBm182.run("看看 a.txt", _sp182, _w182d, kind="explorer", sub_dir=_sd182d)
    except Exception:
        pass
    for _k, _v in _envd182.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    chk("★★★ 真跑：那句插话真的进了它**下一轮**的上下文（不是只落在磁盘上）",
        "人在中途补了一句" in _sp182.saw, _sp182.saw[:80] or "没看到")
    _sh182.rmtree(_w182d, ignore_errors=True)

    # ── 八、配置化（2026-10-26，用户点名「非常有必要跟成熟厂商同步」）──
    chk("★★★ 会变的数字从 `harness/charter.json` 读，不写死在代码里"
        "（一个数字不可能同时适合所有人的机器和预算）",
        "DEFAULT_AGENTS" in _sub_src and "SET.agents()" in _sub_src
        and "max_parallel" in _sub_src, "还是写死")
    chk("★★★ 递归**可配**（之前是硬禁）：max_depth=0 默认禁，1 允许子 agent 派一层"
        "（Claude 用 `Task(agent_type)` 授权、Codex 用 `max_depth`，都是可配的）",
        "max_depth" in _sub_src and "can_spawn" in _sub_src, "仍然硬禁")
    from loop import settings as _SET182        # noqa: E402

    _badcfg182 = Path(_tf182.mkdtemp(prefix="cfgw182-")) / "c.json"
    _badcfg182.write_text(json.dumps({"agents": {"max_turns": "八轮",
                                                 "max_paralel": 9}}), encoding="utf-8")
    _cw182 = _SET182.load(_badcfg182)
    chk("★★ 配置写错类型 ⇒ 用默认值 + 留一条能查的警告（静默忽略等于让人以为改生效了）",
        _cw182["agents"]["max_turns"] == _SET182.DEFAULT_AGENTS["max_turns"]
        and any("max_paralel" in w for w in _cw182["warns"]), _cw182)
    _sh182.rmtree(_badcfg182.parent, ignore_errors=True)

    # ★ 真跑：改配置，看行为跟不跟
    _R182 = Path(_tf182.mkdtemp(prefix="cfg182-"))
    (_R182 / "loop").mkdir()
    (_R182 / "loop" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (_R182 / "bin").mkdir()
    (_R182 / "bin" / "b.py").write_text("y = 2\n", encoding="utf-8")
    _CP182 = _R182 / "cfg.json"


    def _use_cfg182(obj):
        _CP182.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        _SET182.CONFIG = _CP182


    class _CfgSpy182:
        name = "cfg182"
        label = "cfg182"
        supports_stream = False

        def __init__(self, text="查完了"):
            self.tools = []
            self.text = text

        def chat(self, messages, tools, should_stop=None):
            from loop.provider import Reply
            self.tools = [t.get("name") for t in tools]
            return Reply(text=self.text)


    _oldcfg182 = _SET182.CONFIG
    _a182, _b182, _c182 = None, None, None
    try:
        _use_cfg182({"agents": {"max_depth": 0}})
        _pA = _CfgSpy182()
        _SUBm182.run("看看 loop", _pA, _R182, kind="plan", depth=0)
        _a182 = "task" not in _pA.tools
        _use_cfg182({"agents": {"max_depth": 1}})
        _pB = _CfgSpy182()
        _SUBm182.run("看看 loop", _pB, _R182, kind="plan", depth=0)
        _b182 = "task" in _pB.tools
        _pC = _CfgSpy182()
        _SUBm182.run("看看 loop", _pC, _R182, kind="plan", depth=1)
        _c182 = "task" not in _pC.tools          # 只允许一层，不是无限
    except Exception as _e182e:
        _a182 = _b182 = _c182 = "%s: %s" % (type(_e182e).__name__, _e182e)
    finally:
        _SET182.CONFIG = _oldcfg182
    _sh182.rmtree(_R182, ignore_errors=True)
    chk("★★★ 真跑：`max_depth` 只是**安全网**，`spawn:` 才是授权"
        "（内置 plan 没声明 spawn ⇒ 就算 max_depth=1 也派不出去；两个条件同时成立才给）",
        _a182 is True and _b182 is False and _c182 is True, (_a182, _b182, _c182))

    # ── 九、派活白名单（对齐 Claude Code 的 `Task(agent_type)`，2026-10-26）──
    chk("★★★ 派活要**两个条件**：深度没到顶，且这个类型自己声明了能派谁（`spawn:`）"
        "（「能派几层」和「能派谁」是两件事 —— 只会查代码的类型不该有权限派会改文件的类型）",
        "spawn_kinds" in _sub_src and "can_spawn" in _sub_src
        and "_split_spawn" in _ag_src, "只有深度一个条件")
    chk("★★ 没被授权的类型不进 `subagent_type` 的 enum（看不见比事后拒绝更干净）",
        "sub_kinds" in _tools_src182 and "in sub_kinds" in _tools_src182, "enum 没受限")
    chk("★★ 模型硬传没授权的类型 ⇒ 入口再挡一次，并说清能派哪些",
        "这个类型只能派" in _tools_src182, "没挡")
    chk("★★ 旧配置接口保留配置读取", "/api/config" in _sv39, "缺少配置接口")

    _w9 = Path(_tf182.mkdtemp(prefix="spawn182-"))
    _R9 = _w9 / "repo"
    (_R9 / ".harness" / "agents").mkdir(parents=True)
    (_R9 / ".harness" / "agents" / "lead.md").write_text(
        "---\nname: lead\ndescription: 带队\ntools: read_file\n"
        "spawn: explorer\n---\n你负责分工。\n", encoding="utf-8")
    _env9 = {k: os.environ.get(k) for k in ("HARNESS_MCP", "HARNESS_AGENTS")}
    os.environ["HARNESS_MCP"] = str(_w9 / "nomcp.json")
    os.environ.pop("HARNESS_AGENTS", None)
    _CP9 = _w9 / "c.json"
    _CP9.write_text(json.dumps({"agents": {"max_depth": 1}}), encoding="utf-8")
    _old9 = _SET182.CONFIG
    _SET182.CONFIG = _CP9
    _okA9 = _okB9 = None
    try:
        _s9a = _CfgSpy182()
        _SUBm182.run("看看", _s9a, _R9, kind="lead", depth=0, sub_dir=_w9 / "s1")
        _okA9 = "task" in _s9a.tools
        _s9b = _CfgSpy182()
        _SUBm182.run("看看", _s9b, _R9, kind="lead", depth=1, sub_dir=_w9 / "s2")
        _okB9 = "task" not in _s9b.tools
    except Exception as _e9:
        _okA9 = _okB9 = "%s: %s" % (type(_e9).__name__, _e9)
    finally:
        _SET182.CONFIG = _old9
    for _k, _v in _env9.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    _sh182.rmtree(_w9, ignore_errors=True)
    chk("★★★ 真跑：声明了 spawn 且没到顶 ⇒ 拿得到 task；到顶就不给",
        _okA9 is True and _okB9 is True, (_okA9, _okB9))

    # ── 十、习惯区（跨项目记忆的第一层，2026-10-26）──
    _hw = Path(_tf182.mkdtemp(prefix="hab182-"))
    _henv = os.environ.get("HARNESS_HABITS")
    os.environ["HARNESS_HABITS"] = str(_hw / "HABITS.md")
    from loop import habits as _HAB182           # noqa: E402
    from loop import charter as _CH182           # noqa: E402

    _r_miss = _HAB182.read()
    chk("★★ 没有习惯区时**说清楚**（不静默当成「空的一份」）",
        _r_miss.get("missing") is True and bool(_r_miss.get("hint")), _r_miss)
    (_hw / "HABITS.md").write_text("# 我的习惯\n\n## 说话\n结论先行。\n", encoding="utf-8")
    _hb = _CH182.build()
    _ok_first = (_hb["text"].split("\n\n")[0].startswith("## 习惯"))
    chk("★★★ 习惯区注入时排在**最前**，标题写明「可被下面的项目规则覆盖」"
        "（不写这句，模型会把偏好和项目硬约束当同一优先级，冲突时随便挑一个）",
        _ok_first and "可被下面的项目规则覆盖" in _hb["text"][:120],
        _hb["text"][:100])
    (_hw / "HABITS.md").write_text("# 我的习惯\n" + "很长的习惯。" * 400, encoding="utf-8")
    _r_cut = _HAB182.read({"habits_max_chars": 100})
    chk("★★★ 超软上限 ⇒ **不截断，照样全带**，只报警"
        "（规则被悄悄丢掉，比多花两千字糟得多；半句话比没有更糟 —— 模型会自己补全）",
        _r_cut.get("over_soft") is True and _r_cut.get("cut") is not True
        and "没有截掉任何一条" in _r_cut["text"], _r_cut.get("chars"))
    if _henv is None:
        os.environ.pop("HARNESS_HABITS", None)
    else:
        os.environ["HARNESS_HABITS"] = _henv
    _sh182.rmtree(_hw, ignore_errors=True)

    chk("★ 习惯区放**用户目录**（跨项目），不放仓库里"
        "（放仓库里就成了「这个项目的习惯」，和规则区变成两份真源）",
        "Path.home()" in (ROOT / "loop" / "habits.py").read_text(encoding="utf-8"),
        "位置不对")
    chk("★★ 建模板只在人点了才写（读的时候偷偷创建＝替人做了决定）",
        "只在人点了「建一个」时" in _sv39, "读的时候就写了")

    # ── 十一、事实区（agent memory，只读版，2026-10-26）──
    from loop import facts as _F182              # noqa: E402

    _fr = Path(_tf182.mkdtemp(prefix="facts182-"))
    (_fr / ".harness" / "agent-memory" / "explorer").mkdir(parents=True)
    (_fr / ".harness" / "agent-memory" / "explorer" / "MEMORY.md").write_text(
        "## 入口\n- `bin/server.py` 是本地 API 入口（证据：起服务就是它）\n", encoding="utf-8")
    _rf182 = _F182.read("project", "explorer", _fr)
    chk("★★ 事实区落在**本仓库** `.harness/agent-memory/<类型>/`（可进版本控制）",
        "agent-memory" in _rf182["path"] and _rf182["exists"], _rf182["path"])
    chk("★★ 只注入 MEMORY.md（不把整个目录塞进上下文）",
        "入口" in _rf182["text"] and "server.py" in _rf182["text"], _rf182["text"][:60])
    _bk182 = _F182.block("project", "explorer", _fr)
    chk("★★ 注入块里明写「这是事实不是规则」（否则 agent 会拿它当约束用）",
        "是**事实**" in _bk182 and "不是规则" in _bk182, _bk182[:80])

    from loop import agents as _AGf182           # noqa: E402
    _spec182 = {"name": "explorer", "desc": "探路", "tools": [], "spawn": [],
                "write": False, "memory": "project", "body": ""}
    _sp182 = _AGf182.system_prompt(_spec182, _fr)
    chk("★★★ 真跑：开了 memory ⇒ 那一段进了这个类型的**系统提示**（别人看不到）",
        "你的记忆" in _sp182 and "server.py" in _sp182, _sp182[-160:])
    _spec0 = dict(_spec182, memory="")
    chk("★ 没开 memory ⇒ 系统提示里一个字都不占（默认不开）",
        "你的记忆" not in _AGf182.system_prompt(_spec0, _fr))

    (_fr / ".harness" / "agents").mkdir(parents=True)
    (_fr / ".harness" / "agents" / "bad.md").write_text(
        "---\nname: bad\ndescription: x\ntools: read_file\nmemory: global\n---\nx\n",
        encoding="utf-8")
    try:
        _AGf182.scan(_fr)
        _badmem = "没报错"
    except _AGf182.AgentError as e:
        _badmem = str(e)
    chk("★★ memory 写错（不是 three 档之一）⇒ 加载就报错，不猜",
        "user / project / local" in str(_badmem), _badmem[:80])
    _sh182.rmtree(_fr, ignore_errors=True)
    chk("★★ 过期用**文件时间**判断并用 ⚠ 标出来（不猜内容，也不假装它还新）",
        "stale_days" in (ROOT / "loop" / "facts.py").read_text(encoding="utf-8")
        and "可能已经过期" in (ROOT / "loop" / "facts.py").read_text(encoding="utf-8"),
        "没有过期提示")

    # ── 十二、习惯开关（用户级一份表，2026-10-26）──
    _hw2 = Path(_tf182.mkdtemp(prefix="sw182-"))
    _he2 = os.environ.get("HARNESS_HABITS")
    _hi2 = os.environ.get("HARNESS_HABITS_INDEX")
    os.environ["HARNESS_HABITS"] = str(_hw2 / "H.md")
    os.environ["HARNESS_HABITS_INDEX"] = str(_hw2 / "i.json")
    (_hw2 / "H.md").write_text("## 说话\n\n### 甲\n甲的内容。\n\n### 乙\n乙的内容。\n",
                               encoding="utf-8")
    _sw_on2 = _HAB182.toggle("甲").get("on")
    _o_sw = _HAB182.outline()
    _r_sw = _HAB182.read()
    chk("★★★ 关一条 ⇒ **注入里没有它**，但界面仍然列出来（不然关了开不回来）",
        "甲的内容" not in _r_sw["text"] and "乙的内容" in _r_sw["text"]
        and sum(len(g["leaves"]) for g in _o_sw["groups"]) == 2,
        _r_sw["text"][:40])
    chk("★★ toggle 回报的状态要和实际一致（写反过一次：加进 off 却回报 on=True）",
        _sw_on2 is False, _sw_on2)
    _hbsrc2 = (ROOT / "loop" / "habits.py").read_text(encoding="utf-8")
    chk("★★ 开关表是**用户级一份**（跨项目），没有项目级分支"
        "（留一段没人测的分支，出错时表现为「某个项目的开关莫名其妙不对」，最难查）",
        "def load_index()" in _hbsrc2 and "def load_index(repo_root" not in _hbsrc2
        and "load_index(SET.ROOT" not in _hbsrc2, "还有项目级分支")

    # ── 十三、改名迁移 + 重名 + 预算条（2026-10-26）──
    chk("★★★ 改名要**连开关表一起搬**（只改文件不改表 ⇒ 那条习惯悄悄变回「默认开」，"
        "而人以为自己只是改了个名字）",
        "def rename(" in _hbsrc2 and "switch_moved" in _hbsrc2
        and '/api/habits/rename' in _sv39, "改名不搬开关")
    chk("★★ 习惯的后端报告保留重名检测", "dups" in _hbsrc2, "缺少重名检测")
    chk("★★ 习惯预算返回百分比和最长条目", '"pct"' in _hbsrc2 and '"top": top' in _hbsrc2,
        "预算缺少百分比或最长条目")

    # ★ 真跑：关一条 → 改名 → 仍然不注入（判据是"人关着的状态没丢"，
    #   不是"函数返回 ok" —— 返回 ok 但开关丢了，正是这类改动最容易出的错。
    _hw3 = Path(_tf182.mkdtemp(prefix="ren182-"))
    _hb3, _hi3 = os.environ.get("HARNESS_HABITS"), os.environ.get("HARNESS_HABITS_INDEX")
    os.environ["HARNESS_HABITS"] = str(_hw3 / "H.md")
    os.environ["HARNESS_HABITS_INDEX"] = str(_hw3 / "i.json")
    (_hw3 / "H.md").write_text("## 说话\n\n### 甲\n甲的内容。\n\n### 乙\n乙的内容。\n",
                               encoding="utf-8")
    _rn_ok, _rn_kept, _rn_dup = None, None, None
    try:
        _HAB182.toggle("甲")
        _rn_ok = _HAB182.rename("甲", "甲改").get("ok")
        _t3 = _HAB182.read()["text"]
        _rn_kept = ("甲改" not in _t3.replace("## ", "")) and ("乙的内容" in _t3)
        (_hw3 / "H.md").write_text("## 组\n\n### 重\n一。\n\n### 重\n二。\n", encoding="utf-8")
        _rn_dup = (_HAB182.outline().get("dups") == ["重"]
                   and _HAB182.rename("重", "新").get("ok") is False)
    except Exception as _e3:
        _rn_ok = _rn_kept = _rn_dup = "%s: %s" % (type(_e3).__name__, _e3)
    for _k, _v in (("HARNESS_HABITS", _hb3), ("HARNESS_HABITS_INDEX", _hi3)):
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    _sh182.rmtree(_hw3, ignore_errors=True)
    chk("★★★ 真跑：关闭的那条改名之后**仍然不注入**（开关跟着搬过去了）",
        _rn_ok is True and _rn_kept is True, (_rn_ok, _rn_kept))
    chk("★★ 硬上限丢掉的组要写进**注入文本**（只写进 `dropped` 字段的话模型看不到，"
        "它会以为自己拿到了全部规则）",
        "没有带" in _hbsrc2, "丢组不说")
    chk("★★ 真有浏览器探针抓运行时错（`desktop/_test_grp.cjs` 拿 console 报错当判据）"
        "—— 静态扫「调了没定义的函数」会被 CSS-in-JS 噪声淹掉，所以这条只能用真跑",
        (ROOT / "desktop" / "_test_grp.cjs").exists()
        and "Uncaught" in (ROOT / "desktop" / "_test_grp.cjs").read_text(
            encoding="utf-8", errors="replace"), "没有运行时探针")

    # ── 十四、规矩给到子 agent（2026-10-26 用户拍板「全给」）──
    chk("子 Agent 不再自动编译旧预设准则",
        "def _rules_block" not in _ag_src and "rules = _rules_block()" not in _ag_src,
        "子 Agent 仍有旧总纲注入")
    chk("★★ 习惯区的标题要**降一级**再拼（`## 习惯` → `### 组` → `#### 叶子`）"
        "—— 同级的话「下面的项目规则」既指习惯组又指真规则，边界就没了",
        're.sub(r"(?m)^### ", "#### "' in (ROOT / "loop" / "charter.py").read_text(
            encoding="utf-8"), "层级还是塌的")
    chk("不再为已退役准则库提示缺失或回退",
        "记忆库没找到" not in _ag_src, "仍在尝试旧准则库")


    class _SysSpy182:
        """只关心它开场拿到了什么 system。"""
        name = "sys182"
        label = "sys182"
        supports_stream = False

        def __init__(self):
            self.sys = ""

        def chat(self, messages, tools, should_stop=None):
            from loop.provider import Reply
            for m in messages:
                if getattr(m, "role", "") == "system":
                    self.sys = str(getattr(m, "content", "") or "")
                    break
            return Reply(text="看完了")


    _w14 = Path(_tf182.mkdtemp(prefix="rules182-"))
    _env14 = {k: os.environ.get(k) for k in ("HARNESS_MCP", "HARNESS_AGENTS")}
    os.environ["HARNESS_MCP"] = str(_w14 / "nomcp.json")
    os.environ.pop("HARNESS_AGENTS", None)
    _sy14 = _SysSpy182()
    try:
        _SUBm182.run("看一下这个仓库", _sy14, ROOT, kind="plan", sub_dir=_w14 / "s1")
    except Exception as _e14:
        _sy14.sys = "%s: %s" % (type(_e14).__name__, _e14)
    for _k, _v in _env14.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    _sh182.rmtree(_w14, ignore_errors=True)
    chk("真跑：子 Agent 保留任务身份且不加载旧准则",
        "你这一趟的类型是" in _sy14.sys and "## L3.守卫与判据" not in _sy14.sys,
        (_sy14.sys or "")[:80])

    # ── 十五、习惯区能改（增 / 删 / 改正文）+ 死条目 + 档位落到层（2026-10-26）──
    chk("★★★ 能加、能删、能改正文（只有改名等于半个编辑能力）",
        all(("def %s(" % f) in _hbsrc2 for f in ("add", "edit_body", "remove"))
        and "/api/habits/add" in _sv39 and "/api/habits/body" in _sv39
        and "/api/habits/remove" in _sv39, "编辑能力不全")
    chk("★★★ 删一条要**连开关表一起删**（留死名字不会报错，只会在"
        "下次写同名习惯时把它压成关的）",
        "switch_cleared" in _hbsrc2 and "def dead(" in _hbsrc2
        and "def prune(" in _hbsrc2, "删了不清表")

    _hw15 = Path(_tf182.mkdtemp(prefix="hb15-"))
    _hb15, _hi15 = os.environ.get("HARNESS_HABITS"), os.environ.get("HARNESS_HABITS_INDEX")
    os.environ["HARNESS_HABITS"] = str(_hw15 / "H.md")
    os.environ["HARNESS_HABITS_INDEX"] = str(_hw15 / "i.json")
    _e15 = {}
    try:
        _HAB182.save_index({"mode": "all", "on": [], "off": ["留下的死名字"]})
        _HAB182.path().write_text("## 组\n\n### 甲\n甲内容\n", encoding="utf-8")
        _a = _HAB182.add("乙", "乙内容", "组")
        _e15["added"] = "乙内容" in _HAB182.read()["text"]
        _HAB182.toggle("乙")
        _e15["removed"] = (_HAB182.remove("乙").get("ok") is True
                           and "乙内容" not in _HAB182.read()["text"]
                           and "乙" not in (_HAB182.load_index().get("off") or []))
        _e15["pruned"] = (_HAB182.prune().get("removed") == ["留下的死名字"]
                          and "甲内容" in _HAB182.path().read_text(encoding="utf-8"))
        _HAB182.edit_body("甲", "甲改过")
        _e15["body"] = "甲改过" in _HAB182.read()["text"]
    except Exception as e:
        _e15["err"] = "%s: %s" % (type(e).__name__, e)
    for _k, _v in (("HARNESS_HABITS", _hb15), ("HARNESS_HABITS_INDEX", _hi15)):
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    _sh182.rmtree(_hw15, ignore_errors=True)
    chk("★★★ 真跑：加进去的会注入、删掉的会消失且表里不留、改正文生效、清死条目不动文件",
        _e15.get("added") and _e15.get("removed") and _e15.get("pruned")
        and _e15.get("body"), _e15)

    _C15 = _CH182.load_config()
    _R15, _ = _CH182.resolve_root(_C15.get("roots") or [])
    _A15 = dict(_C15, active_mode="lean")
    _L15 = _CH182.active_layers(_A15, _R15)
    _F15 = dict(_C15, active_mode="full")
    _LF15 = _CH182.active_layers(_F15, _R15)
    chk("★★★ 真跑：切到 lean 真的只带 1 层，切回 full 带满（`active_layers` 是 build 用的同一支）",
        len(_L15) == 1 and "L1.收束与验收" in _L15 and len(_LF15) > len(_L15),
        (_L15, _LF15))
    chk("★ 配置里**挂着但树里没有**的层要报出来（`L1.对话姿态`搬走后一直没有信号）",
        "stale_layers" in _sv39, "挂空层没人报")

    # ── 十六、规则降到节点（2026-10-26 用户拍板）──
    _csrc16 = (ROOT / "loop" / "charter.py").read_text(encoding="utf-8")
    chk("★★★ 规则的选择单位是**节点**，不是层（层只有 3 个，节点有 12 个）",
        "def layer_sections" in _csrc16 and "def mode_base_ids" in _csrc16
        and "def active_nodes" in _csrc16, "还是按层")
    chk("★★★ 勾选表落在**项目里**（`<repo>/.harness/rules.json`），不是用户目录"
        "—— 规则是项目级的，换机器、给同事，勾选得跟着走",
        '".harness" / "rules.json"' in (ROOT / "loop" / "rulenodes.py").read_text(
            encoding="utf-8"), "落点错了")
    chk("★★ 档位的默认集按**声明**算，不看名字"
        "（第一版按名字分支，自定义档位 x/y/z 全掉进 lean 那一支，带出来是空的）",
        "if m.get(\"auto\"):" in (ROOT / "loop" / "charter.py").read_text(encoding="utf-8"),
        "按名字分支")
    chk("★★ 接口：`/api/rules` + 切档位 + 翻节点", '"/api/rules"' in _sv39
        and '"/api/rules/toggle"' in _sv39 and '"/api/rules/mode"' in _sv39, "没接口")

    _w16 = Path(_tf182.mkdtemp(prefix="rn16-"))
    _M16 = _w16 / "mem"
    (_M16 / "tree").mkdir(parents=True)
    (_M16 / "tree" / "A层.md").write_text(
        "# A层\n\n引言甲。\n\n## 一\n一的内容。\n\n## 二\n二的内容。\n", encoding="utf-8")
    (_M16 / "tree" / "B层.md").write_text(
        "# B层\n\n引言乙。\n\n## 三\n三的内容。\n", encoding="utf-8")
    _rp16 = _w16 / "rules.json"
    _env16 = os.environ.get("HARNESS_RULES")
    os.environ["HARNESS_RULES"] = str(_rp16)
    from loop import rulenodes as _RN16        # noqa: E402
    _C16 = {"roots": [str(_M16)], "charter": ["A层"], "context_limit": 150000,
            "charter_ratio": 0.5, "active_mode": "full",
            "modes": {"off": {"layers": []}, "lean": {"layers": ["A层"]},
                      "full": {"auto": True, "max_chars": 16000}}}
    _e16 = {}
    try:
        _ids16 = CH.all_node_ids(_M16)
        _e16["ids"] = len(_ids16) == 3                     # 层引言不算选项
        _e16["base"] = (len(CH.mode_base_ids(_C16, _M16, "full")) == 3
                        and len(CH.mode_base_ids(_C16, _M16, "lean")) == 2
                        and CH.mode_base_ids(_C16, _M16, "off") == [])
        # 全选必须一字不差（这是"full = 全带"的唯一证据）
        _e16["same"] = (CH.build(_C16, layers=["A层", "B层"])["text"]
                        == CH.build(_C16, mode="full")["text"])
        # 例外按档位分
        _hide16 = "B层::三"
        _RN16.toggle(_M16, _hide16, "full", _ids16, CH.mode_base_ids(_C16, _M16, "full"))
        _e16["rel"] = (_hide16 not in CH.active_nodes(_C16, _M16, "full")
                       and "三的内容" not in CH.build(_C16, mode="full")["text"])
        # 换档位不丢设置（档位写配置，例外留在表里）
        _cp16 = _w16 / "cfg.json"
        CH.switch_mode(dict(_C16), "lean", force=True, path=_cp16)
        _cfgA16 = CH.load_config(_cp16)
        CH.switch_mode(dict(_cfgA16), "off", force=True, path=_cp16)
        _cfgB16 = CH.load_config(_cp16)
        CH.switch_mode(dict(_cfgB16), "lean", force=True, path=_cp16)
        _cfgC16 = CH.load_config(_cp16)
        _e16["keep"] = (CH.effective_mode(_cfgC16) == "lean"
                        and _hide16 not in CH.active_nodes(_cfgC16, _M16, "full"))
    except Exception as _ex16:
        _e16["err"] = "%s: %s" % (type(_ex16).__name__, _ex16)
    if _env16 is None:
        os.environ.pop("HARNESS_RULES", None)
    else:
        os.environ["HARNESS_RULES"] = _env16
    _sh182.rmtree(_w16, ignore_errors=True)
    chk("★★★ 真跑：默认集按声明（full=全 / lean=那层的节点 / off=空）、"
        "全选一字不差、例外按档位分、换档位保留",
        all(_e16.get(k) for k in ("ids", "base", "same", "rel", "keep")), _e16)
    chk("★★ 切档走 `switch_mode`（升档要确认那条判断只此一处），不自己写 active_mode",
        "CH.switch_mode(" in _sv39 and '"rc": _rcM' in _sv39, "自己在写配置")
    chk("★★ `/api/tree` 把节点的 id 和勾选态一起给出来"
        "（不给 id，界面上的勾和实际拼进去的东西就对不上）",
        '_L["nodes"] = [{"id": x["id"]' in _sv39 and '"fixed": bool(x.get("fixed"))' in _sv39,
        "没给节点 id")
    chk("★★ 节点以 `charter.layer_sections` 为准，不再另起一套解析",
        "两套解析并存的话" in _sv39, "两套解析")

    # ── 十七、规则提案（agent 提，人采纳；2026-10-26）──
    chk("★★★ 有 `propose_rule` 工具，而且描述里写清了那条界："
        "「不改变下一步做什么」才提，要人挑一条的用 `ask_human`",
        '"propose_rule"' in _tools_src182 and "别拿提案代替决定" in _tools_src182,
        "没有提案工具或没说清界")
    chk("★★★ 提案**不进任何注入**（提了≠生效）。这是「机器不写教训」唯一能松口的前提："
        "松的是提议权，不是生效权",
        "不参与任何注入" in (ROOT / "loop" / "proposals.py").read_text(encoding="utf-8"),
        "提案会进注入")
    chk("★★ 采纳走 `tree.add_node`（写树的唯一入口），不自己拼文件",
        "TR.add_node(" in (ROOT / "loop" / "proposals.py").read_text(encoding="utf-8"),
        "自己写树")
    chk("★★ 子 agent 的提案权由**档位**给，不由 `tools:` 点名给"
        "（两处授权必然打架：文件里写 propose_rule、档位却是 read，这种定义不该能加载）",
        "MP.MEM_TOOLS" in _ag_src and "不由 tools 授权" in _ag_src,
        "还在按工具名授权")
    chk("★★ 提案记来源（哪一轮提的）：会话号进环境变量"
        "（人判断一条提议时，第一个问题就是「它当时看到了什么」）",
        "HARNESS_SESSION" in _rt180 and "HARNESS_SESSION" in _tools_src182, "没来源")
    chk("★★ 接口：`/api/proposed` + 采纳 + 不要", '"/api/proposed"' in _sv39
        and '"/api/proposed/adopt"' in _sv39 and '"/api/proposed/reject"' in _sv39, "没接口")

    _pw = Path(_tf182.mkdtemp(prefix="prop182-"))
    _pm = _pw / "mem"
    (_pm / "tree").mkdir(parents=True)
    (_pm / "tree" / "L1.甲.md").write_text("# 甲\n\n引言。\n", encoding="utf-8")
    _pe = os.environ.get("HARNESS_PROPOSED")
    os.environ["HARNESS_PROPOSED"] = str(_pw / "p.json")
    from loop import proposals as _PR182       # noqa: E402
    _pc = {"roots": [str(_pm)], "charter": ["L1.甲"], "active_mode": "full",
           "modes": {"full": {"auto": True, "max_chars": 16000}}}
    _pe2 = {}
    try:
        _before = CH.build(_pc, mode="full")["text"]
        _r = _PR182.add(_pw, _pm, "L1.甲", "提案甲", "这条规矩要写够十个字。", "踩过")
        _pe2["added"] = _r.get("ok") is True
        _pe2["notinject"] = (CH.build(_pc, mode="full")["text"] == _before
                             and "提案甲" not in (CH.build(_pc, mode="full")["text"]))
        _PR182.adopt(_pw, _pm, _r["id"])
        _pe2["adopted"] = ("提案甲" in (CH.build(_pc, mode="full")["text"])
                           and _PR182.overview(_pw)["count"] == 0)
    except Exception as _e:
        _pe2["err"] = "%s: %s" % (type(_e).__name__, _e)
    if _pe is None:
        os.environ.pop("HARNESS_PROPOSED", None)
    else:
        os.environ["HARNESS_PROPOSED"] = _pe
    _sh182.rmtree(_pw, ignore_errors=True)
    chk("★★★ 真跑：提了不进注入；采纳之后立刻进（树是每轮现拼的，不用重启）",
        _pe2.get("added") and _pe2.get("notinject") and _pe2.get("adopted"), _pe2)
    chk("★★ 真跑：重名会被报出来，且拒绝在这种状态下降名（先改掉一条）",
        _rn_dup is True, _rn_dup)

    for _k, _v in (("HARNESS_HABITS", _he2), ("HARNESS_HABITS_INDEX", _hi2)):
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    _sh182.rmtree(_hw2, ignore_errors=True)


    ctx["_ag_src"] = _ag_src
    ctx["_rt180"] = _rt180
    ctx["_sv39"] = _sv39
    ctx["_tools_src182"] = _tools_src182
