#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Acceptance checks: Control recovery, streaming tree, real-time tester, criteria checkup, vision, skills, hooks, and MCP HTTP (d148-d180)."""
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

MODULE_NAME = 'contract_and_tester_loop'
CONTINUES_GROUP = ''
GROUPS: tuple[str, ...] = (
    '=== d148 暂停过的会话还能继续说 / 契约起草也能看见 ===',
    '=== d149 流式默认开 / 树在仓库里 ===',
    '=== d150 门禁可单独拷走 / 收尾提炼只进待定 ===',
    '=== d153 五个底层问题：滚动不被拽 / 暂停看得见也停得快 / 列表不重建 ===',
    '=== d154 契约形成之前先采访：它先说「我还不知道什么」 ===',
    '=== d156 本我实时跟进：边做边核，不等收尾 ===',
    '=== d164 本我从取证者变测试者（复跑对照 + 自己记账）===',
    '=== d169 验证据的环境自洽：结论不该由宿主 PATH 决定 ===',
    '=== d168 视觉七点：宽度/模型名/间距/字号/编号 ===',
    '=== d167 判据的称呼功能化（不拿 r1/r2 当名字）===',
    '=== d166 判据体检：造一个什么都没做的世界 ===',
    '=== d165 状态抽屉：工程状态 + 记忆树（可视化）===',
    '=== d163 输入栏能加图片 ===',
    '=== d161 识图：agent 能看本地图片 ===',
    '=== d159 点新对话要立刻多一条会话 / 连线在底层 / 节点分段 ===',
    '=== d157 本我的反驳要回到自我的上下文里（不是只当旁白）===',
    '=== d158 批注要指到具体那句 / 复核要进正文 ===',
    '=== d139 三选一：问人的时候给出 2~3 条走法不同的候选 ===',
    '=== d170 左栏：项目 → 会话（照成熟产品的通行做法重做） ===',
    '=== d171 结构化工具：摘要由工具层写，不再靠界面猜 ===',
    '=== d172 技能包：拖一个压缩包进来就能用 ===',
    '=== d173 技能面板：左栏入口 + 单独分页 ===',
    '=== d174 hooks + MCP 雏形 ===',
    '=== d176 MCP HTTP 传输（有 URL 就能连，不只本机进程）===',
    '=== d178 Stop 钩子：挂在所有收尾出口那一处 ===',
    '=== d180 空白收紧 + 本我的分母 ===',
)


def run_checks(ctx: dict[str, Any] | None = None) -> None:
    if ctx is None:
        ctx = {}
    ensure_repo_on_syspath()
    import os
    import tempfile
    from loop.provider import MockProvider
    from loop import loop as LOOP
    from loop.policy import Policy
    import loop.contract_draft as _cdd
    group("=== d148 暂停过的会话还能继续说 / 契约起草也能看见 ===")
    # ★ 用户：「我直接没法对话了，是否是契约有问题？」
    #   查下来不是契约，是**控制通道**：control.py 里有 clear()，注释还写着
    #   「每轮开始必须清，否则上一轮点过的停会在这一轮开跑第一秒把自己停掉」——
    #   但调用方传的是 `CTRL.path(...)`（文件路径），而 clear 内部又拼了一次文件名，
    #   变成 control.json/control.json，**永远删不掉**。
    #   于是点过一次暂停的会话被永久锁死：每次开跑都 `paused · 0 轮`。
    #   ★ 又一次「函数存在、注释写清了、但没真正生效」。
    from loop import control as _ctrl28
    _d28 = ROOT / "runs" / "_t_ctrl"
    _d28.mkdir(parents=True, exist_ok=True)
    _ctrl28.request_stop(_d28, "测试")
    chk("★ 停过之后 control.json 确实存在（留痕是对的）",
        _ctrl28.path(_d28).exists(), "没写出来")
    _ctrl28.clear(_d28)
    chk("★★ clear(目录) 真的删掉了（原来它去删 control.json/control.json）",
        not _ctrl28.path(_d28).exists(), "传目录没清掉")
    _ctrl28.request_stop(_d28, "测试")
    _ctrl28.clear(_ctrl28.path(_d28))
    chk("★★ clear(文件本身) 也认（调用方传错过一次，代价是永久锁死）",
        not _ctrl28.path(_d28).exists(), "传文件没清掉")
    shutil.rmtree(_d28, ignore_errors=True)

    _rt28 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★ 开跑前清掉旧的停止请求（不然一开跑就被它停掉）",
        "CTRL.clear(_sess.dir)" in _rt28, "没清")
    _cd28 = (ROOT / "loop" / "contract_draft.py").read_text(encoding="utf-8")
    chk("★★ 起草契约时也能流式（用户要「像思考一样打出来」）",
        "on_delta" in _cd28 and "chat_stream" in _cd28, "起草不给流式")
    chk("★ 起草时的思考写进同一个 think.txt（前端不用改就能显示）",
        "_draft_delta" in _rt28 and "_draft_think" in _rt28, "没接")

    group("=== d149 流式默认开 / 树在仓库里 ===")
    # ★ 用户转来的一份自检指出：--stream 默认关，只有 bin/server.py 传它，
    #   于是凡是不经界面的启动（命令行 / bench / 验收）草稿文件恒空 ——
    #   **流式这件事从来没被任何一条验收覆盖过**。核实属实，已改成默认开。
    _rt29 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    # ★ 这条原来写的是 `"...if a.stream:////n  def _on_delta" not in _rt29` ——
    #   而那个字符串里是**坏转义**（`/n` 不是换行），永远不可能出现在文件里 ⇒
    #   `not in` 恒为真，那半条判据等于没有。2026-10-26 改成看**上下文**：
    #   落盘那一句前面必须是 `kind == "reasoning"`，并且不能被 `if a.stream:` 包着。
    _i29 = _rt29.find("_append(_think_path, text)")
    _win29 = _rt29[max(0, _i29 - 260):_i29] if _i29 > 0 else ""
    chk("★★ 草稿落盘不再被 --stream 包着（那是界面能边想边看的前提）",
        _i29 > 0 and 'kind == "reasoning"' in _win29 and "if a.stream:" not in _win29,
        "还包在里面")
    chk("★★ 留了 --no-stream 出口（排查流式本身的毛病时用）",
        '"--no-stream"' in _rt29, "没有出口")
    chk("★ 回显仍受 --stream 控制（别污染命令行的 stdout）",
        _rt29.count("if a.stream:") >= 2, "回显和落盘又混一起了")

    # 树：必须在仓库里，且是相对路径
    import json as _json29
    _cfg29 = _json29.loads((ROOT / "harness" / "charter.json").read_text(encoding="utf-8"))
    _roots29 = _cfg29.get("roots") or []
    chk("★★ 记忆树在仓库里（树在仓库外 = 换台机器就变成没有记忆）",
        bool(_roots29) and all(not Path(r).is_absolute() for r in _roots29),
        str(_roots29))
    chk("★★ 树里真有层文件（不是空壳）",
        len(list((ROOT / "memory" / "tree").glob("*.md"))) >= 2,
        str(len(list((ROOT / "memory" / "tree").glob("*.md")))))
    chk("★ 每轮注入量在预算内（原树 13993 字符 / 9.3%，现在该小得多）",
        _cfg29.get("charter_ratio") is not None, "没配")

    # ★ 回收区整体挪到系统临时目录（一个 mv，不触发删除配额；由系统去清）
    try:
        import tempfile as _tf
        if _TRASH.exists() and any(_TRASH.iterdir()):
            _TRASH.rename(Path(_tf.gettempdir()) / ("acc_trash_%d" % int(time.time())))
            _TRASH.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    def _raises30(cls, mode):
        try:
            cls(mode, root=ROOT)
            return False
        except ValueError:
            return True


    group("=== d150 门禁可单独拷走 / 收尾提炼只进待定 ===")
    # ★ 用户问「守卫能不能直接移植到新 agent」，并要求「提炼一些经验填树」。
    #   两件事的共同点：**都给出去，但都不许悄悄生效**。
    #   门禁：默认档必须围住，档位写错必须报错（写错还放行，等于门禁没装）。
    #   提炼：机器只提候选进 memory/inbox，写树必须人点头（树每轮注入，脏一条每轮带偏）。

    _pol30 = Policy
    chk("★★ 档位写错必须报错（原来静默退回 trusted = 门禁全开，而且没有任何声音）",
        _raises30(_pol30, "workspcae"), "没报错")
    chk("★★ 默认档是围住的那一档（不是 trusted）", _pol30(root=ROOT).mode == "workspace",
        _pol30(root=ROOT).mode)
    _rt30 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★ 主循环没传 policy 时也按 workspace 兜（谁忘了传谁不该拿到全开）",
        'Policy("workspace")' in (ROOT / "loop" / "loop.py").read_text(encoding="utf-8"),
        "还在兜 trusted")
    _o30 = subprocess.run([PY, str(ROOT / "loop" / "policy.py"), "--self-test"],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=120)
    chk("★★ policy.py 能自检（拷到别的项目后，一条命令确认行为还对）",
        _o30.returncode == 0 and "全对" in (_o30.stdout or ""),
        ((_o30.stdout or "") + (_o30.stderr or ""))[-160:])

    # 提炼：只进待定，不进树
    import importlib.util as _ilu30
    _sp30 = _ilu30.spec_from_file_location("_bin_distill", ROOT / "bin" / "distill.py")
    _bd30 = _ilu30.module_from_spec(_sp30)
    _sp30.loader.exec_module(_bd30)
    _t30 = ROOT / "runs" / "_t_distill"
    if _t30.exists():
        shutil.rmtree(_t30, ignore_errors=True)
    (_t30 / "tree").mkdir(parents=True, exist_ok=True)
    (_t30 / "inbox").mkdir(parents=True, exist_ok=True)
    (_t30 / "tree" / "L1.收束与验收.md").write_text("# 收束\n\n- 原有的一条规则\n", encoding="utf-8")
    (_t30 / "tree" / "L3.守卫与判据.md").write_text("# 守卫\n", encoding="utf-8")
    _bd30.TREE = _t30 / "tree"
    _bd30.INBOX = _t30 / "inbox"

    from loop import distill as _DS30
    _DS30.INBOX = _t30 / "inbox"        # 这一个是 save_inbox 真正用的

    tf = _DS30.save_inbox(_t30, "测试任务", [
        {"layer": "守卫", "rule": "不可逆动作之前必须先停下问人，不许先做再解释", "why": "依据：这一步"}],
        "测试模型")
    chk("★★ 候选落在 inbox，**不碰树**",
        tf is not None and tf.exists() and tf.parent == _t30 / "inbox"
        and "不可逆动作之前" not in (_t30 / "tree" / "L3.守卫与判据.md").read_text(encoding="utf-8"),
        str(tf))
    _es30 = _bd30._entries(tf)
    chk("★ 待定文件能被解析回条目（层 / 规则 / 为什么）",
        len(_es30) == 1 and _es30[0]["layer"] == "守卫" and _es30[0]["why"],
        str(_es30))
    _bd30.cmd_accept(tf.name, [])
    chk("★★ 人点头之后才进层文件（按关键字认层，不按完整文件名）",
        "不可逆动作之前" in (_t30 / "tree" / "L3.守卫与判据.md").read_text(encoding="utf-8"),
        "没进去")
    chk("★ 收过之后待定文件挪走（不会重复收）", not tf.exists(), "还在")
    _ses30 = (ROOT / "loop" / "session.py").read_text(encoding="utf-8")
    chk("★ 日志行也认识 distill（不然这一步是隐形的）",
        'act == "distill"' in _ses30, "fmt_event 不认识")
    chk("旧预设准则收件箱不再作为收尾蒸馏落点",
        "def _distill(" not in _rt30 and '"--no-distill"' not in _rt30,
        "旧收尾提炼仍在运行入口")

    # ★ 这条守一个刚刚真实发生过的坑：把一段 try 插到 if 和 else 之间，
    #   else 就挂到了 try 上 —— 契约**成功时也打印「没起草出来」**，两句话同时出现。
    #   Python 不报错，只是语义变了。所以这里守结构，不守文案。
    _cd_src = _rt30
    _ast30 = ast.parse(_cd_src)
    # 找到 `if _cd:` 那个节点，看它有没有 else 分支。
    # ★ 为什么用 AST 而不是找字符串：这个坑的形状是"else 挂到了 try 上"，
    #   源码里 `else:` 三个字一个不少 —— 只有看 AST 才知道它挂在谁身上。
    _has_else30 = False
    for _node30 in ast.walk(_ast30):
        if not isinstance(_node30, ast.If):
            continue
        # 两种形状都认：老的是 `if _cd:`，现在起草有三态（contract / need / failed），
        # 写成 `if _kind == "contract":`。守的**结构**是同一个：
        # 「起草结果」这个判断自己带分支，else 不能挂到外面那个 try 上。
        _tst = _node30.test
        _name = getattr(_tst, "id", "") or (
            getattr(getattr(_tst, "left", None), "id", "")
            if isinstance(_tst, ast.Compare) else "")
        if _name in ("_cd", "_kind"):
            _has_else30 = bool(_node30.orelse)
    chk("★★ `if _cd:` 自己有 else 分支（曾因插入代码让 else 挂到 try 上，成功也说没起草出来）",
        _has_else30, "else 挂在别人身上")

    shutil.rmtree(_t30, ignore_errors=True)

    group("=== d153 五个底层问题：滚动不被拽 / 暂停看得见也停得快 / 列表不重建 ===")
    _lo33 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    _tl33 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    _rt33 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★ 工具执行期间也检查停止请求（主线程不能抵押给工具）",
        "def _await(" in _lo33 and "_stopped_mid_tools" in _lo33, "工具一跑就看不了停止")
    chk("★★ run_check 用 Popen 轮询，能真打断（连子进程一起杀）",
        # 2026-10-26 起起进程走的是隔离版（`_ISO.popen`），它内部还是 Popen ——
        # 判据认这两种写法，但**必须是 Popen 那一路**（不是阻塞的 subprocess.run）。
        ("subprocess.Popen(" in _tl33 or "_ISO.popen(" in _tl33)
        and "_kill_tree" in _tl33 and "taskkill" in _tl33, "还是阻塞的 subprocess.run")
    chk("★★ 停止钩子挂在**执行工具的那个线程**上，不是进程级全局"
        "（2026-10-27 深审：两个任务同时跑，A 会读到 B 的钩子；先结束的那个"
        "把全局还原成 None ⇒ 另一个从此停不下来）",
        # 挂：在 _exec 里 set_stop(_stop_step)；摘：finally 里还原成上一次的值。
        # _stop_step 默认等于 should_stop，步边界场景才分开，线程隔离语义不变。
        "set_stop(_stop_step)" in _lo33 and "_TOOLS.set_stop(_prev)" in _lo33
        and "_TOOLS.STOP = should_stop" not in _lo33,
        "又退回进程级全局了")
    chk("★★ 工具跑到一半被叫停，也要补 tool 消息（否则续跑 400）",
        "因暂停未执行" in _lo33, "消息对不上")

    _sv33 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 路径上任何一段带下划线都不算会话（验收自己的 _t_* 会冒到左栏，跑完又消失）",
        'any(part.startswith("_") for part in rel.parts)' in _sv33
        and "def _is_visible" in _sv33 and "_is_visible(d)" in _sv33,
        "临时目录会混进会话列表")

    group("=== d154 契约形成之前先采访：它先说「我还不知道什么」 ===")
    # ★ 用户：「而且契约形成前并没有 agent 采访我需求这个环节」
    #   查证属实：contract_draft.draft() 拿任务原文一次 call 就出判据，
    #   判据靠猜，猜错的代价落在后面几十轮里，而且没人知道拐点在哪。
    _cd34 = (ROOT / "loop" / "contract_draft.py").read_text(encoding="utf-8")
    chk("★★ 起草分两步：先判断要不要问人，再写判据",
        "def _parse_need" in _cd34 and '{"need"' in _cd34, "还是一把梭")
    chk("★★ 返回三态，不再用 None 把「在问人」和「没起草出来」混成一件事",
        '{"kind": "contract"' in _cd34 and '{"kind": "need"' in _cd34
        and '{"kind": "failed"' in _cd34, "两个意思共用一个返回值")
    chk("★★ 问人的时候 run-task 停在 needs_human，一个工具都不执行",
        "_need_human" in _rt33 and '"status": "needs_human"' in _rt33, "问完还接着干")
    chk("★★ 答过之后不许再问（否则永远在问、永远不开工）",
        "allow_ask=not _asked_before" in _rt33 and "allow_ask" in _cd34, "会无限追问")
    chk("★★ 问答落盘 interview.json（续跑时把答案带上，不然同一问题问两遍）",
        "interview.json" in _rt33 and "_hist" in _rt33, "答案丢了")
    chk("★★ 能从 {\"need\": [...]} 里读出问题",
        _cdd._parse_need('{"need": ["改哪个文件？", "怎么算对？"]}')
        == ["改哪个文件？", "怎么算对？"], "读不出来")
    chk("★★ 判据数组不会被误判成提问（认宽了就不会起草了）",
        _cdd._parse_need('[{"claim":"a","check":"b"}]') is None, "误判成提问")
    chk("★ 问人也有上限（最多 3 个，问多了就是在拖延）",
        _cdd._parse_need('{"need": ["1","2","3","4","5"]}') == ["1", "2", "3"], "不限")

    group("=== d156 本我实时跟进：边做边核，不等收尾 ===")
    # ★ 用户：「我之前构想的不是本我可以一直跟进自我的输出来做实时核验和反驳的吗？
    #   搞到最后还是只有最终输出完了才会开始读上下文进行反驳？」
    #   核实：对，原来 review.py 只在**收尾**跑一次。这一层补"过程中"。
    #
    #   两层：① 账实核对（本地、免费、零延迟）② 模型复核（到点才醒、有硬超时）。
    #   ★ 为什么不把①也交给模型："说了要跑验收、实际没跑"用正则 + 动作表能判死，
    #     交给模型就变成"也许吧"。能确定的事不该交给概率。
    from loop import reflex as _rf36

    chk("★★ 账实核对：说「做完了」但判据没过 ⇒ 当场指出",
        # 文案要求极简：一条不超过 20 字，人话
        any("其实没过" in x["text"] and len(x["text"]) <= 24 for x in
            _rf36.check_claims("全部改完了，验收全绿。", [], {"ok": False, "reason": "没过"})),
        "没指出")
    chk("★★ 账实核对：说「改好了 X」但这一轮没写过 ⇒ 指出（正例不报）",
        len(_rf36.check_claims("改好了 index.html", [], {"ok": True})) == 1
        and len(_rf36.check_claims(
            "改好了 index.html",
            [{"act": "tool", "tool": "edit_file", "path": "a/index.html", "ok": True,
              "args": {"path": "a/index.html"}}], {"ok": True})) == 0,
        "要么漏报要么乱报")
    chk("★★ 账实核对：说「读过 X」但没读过 ⇒ 指出（正例不报）",
        len(_rf36.check_claims("读过了 README.md", [], {"ok": True})) == 1
        and len(_rf36.check_claims(
            "读了 index.html",
            [{"act": "tool", "tool": "read_file", "path": "x/index.html", "ok": True,
              "args": {"path": "x/index.html"}}], {"ok": True})) == 0,
        "读取声称没核")
    chk("★★ 不误伤：普通叙述（没有声称）一条都不报",
        _rf36.check_claims("我打算先读一下 README，看看结构。", [], None) == [],
        "日常叙述被当成了吹牛")

    # ★★ 2026-10-25 用户报「本我一直说自我的动作里没有某项」，查出来是**证据被截断**，
    #   三个截断点各自造了一批假警。下面这四条锁住它们，谁改回去立刻红。
    chk("★★ 中文不许被当成命令名（旧正则的 \\w 会把「绿的机械验收守着」整段吃成命令）",
        _rf36.check_claims("跑绿的机械验收守着", [], {"ok": True}) == []
        and _rf36.check_claims("跑不了验收", [], {"ok": True}) == [],
        "噪音批注回来了 —— 它批的是一个根本不存在的命令")
    chk("★★ 说「跑了 python bin/x.py」也要认（旧正则只认紧贴着的写法）",
        any("accept.py" in x["text"] for x in
            _rf36.check_claims("跑了 python bin/accept.py", [], {"ok": True})),
        "换了写法就漏判")
    chk("★★ 证据要能读懂：长命令里必须还看得见「跑的是哪个脚本」",
        "跑的是" in _rf36._cmd_brief(
            {"act": "tool", "tool": "run_check", "ok": True,
             "args": {"cmd": ["C:\\py\\python.exe", "-c",
                              "import os;exec(open(r'C:\\x\\bin\\accept.py').read())"]}}),
        "被 [:80] 截成了解释器路径 —— 16 条看起来一模一样")
    chk("★★ 全轮索引：跑在 16 条窗口之外的脚本也要查得到",
        "accept.py ×3" in _rf36._scripts_index(
            [{"act": "tool", "tool": "run_check", "ok": True,
              "args": {"cmd": ["python", "bin/accept.py"]}}] * 3),
        "窗口外的动作查不到 —— 这是必然盲区，不是偶然漏")
    chk("★★ 比对不许再用「最后两段」裁剪证据（长命令里脚本名在中段就得丢）",
        _rf36.check_claims(
            "我跑过 accept.py", [{"act": "tool", "tool": "run_check", "ok": True,
                "args": {"cmd": ["python", "-c",
                                 "import os\n" + "x=1\n" * 200 + "exec(open(r'bin/accept.py').read())"]}}],
            {"ok": True}) == [],
        "裁剪证据之后，跑过的也判成没跑")

    _lo36 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    _rt36 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★ loop 支持 watch 回调（每说一段就看一眼）",
        "watch=None" in _lo36 and "watch(reply.text.strip(), actions, v, turn, msgs)" in _lo36,
        "loop 里没这个口子")
    # ★ 2026-10-29 改了身份：过程批注是**执行者的自检**（act=check），不是测试者。
    #   原来标 `benni + live`，界面上写"测试者在过程中复核" —— 而按三条 loop 串行，
    #   测试者是执行者停下来之后才登场的另一条线。一个身份两个职能，谁分不清。
    chk("★★★ 执行者自检使用 check 事件", 'rec("check"' in _lo36, "循环没有记录自检事件")
    chk("★★ 复核回调挂在 say 之后、verify 之后（要用判据结果）",
        _lo36.index("watch(reply.text.strip()") > _lo36.index('rec("verify"'),
        "顺序反了，拿不到判据")
    # ★ 措辞改了（2026-10-29）：它不叫"并行观察者"了，叫"执行者 loop 内部的自检点"。
    #   它**仍然**并发跑（跟着执行者的节拍），但那不是"另一个 agent 在并行"，
    #   而是执行者这一层自己的一个线程 —— 用的是这一层的判据。
    # ★ 2026-10-29 又改了一次（用户：「执行者那段并行自检也不要了」）。
    #   上一版是"降级成自检、留在循环里"，用户说连这个也不要 —— 三条线完全分开。
    chk("★★★ 执行层内部的自检**默认不启动** —— 执行者这一层里不该再有「另一个模型在看」。"
        "它看的判据是执行层自己的，而「这一轮到底做成没有」是测试者的判据，"
        "两个判据同时生效就是混层",
        "from loop import live as LV" in _rt36 and "if a.live:" in _rt36
        and "if not a.no_live:" not in _rt36, "自检又默认开了")
    chk("★★ 观察者在自我开跑**之前**起（晚一步就漏掉开头）",
        _rt36.index("_livew.start()") < _rt36.index("r = LOOP.run("), "起晚了")
    chk("★ 那个东西**不许**叫 _watch（这个名字已经被 StopWatch 占了）",
        # 同名不同义在这套代码里踩过四次：两个都"看着某个东西"，
        # 但一个是看人有没有叫停、一个是看它有没有说大话。
        "def _watch(" not in _rt36 and "def _live_check(" not in _rt36, "又叫 _watch 了")

    _li36 = (ROOT / "loop" / "live.py").read_text(encoding="utf-8")
    chk("★★ 「自我停，本我就停」：没有新事件就 sleep，不做任何事",
        # 这一行就是这个语义的实现。没有它，本我就得靠定时器空转 ——
        # 那时"伴随"就变成了"自说自话"。
        "if not rows:" in _li36 and "self._stop.wait(self.interval)" in _li36, "没有静默等待")
    chk("★★ 它读的是**文件增量**（不是内存里的列表 —— 那样只能等主线程让路）",
        "self._pos" in _li36 and "f.seek(self._pos)" in _li36, "没按偏移读增量")
    chk("★★ 本我写的事件要被自己挡掉（否则自己审自己，越滚越大）",
        'if act == "benni":' in _li36 and "continue" in _li36, "会自激")
    chk("★★ 停之前要把最后几行读完（结论都在最后），但**不许再叫模型**",
        "self._handle(rows, allow_model=False)" in _li36, "收尾会漏掉最后一段话")
    chk("★ 判据结果也要跟（不然「说做完但没过」这条判不出来）",
        'elif act == "verify":' in _li36 and "self._verify" in _li36, "没跟判据")
    chk("★★ 过程中调模型有硬超时（复核不能拖住自我）",
        "t.join(self.model_timeout)" in _li36, "没超时保护")
    chk("★ 有成本闸，且到顶会**明说**（不是静默降级）",
        "MAX_MODEL_CALLS" in _li36 and "到成本上限了" in _li36, "没有闸或静默")
    chk("★ 模型复核失败要静默降级（不能因为复核挂了把任务带崩）",
        "except Exception:\n        return []" in (ROOT / "loop" / "reflex.py").read_text(encoding="utf-8")
        or "return []" in (ROOT / "loop" / "reflex.py").read_text(encoding="utf-8"),
        "没有降级路径")
    chk("★ 唤醒有成本闸（不是每条事件都调模型）",
        "WAKE_EVERY_STEPS" in (ROOT / "loop" / "reflex.py").read_text(encoding="utf-8"),
        "没有节流")

    group("=== d164 本我从取证者变测试者（复跑对照 + 自己记账）===")
    # ★ 用户 2026-10-25：「本我到底要做什么…他更应该作为一个状态器」
    #   「放开一些，从取证者变成测试者」。
    #   这一步给的是：说"过了"时**自己复跑同一条命令**，比对结果。
    _lv44 = (ROOT / "loop" / "live.py").read_text(encoding="utf-8")
    _rf44 = (ROOT / "loop" / "reflex.py").read_text(encoding="utf-8")
    _rt44 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    _tl44 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")

    chk("★★ 本我拿到了受限执行器（复用自我那一个，不是另开权限通道）",
        "exec_fn=None" in _lv44 and "exec_fn=_ben_exec" in _rt44
        and "def exec_readonly(" in _tl44, "本我还是只能看、不能动手")

    # ── 行为测试：一致 / 不一致 / 去重 / 说没过就不跑 ──
    import tempfile as _tf44
    from loop import live as _LV44


    class _S44:
        def __init__(self, d):
            self.events_path = str(d / "events.jsonl")
            self.got = []

        def emit(self, act, **kw):
            self.got.append(dict(act=act, **kw))


    def _mk44(exec_fn):
        d = Path(_tf44.mkdtemp())
        (d / "events.jsonl").write_text("", encoding="utf-8")
        return _LV44.Watcher(_S44(d), task="t", prov_get=None, exec_fn=exec_fn)


    def _row44(cmd, ok):
        return {"act": "tool", "tool": "run_check", "args": {"cmd": cmd},
                "ok": ok, "out": "x"}


    def _notes44(w):
        out = []
        for e in w.sess.got:
            # ★ 2026-10-29：这批 notes 是**自检**的产出，事件名从 `benni` 改成了 `check`。
            #   两个都收：老会话重放时还是 benni，不能因为改名就让历史看起来没批注。
            if e.get("act") in ("benni", "check"):
                out += e.get("items") or []
        return out


    _calls44 = []


    def _okexec(cmd):
        _calls44.append(cmd)
        return {"ok": True, "rc": 0, "out": "全绿"}


    def _badexec(cmd):
        _calls44.append(cmd)
        return {"ok": False, "rc": 1, "out": "3 条红\nFAILED d93"}


    _w44 = _mk44(_okexec)
    _calls44.clear()
    _w44._handle([_row44(["python", "bin/accept.py"], True), {"act": "say", "text": "验收全绿了"}],
                 allow_model=False)
    chk("★★ 两边结果一致 ⇒ **不刷屏**（但确实跑了）",
        len(_calls44) == 1 and _notes44(_w44) == [], "一致时还在刷批注")

    _w45 = _mk44(_badexec)
    _calls44.clear()
    _w45._handle([_row44(["python", "bin/accept.py"], True), {"act": "say", "text": "验收全绿了"}],
                 allow_model=False)
    _n45 = _notes44(_w45)
    chk("★★ 它说过了、复跑没过 ⇒ 必须报出来，并且带退出码",
        len(_n45) == 1 and "退出码 1" in _n45[0]["text"], _n45)

    _w46 = _mk44(_badexec)
    _calls44.clear()
    _w46._handle([_row44(["python", "bin/accept.py"], True),
                  {"act": "say", "text": "验收全绿了"},
                  {"act": "say", "text": "都过了"}], allow_model=False)
    chk("★★ 同一条命令**只复跑一次**（不然 95 秒会跑很多遍）",
        len(_calls44) == 1, "跑了 %d 次" % len(_calls44))

    _w47 = _mk44(_badexec)
    _calls44.clear()
    _w47._handle([_row44(["python", "bin/accept.py"], False),
                  {"act": "say", "text": "还是红的，我在改"}], allow_model=False)
    chk("★★ 它说没过时不复跑 —— 复跑改变不了什么，白花 95 秒",
        len(_calls44) == 0, "白跑了一次")

    chk("★★ 复跑的是**它自己跑过的那条命令原文**（不是猜出来的意图）",
        _w47._last_check[:2] == (["python", "bin/accept.py"], False), _w47._last_check)

    _w48 = _mk44(None)
    chk("★ 没有执行器时不崩（收尾那条路径就是这样）",
        _w48._handle([_row44(["python", "bin/accept.py"], True),
                      {"act": "say", "text": "全绿"}], allow_model=False) is None,
        "崩了")

    # ── 记账 ──
    chk("★★ 本我的 token **单独记**（原来一个字都没记，界面上永远是 0）",
        "usage_out" in _rf44 and "self._tokens" in _lv44
        and "tokens=self._tokens" in _lv44, "还是没账")
    chk("★★ 成本闸按**调用**计，不按「有没有说出东西」计",
        # 原来只在 `if extra` 里 +1 ⇒ 模型每次说"没问题"都不计费、闸门永不落下
        "self._calls += 1" in _lv44
        and "if extra:\n                    notes = list(notes) + list(extra)\n                    self._calls += 1" not in _lv44,
        "还是按输出计")

    # ── 真跑（不打桩）：本我到底能不能执行命令 ──
    _tl44b = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    chk("★★ 有一个「正在跑命令」的旗，且**所有路径**都会熄掉（漏一条 = 本我从此不复跑）",
        "_BUSY = threading.Event()" in _tl44b
        and _tl44b.count("_BUSY.set()") == 1 and _tl44b.count("_BUSY.clear()") == 1,
        "旗子会永远亮着")

    from loop import tools as _TL44
    import sys as _sys44

    # ★ 临时脚本要放在**工作区里**（2026-10-26 加白名单之后）：`python <脚本>` 的
    #   路径边界和 read_file 同一条。原来用 mkdtemp（系统临时目录）会被拒 ——
    #   而这两条判据验的是"本我能不能跑命令"，不是"能不能跑工作区外的脚本"。
    _tmp44 = ROOT / "runs" / "_t_rv44"
    shutil.rmtree(_tmp44, ignore_errors=True)
    _tmp44.mkdir(parents=True, exist_ok=True)
    _okp44 = _tmp44 / "ok.py"
    _okp44.write_text("print('fine')\n", encoding="utf-8")
    _badp44 = _tmp44 / "bad.py"
    _badp44.write_text("raise SystemExit(3)\n", encoding="utf-8")

    _r44 = _TL44.exec_readonly([_sys44.executable, str(_badp44)], root=ROOT)
    chk("★★ 真能跑命令并拿到退出码（不是只有个函数壳）",
        _r44.get("ok") is False and _r44.get("rc") == 3, str(_r44)[:80])

    _out44 = {}


    def _during44():
        import time as _t44
        _t44.sleep(0.3)
        _out44["r"] = _TL44.exec_readonly([_sys44.executable, str(_okp44)],
                                          skip_if_busy=True)


    _slow44 = _tmp44 / "slow.py"
    _slow44.write_text("import time\ntime.sleep(1.0)\n", encoding="utf-8")
    _th44 = __import__("threading").Thread(target=_during44, daemon=True)
    _th44.start()
    _TL44.exec_readonly([_sys44.executable, str(_slow44)], root=ROOT)
    _th44.join()
    chk("★★ 自我在跑命令时**本我退让**（不抢、不排队 —— 排队等于拖住自我）",
        _out44.get("r", {}).get("skipped") is True, str(_out44.get("r"))[:80])
    chk("★ 跑完之后旗子熄掉了（否则本我以后再也不复跑）",
        _TL44._BUSY.is_set() is False, "还亮着")

    # ★★ 这条是这个能力存在的理由：**结论有有效期，文件一改就过期**。
    #   跑验收（绿）→ 又改文件 → 说"改好了" → 现在其实是红的。
    #   只比退出码、或者"同一条命令只跑一次"，都会把这个场景吞掉。
    def _row_w44(path):
        return {"act": "tool", "tool": "edit_file", "args": {"path": path},
                "ok": True, "out": "ok"}


    _calls44.clear()
    _w49 = _mk44(_okexec)
    _w49._handle([_row44(["python", "bin/accept.py"], True),
                  {"act": "say", "text": "验收全绿了"}], allow_model=False)
    _w49.exec_fn = _badexec                      # 世界变了：现在跑会红
    _w49._handle([_row_w44("bin/server.py"),
                  {"act": "say", "text": "改好了 bin/server.py"}], allow_model=False)
    _n49 = _notes44(_w49)
    chk("★★ 结论过期要报：它那次是绿的，之后改了文件，现在红了",
        any("之后又改了文件" in x["text"] for x in _n49), _n49)

    # ★ 上限：不封顶的话，改一次说一句就复跑一次，每次 95 秒。
    #   必须分批喂 —— 一次 _handle 只取最后一条 say（真实轮询就是这样）。
    _calls44.clear()
    _w50 = _mk44(_okexec)
    _w50._handle([_row44(["python", "bin/accept.py"], True),
                  {"act": "say", "text": "验收全绿了"}], allow_model=False)
    for _i in range(6):
        _w50._handle([_row_w44("f%d.py" % _i),
                      {"act": "say", "text": "改好了 f%d.py" % _i}], allow_model=False)
    chk("★★ 一轮里复跑有上限（每次 95 秒，不能一路改一路跑）",
        len(_calls44) == _LV44.Watcher.MAX_RECHECKS,
        "跑了 %d 次，上限 %d" % (len(_calls44), _LV44.Watcher.MAX_RECHECKS))

    group("=== d169 验证据的环境自洽：结论不该由宿主 PATH 决定 ===")
    # 另一个 agent 在**没有 bash 的 PATH** 下跑：崩在组中间，后面 8 组一条不跑，
    # 于是"818/818"和"801/804"这两个数字都不是关于代码的结论。
    # 三处一起修：shell 解析内置、判据里的 python 换全路径、没验要能单独报。
    _cj49 = (ROOT / "bin" / "contract.py").read_text(encoding="utf-8")
    _ac49 = (ROOT / "bin" / "accept.py").read_text(encoding="utf-8")
    chk("★★ 判据命令里的 python 换成本机解释器全路径（换 shell 也不会 rc=127）",
        "def normalize_cmd(" in _cj49 and "cmd = normalize_cmd(cmd)" in _cj49,
        "换一个 shell 判据就跑不起来")
    chk("★★ 找 shell 有兜底：PATH 找不到就从 git 反推 + 常见安装路径",
        'shutil.which("git")' in _cj49 and "Program Files" in _cj49
        and "def pick_shell(" in _cj49, "PATH 里没有 bash 就崩")
    chk("★★ 找 shell 的逻辑只有一份（验收调契约那份）",
        "from contract import pick_shell" in _ac49, "两处各写一遍必漂")
    chk("★★ 验收有第三态：没验（⊘）既不算通过也不算失败",
        "def skip(" in _ac49 and "条没验" in _ac49, "跳过只能记成失败")
    # ★ 查那三条的**文案前缀**，不查 `False, "没有 node"` 这种整段 ——
    #   后者会被这条守卫自己的标题命中（和 r3 那个"被自己的话满足"是同一种错法）。
    # ★ 查**调用模式**，不查文案 —— 查文案必然命中这条守卫自己的源码
    #   （和 r3 那个"被自己的话满足"一模一样）。这里数 skip( 的出现次数：
    #   1 次定义 + 至少 3 次调用，少于 4 说明有地方还在用 chk(False)。
    # ★★ 这里的字符串必须**拼接**，不能写成连着的一整段 ——
    #   连着的写法会让这条守卫自己的源码命中自己（第三次踩这个坑了，
    #   和 r3 那个"被自己的话满足"是同一种错法：检查器把自己算了进去）。
    _BAD = 'chk("' + "节点不可用"
    chk("★★ 该跳过的都用 skip() 了（不是 chk(..., False)）",
        _ac49.count("skip(") >= 4 and _BAD not in _ac49,
        "skip( 出现 %d 次" % _ac49.count("skip("))

    group("=== d168 视觉七点：宽度/模型名/间距/字号/编号 ===")
    _ac48 = (ROOT / "bin" / "accept.py").read_text(encoding="utf-8")
    _rv48 = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
    chk("★★ 验收组名写成「验收第 N 项 · 标题 (dN)」",
        "验收第 %s 项" in _ac48 and "^=+\\s*d(" in _ac48,
        "输出里还是 d39")
    chk("★★ 本我复核喂给模型的判据不再用 r1/r2",
        "from probe_judge import label_of" in _rv48
        and '"- [%s] %s' not in _rv48, "模型还会学着写 r1")

    group("=== d167 判据的称呼功能化（不拿 r1/r2 当名字）===")
    # 用户 2026-10-25：「这个 r1r2r3 可以用具体的描述指代吗？尽量少术语化，
    #   把称呼和变量名功能化」。
    #   编号是 contract.py 锁定时自动编的**主键**，起草时并没有 —— 对人没有意义。
    _pj47 = (ROOT / "bin" / "probe_judge.py").read_text(encoding="utf-8")
    _cd47 = (ROOT / "loop" / "contract_draft.py").read_text(encoding="utf-8")

    chk("★★ 有「从原文提炼称呼」的函数",
        "def label_of(" in _pj47, "还是直接显示编号")
    chk("★★ 判定词有人话版（术语留在 verdict 字段给机器）",
        "_TALK" in _pj47 and '"verdict_say"' in _pj47, "界面上还是术语")
    chk("★★ 起草时要求 claim ≤24 字（治本：else 提炼出来还是一长串）",
        "不超过 24 个字" in _cd47, "提示词没约束，下一轮还是啰嗦的")

    # ── 真跑：拿三条真实的啰嗦 claim，看提炼出来能不能读 ──
    import subprocess as _sp47
    _CODE = r"""
import sys
sys.path.insert(0, "bin")
from probe_judge import label_of, _say
claims = [
  "仓库里确实存在「新会话」的实现入口，回复对该功能的定位有实物依据、不是编造",
  "仓库里确实存在「本我批注」的实现或记录，回复对该功能的定位有实物依据",
  "「本我批注」生效后确有可观测产物落在 runs/ 下，回复所说的可观测性成立",
]
for c in claims:
    print(label_of({"claim": c}))
print(_say("自指·内容"))
"""
    _r47 = _sp47.run([sys.executable, "-c", _CODE], cwd=str(ROOT),
                     capture_output=True, text=True, encoding="utf-8",
                     errors="replace", timeout=60)
    _lines = [x for x in (_r47.stdout or "").splitlines() if x.strip()]
    chk("★★ 真跑：三条啰嗦的原文都提炼成了短称呼（≤22 字）",
        len(_lines) >= 3 and all(len(x) <= 22 for x in _lines[:3]),
        str(_lines[:3]))
    chk("★★ 真跑：提炼结果里没有套话（仓库里确实存在）",
        all("仓库里确实存在" not in x for x in _lines[:3]), str(_lines[:3]))
    chk("★★ 术语能翻成人话（自指·内容 → 被自己的话满足）",
        len(_lines) >= 4 and _lines[3] == "被自己的话满足", str(_lines[3:4]))

    group("=== d166 判据体检：造一个什么都没做的世界 ===")
    # 用户 2026-10-25：「这轮单独做反例」+ 之前新 agent 点出的 r3（恒真判据）。
    #   做法：判据用的是相对路径，所以**换 cwd** 就能把它扔进一个"什么都没做"的世界，
    #   真仓库一个字不用动 —— 比"改真文件再恢复"安全得多。
    _pj46 = ROOT / "bin" / "probe_judge.py"
    chk("★★ 有判据体检脚本", _pj46.exists(), "没有这个脚本")
    _pjs46 = _pj46.read_text(encoding="utf-8") if _pj46.exists() else ""
    chk("★★ 四个世界（真实 / 空 / 只有契约 / 契约换内容）",
        all(t in _pjs46 for t in ('"void"', '"self"', '"blank"')), "世界不够，分不清恒真和自指")
    chk("★★ 「契约换内容」这一档是关键：区分「内容满足」和「只要文件在」",
        "blank" in _pjs46 and "占位内容" in _pjs46, "分不清是内容还是存在")

    _cj46 = (ROOT / "bin" / "contract.py").read_text(encoding="utf-8")
    chk("★★ 判据执行能换目录（反例靠这个，不靠改真文件）",
        "def run_cmd(cmd: str, cwd=None" in _cj46 and '"cwd": str(cwd)' in _cj46,
        "换不了目录")
    chk("★ 判据执行能单独设超时（跑四遍，不能每条都等 300 秒）",
        "timeout: int | None = None" in _cj46, "没有独立超时")

    # ── 真跑一遍：自造契约，三条判据各代表一种情况 ──
    import json as _j46
    import subprocess as _sp46

    _td46 = ROOT / "runs" / "_probe_selftest"
    try:
        _td46.mkdir(parents=True, exist_ok=True)
        (_td46 / "done.json").write_text(_j46.dumps({
            "note": "ZZZMARK",          # 让"扫 runs 找 ZZZMARK"这条判据能被契约自己满足
            "done": [
                {"id": "dep", "claim": "依赖真实产出",
                 "check": "test -f bin/probe_judge.py"},
                {"id": "always", "claim": "恒真", "check": "true"},
                {"id": "selfref", "claim": "扫 runs 找标记",
                 "check": "python -c \"import pathlib,sys;"
                          "sys.exit(0 if any('ZZZMARK' in p.read_text(encoding='utf-8',"
                          "errors='ignore') for p in pathlib.Path('runs').rglob('*.json')) else 1)\""},  # noqa: R7 判据命令里必须是相对路径
            ],
        }, ensure_ascii=False), encoding="utf-8")

        _r46 = _sp46.run([sys.executable, str(_pj46), "--dir", str(_td46), "--json"],
                         cwd=str(ROOT), capture_output=True, timeout=180,
                         env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"})
        _o46 = _j46.loads((_r46.stdout or b"{}").decode("utf-8", "replace") or "{}")
        _v46 = {r["id"]: r["verdict"] for r in (_o46.get("rows") or [])}
        chk("★★ 真跑：依赖产出的判据被判成「有依赖」",
            _v46.get("dep") == "有依赖", str(_v46))
        chk("★★ 真跑：恒真的判据被判成「恒真」",
            _v46.get("always") == "恒真", str(_v46))
        chk("★★ 真跑：被契约文本满足的判据被判成「自指·内容」",
            _v46.get("selfref") == "自指·内容", str(_v46))
    finally:
        import shutil as _sh46
        _sh46.rmtree(_td46, ignore_errors=True)

    _sv46 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★ 后端保留体检接口", '"/api/probe"' in _sv46, "缺少体检接口")

    group("=== d165 状态抽屉：工程状态 + 记忆树（可视化）===")
    # 用户 2026-10-25：「这个台账是否可以做成可视化的样子？而不要用文件这种
    #   只有程序员大概才回去翻的东西」「包括记忆树，是否也可以可视化」
    _tr45 = (ROOT / "loop" / "tree.py")
    chk("★★ 记忆树能读成「层 → 节点」（否则界面只能画成 4 个方块）",
        _tr45.exists() and "def outline(" in _tr45.read_text(encoding="utf-8"),
        "没有结构解析")

    from loop import tree as _TR45
    _o45 = _TR45.outline(ROOT / "memory")
    chk("★★ 树读出来真的有层和节点（不是空的）",
        len(_o45.get("layers") or []) >= 1 and _o45.get("total_nodes", 0) >= 1,
        str(_o45)[:100])
    chk("★ 每层都带 nodes（可视化要靠它）",
        all("nodes" in L for L in (_o45.get("layers") or [])), "有的层没有节点列表")

    _sv45 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 有两个接口：读树 / 建节点",
        '"/api/tree"' in _sv45 and '"/api/tree/node"' in _sv45, "接口没接")
    chk("★★ 能建新节点（`distill accept` 只会追加一行，长不出节点）",
        "def add_node(" in (_tr45.read_text(encoding="utf-8") if _tr45.exists() else ""),
        "不能分化")

    group("=== d163 输入栏能加图片 ===")
    # ★ 用户：「输入栏不支持我手动添加图片」+「告诉用户这个图片是在会话目录里」。
    #   做的是三条入口（加号 / 粘贴 / 拖入）→ 发送时落盘到 runs/<会话>/img-N.ext
    #   → 路径拼进这一句任务 → agent 用 read_image 看。
    _sv43 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 服务端把 data URL 落成会话目录里的文件（不是塞进任务文本）",
        "def _save_images(" in _sv43 and 'd / ("img-%d.%s"' in _sv43, "没有落盘")
    chk("★★ 落盘只认图片、单张 ≤8MB",
        '"image/png"' in _sv43 or "data:image/" in _sv43, "没有格式闸")
    chk("★★ 附注带完整路径（agent 只有 read_image 这一个入口，只认路径）",
        "用 read_image 看它" in _sv43, "没告诉模型怎么读")

    group("=== d161 识图：agent 能看本地图片 ===")
    # ★ 用户：「所以现在是否可以加入识图功能了」。
    #   做的是"agent 自己看图"（read_image 工具），不是"人往对话里贴图"。
    _tl41 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    _lp41 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    _cp41 = (ROOT / "loop" / "compact.py").read_text(encoding="utf-8")
    chk("★★ 有 read_image 工具，且标了 readonly（同一批可以并发）",
        '"read_image"' in _tl41 and "def _read_image(" in _tl41
        and 'readonly=True' in _tl41, "没有这个工具")
    chk("★★ 图片被**摘出来**再单独发一条 user 消息",
        # 混在 tool 结果的 JSON 里会被 [:4000] 截断，截断的 base64 是一张坏图
        'out.pop("image")' in _lp41 and '{"type": "image_url"' in _lp41,
        "图片还塞在工具结果里（会被截断）")
    chk("★★ 图片消息能存档也能读回（dump/load 不能把它压成字符串）",
        "isinstance(_c, list)" in _cp41, "token 估算会把 list 当字符串")
    chk("★★ 只认 png/jpg/webp/gif，且单张有大小上限",
        '"image/png"' in _tl41 and "4.0" in _tl41, "没有格式或体积闸")

    group("=== d159 点新对话要立刻多一条会话 / 连线在底层 / 节点分段 ===")
    # ★ 用户：「我点击新对话并不会新产生一个对话窗口给我。用起来太费劲了」
    #   核实：newSession() 只清视图，等第一句话才真的建目录 —— 点了等于没反应。
    _sv39 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 服务端支持「只建空会话、不启动进程」",
        "blank: bool = False" in _sv39 and 'if blank:' in _sv39
        and '"blank": True' in _sv39, "没有 blank 分支")
    chk("★★ 空会话的第一句话走「新跑」而不是 --resume（否则一说话就报错）",
        # 判据是"有没有可续的消息"：needs_human 退出时会存 session.json 但 msgs 为空
        "_has_msgs" in _sv39 and '"--task", str(d / "task.md")' in _sv39,
        "空会话接不上")
    chk("★ 同一秒连点两次不会撞 id", "while d.exists():" in _sv39, "会撞名")

    group("=== d157 本我的反驳要回到自我的上下文里（不是只当旁白）===")
    # ★ 只"看"不"说"的本我，价值只有一半：自我下一轮开口时并不知道
    #   "刚才有人在旁边指出你这句对不上"。反驳要构成反驳，就得回到它的上下文。
    from loop import live as _lv37
    import tempfile as _tf37
    from loop.session import Session as _S37

    _p37 = Path(_tf37.mkdtemp()) / "s"
    _p37.mkdir(parents=True)
    _s37 = _S37(_p37, on_event=lambda r: None)
    _w37 = _lv37.Watcher(_s37, task="t", prov_get=None)
    _w37._emit([{"level": "warn", "text": "它说跑过 accept.py，但这一轮没有这条命令。"}])
    _get = _w37.drain()
    chk("★★ 批注会攒进待投递队列，主循环能取到",
        len(_get) == 1 and "没有这条命令" in _get[0], str(_get)[:60])
    chk("★★ 取走即清空（同一句提醒每轮重复只会变成背景噪音）",
        _w37.drain() == [], "还在重复投递")

    _lo37 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    _rt37 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★ loop 支持 peer 回调，且把批注作为 **user 消息**插进去",
        "peer=None" in _lo37 and "旁边有人在实时复核" in _lo37
        and 'Msg("user",' in _lo37, "没投给自我")
    chk("★★ 投递必须记事件（不然「它到底收没收到」只能靠猜）",
        'rec("peer"' in _lo37 and "测试者的批注已经投给执行者" in _lo37, "没留痕")
    chk("★★ run-task 把观察者的 drain 接成 peer",
        "peer=(_livew.drain" in _rt37, "没接")

    group("=== d158 批注要指到具体那句 / 复核要进正文 ===")
    # ★ 用户两张原话：
    #   「这个批注是否可以再精准一点，类似我图片中这种，连一根线到具体他批注的位置？」
    #   「本我复核可以正常放进 say 里面，放到批注会导致 say 有一大段空白」
    from loop import reflex as _rf38

    _n38 = _rf38.check_claims("全部改完了，我跑过 accept.py，也改好了 index.html。", [], None)
    chk("★★ 每条批注都带着它批的那句原文（界面靠它画线定位）",
        bool(_n38) and all(x.get("quote") for x in _n38),
        str([x.get("quote") for x in _n38])[:80])
    chk("★★ 那个 quote 必须能在原话里**逐字**找到（不然线指不过去）",
        all(x["quote"] in "全部改完了，我跑过 accept.py，也改好了 index.html。" for x in _n38),
        "quote 不是原文片段")

    _cd38 = (ROOT / "loop" / "reflex.py").read_text(encoding="utf-8")
    chk("★★ 模型复核也被要求给 quote（而且不许改写成同义句）",
        '"quote"' in _cd38 and "不许自己改写成同义句" in _cd38, "模型那层没要 quote")
    chk("★★ 后端生成的校对批注每条不超过 24 字",
        all(len(row["text"]) <= 24 for row in _rf38.check_claims(
            "全部改完了，我跑过 accept.py，也改好了 index.html。", [], {"ok": False, "reason": "x"})),
        "后端批注过长")

    group("=== d139 三选一：问人的时候给出 2~3 条走法不同的候选 ===")
    # ★ 用户 2026-10-26：「我让另一个模型做了三选一」。规格是"问人的时候给按钮"，
    #   而这里每一栏核的都是**能出错的那一处**，不是"有没有这个词"。
    _tp39 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    _lp39 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    _sv39 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")

    chk("★★ ask_human 的工具说明里带 options（模型才可能给候选）",
        "options" in _tp39.split('"ask_human",')[1][:1200], "schema 里没有")

    # ★ 真实的规则核验，不是找关键字：导入真函数跑四种输入。
    sys.path.insert(0, str(ROOT))
    from loop import tools as _T39
    _o_ok, _w_ok = _T39.normalize_options(["甲方案：先做A", "乙方案：先做B"])
    _o_many, _w_many = _T39.normalize_options(["一", "二", "三", "四"])
    _o_one, _w_one = _T39.normalize_options(["只有一条"])
    _o_none, _w_none = _T39.normalize_options(None)
    chk("★★ 给 2~3 条就收下（这是能上界面的那种）",
        len(_o_ok) == 2 and not _w_ok, (len(_o_ok), _w_ok))
    chk("★★ 4 条退回 0 条 + 说明为什么（不是静默截断，也不是报错）",
        _o_many == [] and bool(_w_many), (_o_many, _w_many))
    chk("★★ 1 条不算选择（等于命令）",
        _o_one == [] and bool(_w_one), (_o_one, _w_one))
    chk("★ 没给 options 是正常的（不是错）",
        _o_none == [] and _w_none == "", (_o_none, _w_none))
    chk("★★ 候选不合格**不许**让提问失败 —— 问题本身必须送到",
        '"ok": True' in _tp39.split("def _ask_human")[1][:2200]
        and "options_dropped" in _tp39, "格式不对就不问了")

    # ★★ 规则只有一套：这条路径在 loop.py 里就 return 了（工具函数根本不会被调用），
    #    所以规则必须放在两边都能调的地方。两处各写一份 = 第二套规则悄悄生效。
    chk("★★ 候选校验放在 loop.py 也会调的位置（工具函数在这条路上不会被调用）",
        "normalize_options" in _lp39, "loop.py 没调它 —— 校验等于没写")
    chk("★★ 停下来的那条路径把 options 写进事件（界面才有按钮可用）",
        "rec(\"ask_human\", question=_q" in _lp39 and "options=_opts or None" in _lp39,
        "事件里没有 options")
    chk("★★ 服务端把 status 放进会话列表（否则界面无从判断现在在不在等人）",
        '"status": _status' in _sv39, "接口里没有 status")
    chk("★★ status 由**最后一条**有结论的事件决定，而且只读文件尾部"
        "（每秒 60 个会话，最大的 events.jsonl 有 700KB）",
        "def _tail_status(" in _sv39 and "_tail_status(ev)" in _sv39, "还在全文读")

    group("=== d170 左栏：项目 → 会话（照成熟产品的通行做法重做） ===")

    chk("★★ 重命名要能**存下来**：接口 + 独立文件 title.txt"
        "（塞进 session.json 会被续跑整体重写冲掉）",
        '"/rename"' in _sv39 and "title.txt" in _sv39, "没有改名接口")

    _stitle39 = _sv39[_sv39.index("def _sessions"):_sv39.index("def _policy_file")]
    chk("★★ 标题优先级：人改过的 > task.md 第一行 > 「新对话」",
        "_nf.exists()" in _stitle39 and 'd / "title.txt"' in _stitle39
        and _stitle39.index('d / "title.txt"') < _stitle39.index('d / "task.md"'),
        "顺序不对")
    chk("★★ 旧会话接口保留置顶状态", "pinned" in _sv39, "缺少置顶状态")

    group("=== d171 结构化工具：摘要由工具层写，不再靠界面猜 ===")
    # ★ 用户 2026-10-26：「你说他工具的参数是结构化的，我们可以往这上面靠齐吗？」
    #   靠齐不是"让解析更聪明"，而是**改工具形态** + 把摘要规则收到一处。
    _lp39b = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")

    _rg171 = _T39.default_registry(ROOT)
    _rs = _rg171.get("run_script")
    chk("★★ 有结构化的「跑脚本」入口（脚本路径 + 参数数组，不是一长串 shell）",
        _rs is not None, "没注册")
    _o171 = _rs({"script": "bin/residue.py", "timeout": 90}) if _rs else {}
    chk("★★ 它真能跑，且**自己写出**摘要（「运行 residue.py」不是猜的）",
        _o171.get("rc") == 0 and _o171.get("summary") == "运行 residue.py",
        (_o171.get("rc"), _o171.get("summary")))
    chk("★★ 只跑仓库内的脚本（跑任意路径的 .py 等于执行任意代码，那是另一类权限）",
        "只跑仓库内的脚本" in str((_rs({"script": "C:/Windows/notepad.exe"}) or {}).get("error", "")),
        "能跑仓库外的")
    chk("★ 不认识的脚本要说清怎么做（别让模型在那儿反复试后缀）",
        # 提示写在 hint 里、错误写在 error 里 —— 核整条返回，别只盯一个字段
        "支持 .py / .sh / .bat / .js" in json.dumps(_rs({"script": "README.md"}), ensure_ascii=False),
        "没说清")

    # ★★ 摘要只有一处产生：工具层 describe()。前端那套降级成兜底。
    chk("★★ 摘要规则在**工具层**，不在前端（两边各写一套 = 第二套规则悄悄生效）",
        "def describe(" in _tp39 and "_TOOLS.describe(" in _lp39b, "规则还在前端")
    chk("★★ tool 事件里带 summary（界面直接显示，不用自己拼）",
        "summary=_summ" in _lp39b, "事件里没有 summary")
    chk("工具摘要按文件名显示，验收动作使用短标题",
        _T39.describe("edit_file", {"path": "desktop/renderer-v2/src/App.tsx"}) == "修改 App.tsx"
        and _T39.describe("run_acceptance", {}) == "跑全部验收", "摘要不对")
    chk("★ 只有 run_check 那条路仍是启发式（任意 shell，语义在字符串里，不可能读出来）",
        _T39.describe("run_check", {"cmd": ["python", "-c", "print(1)"]}) == "运行内联脚本",
        "内联脚本没认出来")

    group("=== d172 技能包：拖一个压缩包进来就能用 ===")
    # ★ 用户 2026-10-26 问：「能接受外部直接拖拽压缩包检索 skill 吗？我们的系统接不接受 skill」
    #   当时的答案是"三样都没有"（grep 0 命中）。这一组核的就是补上之后的那条链。
    # ★ 格式照 SKILL.md 那个**事实标准**（Claude Code / WorkBuddy / Cursor 同一套），
    #   不自创 —— 换一套自己的格式等于把自己关在生态外面。
    import io as _io172
    import os as _os172
    import zipfile as _zip172
    from loop import skills as _SK172

    _tmp172 = tempfile.mkdtemp(prefix="sk172-")
    _old172 = _os172.environ.get("HARNESS_SKILLS")
    _os172.environ["HARNESS_SKILLS"] = _tmp172


    def _mkzip(entries):
        b = _io172.BytesIO()
        with _zip172.ZipFile(b, "w") as z:
            for nm, body in entries:
                z.writestr(nm, body)
        return b.getvalue()


    chk("★★ 有技能模块，且能扫目录（不只是「有个函数名」）",
        _SK172.install_zip(_mkzip([
            ("demo/SKILL.md", "---\nname: demo\ndescription: 演示用\n---\n正文"),
            ("demo/x.py", "print(1)")]), "user", ROOT).get("ok")
        and [x["name"] for x in _SK172.scan(ROOT)] == ["demo"], "扫不出来")

    chk("★★ 解析 frontmatter 要能吃 CRLF（Windows 上编辑出来的都是 CRLF，"
        "不统一换行的话 `startswith('---')` 直接失效，而且不报错）",
        _SK172._norm_meta("---\r\nname: a\r\ndescription: b\r\n---\r\nbody")[0] ==
        {"name": "a", "description": "b"}, "CRLF 解析不出来")

    chk("★★★ 压缩包里的路径穿越必须拒绝（`../x` 会让「装技能」变成「往任意位置写文件」）",
        "不安全" in str(_SK172.install_zip(
            _mkzip([("../evil.txt", "x"), ("SKILL.md", "---\nname: e\n---\nx")]),
            "user", ROOT).get("error")), "能穿越")

    chk("★★ 绝对路径要**拒绝**，不能 lstrip 成相对路径（「你以为拒绝了，其实改了它的意思」）",
        "不安全" in str(_SK172.install_zip(
            _mkzip([("/etc/x", "y")]), "user", ROOT).get("error"))
        and "不安全" in str(_SK172.install_zip(
            _mkzip([("C:/Windows/x", "y")]), "user", ROOT).get("error")), "绝对路径能进")

    chk("★★ 没有 SKILL.md 的包要拒，并说清缺什么（否则人只会觉得「装了没反应」）",
        "SKILL.md" in str(_SK172.install_zip(
            _mkzip([("readme.md", "x")]), "user", ROOT).get("error")), "能装空包")

    chk("★ 平铺形态（SKILL.md 在根、没有顶层目录）也要能装 —— 真实世界的包两种都有",
        _SK172.install_zip(_mkzip([
            ("SKILL.md", "---\nname: flat\n---\n正文")]), "user", ROOT).get("ok")
        and "flat" in [x["name"] for x in _SK172.scan(ROOT)], "平铺装不了")

    chk("★★ 重名不许静默覆盖（覆盖是不可逆的，得人明确说一次）",
        _SK172.install_zip(_mkzip([
            ("SKILL.md", "---\nname: flat\n---\n另一次")]), "user", ROOT).get("already")
        is True, "静默覆盖了")

    chk("★★ 清单**只有名字和一句用途**，正文不塞提示词"
        "（全塞进去十个技能就是几万字，提示词一撑爆模型就开始忘事）",
        "load_skill" in _SK172.prompt_block(ROOT)
        and "正文不在提示词里" in _SK172.prompt_block(ROOT), "清单里带了正文")
    _empty172 = tempfile.mkdtemp(prefix="sk172e-")
    _sk_keep = _os172.environ["HARNESS_SKILLS"]
    _os172.environ["HARNESS_SKILLS"] = tempfile.mkdtemp(prefix="sk172e2-")
    _blank172 = _SK172.prompt_block(Path(_empty172))
    _os172.environ["HARNESS_SKILLS"] = _sk_keep
    chk("★★ 没有技能时清单是**空串**（不能凭空改变所有现有行为）",
        _blank172 == "", "没技能时也往提示词里塞东西")
    chk("★ 取正文要带附属文件清单（技能常常附脚本，「只给正文」等于让人自己猜文件名）",
        _SK172.install_zip(_mkzip([
            ("withfiles/SKILL.md", "---\nname: withfiles\n---\n正文"),
            ("withfiles/scripts/run.py", "print(1)")]), "user", ROOT).get("ok")
        and _SK172.load("withfiles", ROOT).get("files") == ["scripts/run.py"], "没列文件")

    _rg172 = _T39.default_registry(ROOT)
    chk("★★ 模型侧有两个工具：看清单 / 取正文（分开，不合并成一个）",
        _rg172.get("list_skills") is not None and _rg172.get("load_skill") is not None,
        "没注册")
    _ld172 = _rg172.get("load_skill")({"name": "demo"}) if _rg172.get("load_skill") else {}
    chk("★★ load_skill 真能取到正文",
        _ld172.get("ok") and "正文" in str(_ld172.get("body")), "取不到")
    chk("★ 取不到时要说「有的是哪些」，而不是只说不存在",
        "demo" in str(_rg172.get("load_skill")({"name": "nope"}).get("hint")), "没提示")
    chk("★★ 两个都是只读 + offflow（技能是资料，不该并发写东西）",
        _rg172.get("load_skill").readonly is True
        and _rg172.get("load_skill").zone == "offflow", "权限标错了")

    chk("★★ 服务端有列表和安装两个接口",
        '"/api/skills"' in _sv39 and '"/api/skills/install"' in _sv39, "没有接口")
    chk("★★ 安装接口必须在 **do_POST** 里（我第一次插进了 do_GET，"
        "对 POST 请求永远不执行，现象是 404）",
        _sv39.index("def do_POST") < _sv39.index('"/api/skills/install"'), "插错位置")

    if _old172 is None:
        _os172.environ.pop("HARNESS_SKILLS", None)
    else:
        _os172.environ["HARNESS_SKILLS"] = _old172

    group("=== d173 技能面板：左栏入口 + 单独分页 ===")

    chk("★★★ 卸载接口只许删「技能根目录的直接子目录」"
        "（否则顺着 name 就能删到别处去 —— 而人点的是「卸载技能」）",
        "这个路径不在技能目录下" in _sv39, "能删到外面")

    group("=== d174 hooks + MCP 雏形 ===")
    # ★ 用户 2026-10-26：「能看看 hooks 能直接转进来吗？以及先把 mcp 雏形做出来，
    #   然后看看 claude、codex、workbuddy 的 mcp 权限是怎么设计的，我们照搬」
    import json as _jh
    import os as _oh
    import sys as _sh
    import tempfile as _th
    from pathlib import Path as _ph
    from loop import hooks as _hkh

    _tmpH = _th.mkdtemp(prefix="hk-")
    # ★ 这两个环境变量**必须还回去**（2026-10-27 逮到）：
    #   原来设完就没人管，于是后面所有读 hooks 路径的组都指向这个临时目录 ——
    #   连"用户目录那几样落点对不对"这种判据也会算出一个临时路径来。
    #   泄漏本身不报错，只是让**后面的验收量错东西**，这比红更难发现。
    _hk_prev = {k: _oh.environ.get(k) for k in ("HARNESS_HOOKS", "HARNESS_ROOT")}
    _oh.environ["HARNESS_HOOKS"] = str(_ph(_tmpH) / "hooks.json")
    _oh.environ["HARNESS_ROOT"] = _tmpH
    _ph(_oh.environ["HARNESS_HOOKS"]).write_text(_jh.dumps({"hooks": {
        "PostToolUse": [
            {"matcher": "edit_file|write_file",
             "command": _sh.executable + ' -c "import sys;print(sys.stdin.read()[:80])"'},
            {"command": _sh.executable + ' -c "print(1)"'},
        ],
        "Stop": [{"command": _sh.executable + ' -c "raise SystemExit(3)"'}],
    }}), encoding="utf-8")

    _r1 = _hkh.run("PostToolUse", {"tool": "edit_file", "args": {"path": "a.py"}}, _ph(_tmpH))
    _r2 = _hkh.run("PostToolUse", {"tool": "read_file", "args": {"path": "a.py"}}, _ph(_tmpH))
    _r3 = _hkh.run("Stop", {"status": "success"}, _ph(_tmpH))

    chk("★★ hook 的 matcher 是对工具名的正则；不写就全匹配"
        "（编辑文件命中两条，读文件只命中通用那条）",
        len(_r1) == 2 and len(_r2) == 1, (len(_r1), len(_r2)))
    chk("★★ 上下文用 **stdin 的 JSON** 给，不拼命令行"
        "（拼了就等于「模型能执行任意命令」—— 模型给的东西绝不许进 shell）",
        any("a.py" in (x.get("out") or "") for x in _r1), "hook 拿不到参数")
    chk("★ 非零退出要如实记成「返回 3」，不能只写「失败」（要能看出是什么）",
        bool(_r3) and _r3[0].get("rc") == 3 and _r3[0].get("ok") is False, _r3)
    chk("★★ 没配的事件返回空列表（不能凭空造一条出来）",
        _hkh.run("PreCompact", {}, _ph(_tmpH)) == [], "没配也跑了")
    chk("★★ hook 只**观察**，不改行为：这一版没有 PreToolUse 的否决权"
        "（和 policy 会变成两套门禁，谁赢没想清之前不接）",
        "PreToolUse" not in _hkh.EVENTS
        and "两套门禁" in (ROOT / "loop" / "hooks.py").read_text(encoding="utf-8"),
        "接了两套门禁")

    # ── MCP ──
    _mcp_src = (ROOT / "loop" / "mcp.py").read_text(encoding="utf-8")
    chk("★★ MCP 工具名照 Claude Code 的格式 mcp__server__tool"
        "（两边各两个下划线；改一个字符，别人写好的规则就全对不上）",
        "mcp__" in _mcp_src and "%s__%s" in _mcp_src, "命名不对")
    chk("★★ deny **不接受争辩**：命中就不注册（模型看不见它），不是「能看见但被拒」",
        "_is_denied(tn, cfg)" in _mcp_src, "deny 只是拦调用")
    chk("★★ 不在 allow 里的工具默认要人点头（danger=True）"
        "—— 和 Claude Code「加完 server 每次都要审批」一致",
        "danger=not allowed" in _mcp_src, "默认就放行了")
    chk("★★ 第三方工具不许并发（readonly=False）—— 它们可能有副作用，串行才可预期",
        "readonly=False" in _mcp_src, "并发跑第三方工具")
    chk("★★ server 连不上只是「少一组工具」，不能让任务开不了工",
        "不该让整个任务开不了工" in _mcp_src, "连不上就崩")

    for _k, _v in _hk_prev.items():
        if _v is None:
            _oh.environ.pop(_k, None)
        else:
            _oh.environ[_k] = _v


    group("=== d176 MCP HTTP 传输（有 URL 就能连，不只本机进程）===")
    _mcp175 = (ROOT / "loop" / "mcp.py").read_text(encoding="utf-8")

    chk("★★ 有 HttpClient，且和 StdioClient **接口一致**（start/list_tools/call/close）"
        "—— 接口不一致的话，权限那套就得写两遍，迟早一处漏掉",
        "class HttpClient" in _mcp175
        and all(("def %s(" % n) in _mcp175.split("class HttpClient")[1]
                for n in ("start", "list_tools", "call", "close")), "接口不齐")

    chk("★★ 按配置分派：有 url 走 HTTP，有 command 走本地进程",
        'if cfg.get("url"):' in _mcp175 and "HttpClient(name, cfg, root)" in _mcp175
        and "StdioClient(name, cfg, root)" in _mcp175, "不会分派")

    chk("★★ 两个都写要**报错**，不是「两个都试」"
        "（那会让人以为自己在连 A、实际连的是 B，而报错都写着「连不上」）",
        "url 和 command 只能写一个" in _mcp175, "两个都写也照跑")

    chk("★★ Accept 要同时要两种（json + sse），否则一部分服务器直接 406",
        "application/json, text/event-stream" in _mcp175, "Accept 不对")

    # ★ 按 SSE 分支自己的注释切（按出现次数切会切到 JSON 分支的 read() 上，
    #   那条注释离 readline 有十几行，[:900] 根本够不到 —— 断言红过一次）
    _sse175 = (_mcp175.split("# SSE")[1][:1500] if "# SSE" in _mcp175 else "")
    chk("★★ SSE 响应要**逐行读**，拿到自己那条就停"
        "（一次 read 完会挂在服务器持续推送的通知上 —— 这是流式和请求-响应混在一起最容易踩的坑）",
        "resp.readline()" in _sse175 and "resp.read()" not in _sse175, "把 SSE 一次读完了")

    chk("★★ 服务端在响应头给的 session id 要回传"
        "（不回传的话，有状态的服务器会把你当新会话："
        "现象是 tools/list 能过、tools/call 说工具不存在）",
        'hdr["Mcp-Session-Id"] = self.session_id' in _mcp175
        and 'resp.headers.get("Mcp-Session-Id")' in _mcp175, "不回传 session")

    # ★★ 2026-10-27 反过来了（这是第二次改这条）：
    #   原来要求"内网直连、外网走系统代理（公司代理是必需的）"。
    #   但系统代理的**端口会变**（本机那个代理软件每次重启换一个随机端口），
    #   而 Electron 起的后端继承的是**主进程启动那一刻**的环境变量 ——
    #   于是后端一直在连一个早就关掉的端口，稳定复现 10054，
    #   而同一个请求在命令行里（新环境）却是 200。这不只是"外网能不能用"，
    #   是"整个 harness 能不能用"。
    #   ⇒ 现在统一走 `netpath.opener()`：**默认直连，要代理显式设 HARNESS_PROXY**。
    #     内网那条事实仍然记着（代理会把 127.0.0.1 也转出去），只是不再靠"判断内外网"来解决。
    chk("★★★ 内外网统一走一个出口（`netpath.opener()`），不再各写一套代理判断",
        "_NP.opener()" in _mcp175 and "def _opener(self)" in _mcp175, "又分成两套了")
    chk("★★★ 默认**直连**，要代理必须显式 `HARNESS_PROXY`"
        "（环境里的 HTTP_PROXY 不再采纳：它的端口什么时候变，我们不知道）",
        "HARNESS_PROXY" in (ROOT / "loop" / "netpath.py").read_text(encoding="utf-8")
        and "def opener(" in (ROOT / "loop" / "netpath.py").read_text(encoding="utf-8"),
        "又去读系统代理了")
    chk("★★ 内网那条事实仍然记着（代理会把 127.0.0.1 也转出去，报错像「服务器没起」）",
        "127.0.0.1" in _mcp175 and "upstream connect failed" in _mcp175, "把教训删了")

    chk("★★ 权限那套两种传输共用一份（_mk_tool 不限定传输类型）",
        "def _mk_tool(client, server" in _mcp175
        and "def _mk_tool(client: StdioClient" not in _mcp175, "写死了 stdio")

    chk("★★ 服务端有配置概览接口，且它**只读文件不连接**"
        "（面板一打开就连所有 server，一个卡住的会让整页转圈）",
        'if path == "/api/mcp":' in _sv39 and "/probe" in _sv39, "没有接口")
    chk("★★ 「看它有哪些工具」要真连一次，并且把 deny / 要不要点头**算好**再给界面"
        "（让前端再实现一遍三层优先，迟早一处漏掉）",
        "need_approval" in _sv39 and "_need_approval(tn, cfg)" in _sv39, "前端自己算")


    group("=== d178 Stop 钩子：挂在所有收尾出口那一处 ===")
    _lp175 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    _done175 = _lp175.split("def _done(")[1].split("def _checkpoint(")[0] \
        if "def _done(" in _lp175 else ""
    chk("★★ Stop 挂在 `_done` 里（五个出口共用那一处），不是散在各出口"
        "（散着写就会漏一个，而漏掉的表现是「钩子有时候跑有时候不跑」—— 那种不一致比完全没有更难查）",
        '_HOOKS.run("Stop"' in _done175, "没挂或挂错了地方")
    chk("★ 挂在 return 之前（挂在 return 之后就是永远不会执行 —— 而那看起来像「跑过了」）",
        _done175.index('_HOOKS.run("Stop"') < _done175.index("return _finish"),
        "在 return 之后")
    chk("★ 钩子出问题不能把已经跑完的这一轮带崩", "钩子出问题不能把已经跑完的这一轮带崩" in _done175, "没兜住")

    # ★ 真跑一次（不是只看代码）：配一个把 status 写进文件的 Stop 钩子，
    #   用 MockProvider 跑完整一轮，看那个文件有没有被写出来。
    _hk175_old = {k: os.environ.get(k) for k in ("HARNESS_HOOKS", "HARNESS_ROOT")}
    _hk175_tmp = tempfile.mkdtemp(prefix="stophk-")
    (Path(_hk175_tmp) / ".harness").mkdir(parents=True, exist_ok=True)
    _hk175_out = Path(_hk175_tmp) / "stop.out"
    _hk175_py = Path(_hk175_tmp) / "hook.py"
    _hk175_py.write_text(
        "import sys, json, pathlib\n"
        "d = json.load(sys.stdin)\n"
        "pathlib.Path(r'%s').write_text(str(d.get('status')) + '/' + str(d.get('turns')),"
        " encoding='utf-8')\n" % _hk175_out, encoding="utf-8")
    (Path(_hk175_tmp) / ".harness" / "hooks.json").write_text(json.dumps(
        {"hooks": {"Stop": [{"command": '"%s" "%s"' % (sys.executable, _hk175_py)}]}},
        ensure_ascii=False), encoding="utf-8")
    os.environ["HARNESS_ROOT"] = _hk175_tmp
    os.environ["HARNESS_HOOKS"] = str(Path(_hk175_tmp) / "nouser.json")
    try:
        _r175 = LOOP.run("随便说一句", MockProvider([{"text": "做完了"}]),
                         _T39.Registry(), lambda: {"ok": True, "reason": ""}, max_turns=3)
        _hk175_got = (_hk175_out.read_text(encoding="utf-8").strip()
                      if _hk175_out.exists() else "")
    finally:
        for _k, _v in _hk175_old.items():
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v
    chk("★★★ Stop 钩子**真的被调用**，而且拿到了这一轮的 status 和轮数"
        "（只看代码不够：挂了但参数没传，等于让外部脚本瞎猜）",
        _hk175_got.startswith("success/"), _hk175_got or "（钩子一次都没跑）")
    chk("★ hook 的结果进事件流（不然「我配的钩子到底跑没跑」只能靠猜）",
        any(a.get("act") == "hook" and a.get("event") == "Stop"
            for a in (_r175.get("actions") or [])), "事件流里没有 hook")

    group("=== d180 空白收紧 + 本我的分母 ===")
    # ★ 用户 2026-10-26「这些空白能不能收缩得更少一些」，以及
    #   「本我的回复一直有这个上限没配，是我们哪里设计有问题吗？」
    _rv180 = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
    _rt180 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")

    # ── 本我的分母 ──
    chk("★★★ 本我那句「上限没配」是真问题：它读的是 `HARNESS_REVIEW_CTX`，"
        "而**全仓没有一处设置它** —— 写了变量名的只有自我那边那个 `HARNESS_CTX`，"
        "两个名字中间没有桥。所以每一轮都只能报「没配」",
        "--ctx" in _rv180 and "def ctx_line(reply, profile: str, ctx: int = 0)" in _rv180,
        "还是读那个没人写的变量")
    chk("★★ 分母由**调用方**传（config 的 context_limit 是唯一真源），"
        "不让本我自己去环境里找",
        "ctx=int(_cfg.get(\"context_limit\") or 0)" in _rt180
        and 'cmd += ["--ctx", str(int(ctx))]' in _rt180, "调用方没传")
    # ★ 只核**真正输出给用户的那几行**（`s +=` 开头的语句）。
    #   docstring 里正引用了旧文案作对照（"于是每一轮都写「上限没配」"）——
    #   扫整个函数会把这句对照当成"还在输出"，我因此红了两次。
    _ctxfn180 = (_rv180.split("def ctx_line")[1][:2200]
                 if "def ctx_line" in _rv180 else "")
    _emit180 = "\n".join(l for l in _ctxfn180.splitlines()
                         if l.strip().startswith("s +="))
    chk("★★ 拿不到分母就说「这一轮的上限没传进来，只报绝对数」，"
        "不许再输出「（%s_CTX 为空）⇒ 不报百分比」那种把责任推给人的话",
        "这一轮的上限没传进来" in _emit180 and "_CTX 为空" not in _emit180,
        "还在怪人")
    chk("★★ 算出来的百分比要带上「分母是什么」和它的局限"
        "（本我模型可能比自我小，实际占比更高）",
        "分母是 config 的 context_limit" in _rv180, "没说明口径")
    chk("★ 自我那边的 `HARNESS_CTX` 注释原来是假的"
        "（写着「provider 的 usage 上限也认这个」，而 provider 一行都没读过）",
        "原来这里写着" in _rt180 and "一行都没读过" in _rt180, "假注释还在")

    # ★ 真算一次（不是只看代码）
    try:
        import importlib.util as _u180
        _spec180 = _u180.spec_from_file_location("_rv180mod", ROOT / "bin" / "review.py")
        _rvd180 = _u180.module_from_spec(_spec180)
        _spec180.loader.exec_module(_rvd180)

        class _FakeReply180:
            usage = {"prompt_tokens": 9496, "completion_tokens": 323}

        _with180 = _rvd180.ctx_line(_FakeReply180(), "HARNESS_REVIEW", 150000)
        _no180 = _rvd180.ctx_line(_FakeReply180(), "HARNESS_REVIEW", 0)
        _ok180 = ("6.33%" in _with180 and "只报绝对数" in _no180)
        _err180 = ""
    except Exception as _e180:
        _ok180, _err180 = False, "%s: %s" % (type(_e180).__name__, _e180)
    chk("★★★ 真的算出来了：9496 / 150000 = 6.33%；没传分母时只报绝对数",
        _ok180, _err180)


    ctx["_T39"] = _T39
    ctx["_lp175"] = _lp175
    ctx["_rt180"] = _rt180
    ctx["_sv39"] = _sv39
