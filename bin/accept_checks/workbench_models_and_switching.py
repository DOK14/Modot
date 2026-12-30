#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Acceptance checks: Portable session export, retry recovery, context/model panels, permissions, and session switching (d183-d185 part 1)."""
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

MODULE_NAME = 'workbench_models_and_switching'
CONTINUES_GROUP = ''
GROUPS: tuple[str, ...] = (
    '=== d183 整份现场能带走 + 重试真的还能救回来 ===',
    '=== d184 上下文面板 + 模型清单（用户：能看到记忆占多少，模型能配）===',
    '=== d185 做减法：流里只留「谁说了什么」===',
    '=== d184 权限档位能直接选 + 模型收进浮窗（2026-10-27）===',
    '=== d185 会话切换的三处串台（2026-10-27）===',
)


def run_checks(ctx: dict[str, Any] | None = None) -> None:
    if ctx is None:
        ctx = {}
    ensure_repo_on_syspath()
    import os
    group("=== d183 整份现场能带走 + 重试真的还能救回来 ===")
    # ★ 用户 2026-10-27「接着做」= 数据导出/备份迁移。
    #   顺带逮到一个真 bug：重试时复用同一个 Request，走代理时第二次起必然 405
    #   ——「重试」在第一次失败之后就是废的。两件一起挂在这里。

    # ── 一、备份：清单点的是真东西 ──
    from loop import backup as _B183
    _bk = (ROOT / "loop" / "backup.py").read_text(encoding="utf-8")
    _sv = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")

    chk("★★★ 会话目录按「里面有什么」认（`events.jsonl` / `task.md`），不按名字认",
        "_run_dirs" in _bk and '"events.jsonl" in names' in _bk,
        "还是按名字猜")
    chk("★★★ 反例回归：清单里**不许**出现 `runs/sessions`"
        "（那个目录根本不存在；照它导，用户的全部会话会被静静漏掉）",
        not any(it[0] == "runs/sessions" for it in _B183.DATA_ITEMS),
        [it[0] for it in _B183.DATA_ITEMS])
    chk("★★★ 默认**不带钥匙**（`api-token` 不在默认清单里）",
        not any(f["rel"] == "api-token" for f in _B183.plan()["files"]),
        "默认就装进去了")
    chk("★ 明说要带才带", any(f["rel"] == "api-token"
                              for f in _B183.plan(with_secrets=True)["files"]),
        "with_secrets 也不带")
    chk("★★ 备份包自己也在排除表里（否则一层套一层，越导越大）",
        any(k == "runs/backups" for k, _w in _B183.SKIP), [k for k, _w in _B183.SKIP])
    chk("★★★ 还原**不给接口**：它覆盖整份现场，只能由人在终端里按"
        "（给它 HTTP 入口 = 给 agent 一条换掉自己脚下地板的路）",
        "import backup" not in _sv and ".restore(" not in _sv, "server 里能调还原")

    # ★ 用户目录那几样不在数据根下 —— 只导数据根的话，新机器上"什么都不记得、
    #   什么都要重新批"。这里要的是"和模块自己算的一致"：两处各拼一次路径，
    #   换形态时必有一处指错（`runs/sessions` 就是这么错的）。
    from loop import grants as _G183, habits as _H183, baseline as _BL183
    from loop import models as _MD183, mcp as _MC183, hooks as _HK183

    _pairs183 = {
        ".harness/grants.jsonl": _G183.path(),
        ".harness/HABITS.md": _H183.path(),
        ".harness/habits.json": _H183.index_path(),
        ".harness/baseline-hits.jsonl": _BL183.hits_path(),
        ".workbuddy/harness/models.json": _MD183.path(),
        ".harness/mcp.json": _MC183._cfg_path(),
        ".harness/hooks.json": _HK183._user_path(),
    }
    _mis183 = [(rel, str(p), str(_B183._abs({"root": "home", "rel": rel})))
               for rel, p in _pairs183.items()
               if str(p) != str(_B183._abs({"root": "home", "rel": rel}))]
    chk("★★ 用户目录那几样的落点与各模块自己算的**完全一致**"
        "（两处各拼一次，换形态时必有一处指错）", not _mis183, _mis183[:2])

    try:
        _pb = subprocess.run([sys.executable, "tools/_t_backup.py"], cwd=str(ROOT),
                             capture_output=True, timeout=300,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ob = (_pb.stdout or b"").decode("utf-8", "replace")
        _eb = (_pb.stderr or b"").decode("utf-8", "replace")
        if _pb.returncode != 0:
            (ROOT / "runs" / "_probe_backup.out").write_text(
                _ob + "\n=== STDERR ===\n" + _eb, encoding="utf-8")
        chk("★★★ 真跑备份探针：清单认对会话 / 打码生效 / 包被改过就红 / "
            "`../` 与 `~/.ssh` 一律拒收 / 覆盖前留底",
            _pb.returncode == 0 and "全部通过" in _ob, (_eb or _ob)[-300:])
    except Exception as _e183:
        chk("★★★ 真跑备份探针", False, "%s: %s" % (type(_e183).__name__, _e183))

    # ── 二、重试：建 Request 这件事必须在循环**里面** ──
    # ★ 机制判据（不搜字面量）：走代理时 urllib 会**就地改写** Request，
    #   复用第二次起就是往代理发畸形请求（实测 200/200/405）。
    #   所以判"那次 `self._request(...)` 调用是不是落在 for 重试循环里"。
    _pv = ast.parse((ROOT / "loop" / "provider.py").read_text(encoding="utf-8"))


    def _req_in_loop(fn_name):
        """这个函数里所有 `self._request(...)` 是否都发生在 For 循环体内部。

    ★ 要遍历**所有**同名函数，不能取第一个（2026-10-27 踩到）：
      `chat` 在基类 `Provider` 里也有一个（空实现），`MockProvider` 里还有一个。
      取第一个只会量到一个根本不发请求的函数，判据于是一直"过"，直到哪天
      真实现被人挪出循环，也还是"过"。
      同名函数里**没调 `_request` 的跳过**；一个都没调到才算 None。
    """
        seen = []
        for node in ast.walk(_pv):
            if isinstance(node, (ast.FunctionDef,)) and node.name == fn_name:
                calls = [x for x in ast.walk(node) if isinstance(x, ast.Call)
                         and getattr(x.func, "attr", "") == "_request"]
                if not calls:
                    continue
                inside = set()
                for f in [s for s in ast.walk(node) if isinstance(s, ast.For)]:
                    for x in ast.walk(f):
                        if (isinstance(x, ast.Call)
                                and getattr(x.func, "attr", "") == "_request"):
                            inside.add(id(x))
                seen.append(all(id(c) in inside for c in calls))
        return all(seen) if seen else None


    _c183 = _req_in_loop("chat")
    _s183 = _req_in_loop("chat_stream")
    chk("★★★ 非流式：`Request` 建在重试循环**里面**"
        "（建在外面的话，第一次失败之后重试全是废的，而人看到的是 405）",
        _c183 is True, _c183)
    chk("★★★ 流式：同上", _s183 is True, _s183)

    try:
        _pr = subprocess.run([sys.executable, "tools/_t_provider_retry.py"],
                             cwd=str(ROOT), capture_output=True, timeout=300,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _orr = (_pr.stdout or b"").decode("utf-8", "replace")
        _err = (_pr.stderr or b"").decode("utf-8", "replace")
        if _pr.returncode != 0:
            (ROOT / "runs" / "_probe_retry.out").write_text(
                _orr + "\n=== STDERR ===\n" + _err, encoding="utf-8")
        if "SKIP" in _orr:
            skip("★★★ 真跑重试探针（没有可用的模型配置）", "探针自报 SKIP")
        else:
            chk("★★★ 真跑重试探针：第 1 次失败之后，第 2 次能救回来（本机代理在也没事）",
                _pr.returncode == 0 and "全部通过" in _orr,
                (_err or _orr)[-300:])
    except Exception as _e183b:
        chk("★★★ 真跑重试探针", False, "%s: %s" % (type(_e183b).__name__, _e183b))

    # ── 三、判不了的时候往哪边倒 ──
    _pol_tree = ast.parse((ROOT / "loop" / "policy.py").read_text(encoding="utf-8"))
    # ★ 只查**异常分支**里返回了什么。函数结尾的 `return ""` 是正常的（= 没问题），
    #   连它一起禁掉的话，判据本身就永远红 —— 第一版就是这么写错的。
    _crit_bad = None
    for _n in ast.walk(_pol_tree):
        if isinstance(_n, ast.FunctionDef) and _n.name == "_critical":
            for _h in [x for x in ast.walk(_n) if isinstance(x, ast.ExceptHandler)]:
                for _r in [x for x in ast.walk(_h) if isinstance(x, ast.Return)]:
                    if isinstance(_r.value, ast.Constant) and _r.value.value == "":
                        _crit_bad = _r.lineno
    chk("★★★ 关键位置判定**算不出真实路径时必须给理由**，异常分支不许返回空串"
        "（空串的语义是「没问题」，「判不了」被当成「没问题」就是放行）",
        _crit_bad is None, "第 %s 行又变回放行了" % _crit_bad)

    _acc_tree = ast.parse((ROOT / "bin" / "accept.py").read_text(encoding="utf-8"))
    _skipped_as_pass = []
    for _n in ast.walk(_acc_tree):
        if isinstance(_n, ast.Call) and getattr(_n.func, "id", "") == "chk" and len(_n.args) >= 2:
            for _sub in ast.walk(_n.args[1]):
                if (isinstance(_sub, ast.Compare)
                        and any(isinstance(_o, ast.In) for _o in _sub.ops)
                        and any(isinstance(_c, ast.Constant) and _c.value == "SKIP"
                                for _c in _sub.comparators)):
                    _skipped_as_pass.append(_n.lineno)
    chk("★★★ 探针自报 `SKIP` 不许算成通过（「没验」混进「全绿」里，"
        "最绿的那天就是验得最少的那天）", not _skipped_as_pass, _skipped_as_pass[:4])

    group("=== d184 上下文面板 + 模型清单（用户：能看到记忆占多少，模型能配）===")
    # ★ 用户 2026-10-27：「凭据文件可以配置化吗」「上下文能不能像这样点开看比例」
    from loop import context as _C184
    from loop import models as _M184
    from loop.provider import Msg as _Msg184

    # ── 一、拆账：记忆不许被算两次 ──
    _msgs184 = [
        _Msg184("system", "你是执行者。" * 20),
        _Msg184("user", "把这件事做了"),
    ]
    _charter184 = "## L1.判据\n" * 200
    _d184 = _C184.measure(_msgs184, tools=[], charter_text=_charter184, cap_tokens=100000)
    _by184 = {x["k"]: x for x in _d184["segs"]}
    chk("★★★ 记忆单独一格，且**不从系统提示词里扣**（charter 是插成一条消息，不是拼进系统）",
        _by184["memory"]["tokens"] > 0 and _by184["system"]["tokens"] > 0,
        (_by184["memory"]["tokens"], _by184["system"]["tokens"]))
    chk("★★★ 记忆不许在「对话消息」里再算一遍（重复计数会让两个数都不可信）",
        _by184["messages"]["tokens"] < 20, _by184["messages"]["tokens"])
    chk("★★ 六项占比加起来 ≈ 100（少一项就是有人被漏掉了）",
        abs(sum(x["pct"] for x in _d184["segs"]) - 100) <= 0.6,
        sum(x["pct"] for x in _d184["segs"]))
    chk("★★ 分母是**窗口**不是压缩阈值（拿阈值当分母，22% 会被显示成 37%）",
        _d184["budget_tokens"] == 100000 and abs(_d184["pct"] - 100.0 * _d184["used_tokens"] / 100000) < 0.1,
        (_d184["budget_tokens"], _d184["pct"]))

    # MCP 从工具 schema 里按前缀切，不另估
    _tools184 = [{"type": "function", "function": {"name": "read_file", "description": "x" * 100}},
                 {"type": "function", "function": {"name": "mcp__fake__echo", "description": "y" * 100}}]
    _d2 = _C184.measure(_msgs184, tools=_tools184, charter_text="", cap_tokens=1000)
    _b2 = {x["k"]: x for x in _d2["segs"]}
    chk("★★「连接器及 MCP」是从工具 schema 里按 `mcp__` 前缀切出来的（不另估一份）",
        _b2["tools"]["tokens"] > 0 and _b2["mcp"]["tokens"] > 0,
        (_b2["tools"]["tokens"], _b2["mcp"]["tokens"]))

    # 反例：skills 按调用 id 归，不按内容猜
    _sk184 = [
        _Msg184("assistant", "", tool_calls=[{"id": "c9", "function":
                 {"name": "load_skill", "arguments": "{}"}}]),
        _Msg184("tool", "技能正文" * 50, tool_call_id="c9"),
    ]
    _d3 = _C184.measure(_msgs184 + _sk184, tools=[], charter_text="", cap_tokens=1000)
    _b3 = {x["k"]: x for x in _d3["segs"]}
    chk("★ `load_skill` 的返回算「技能」，不算「对话消息」",
        _b3["skills"]["tokens"] > 0, _b3["skills"]["tokens"])

    # ── 二、量的是「发出去的那一份」，不是事后重算 ──
    _loop184 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    _sv184 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    _sv_tree184 = ast.parse(_sv184)
    _ctx_branch = _sv184.split('if path == "/api/context":')[1].split('if path == "/api/skills":')[0]
    chk("★★★ 接口**只读快照**，不在服务端现算（现算就是第二套口径，"
        "注入了没有、工具死了几个都要重判一遍）",
        "_CTX.read(" in _ctx_branch and "_CTX.measure(" not in _ctx_branch, "接口在自己算")
    chk("★★★ `loop` 在发送前把构成写下来，而且用**注入前**的 msgs"
        "（传注入后的会让记忆被算两次）",
        "CTX.write(" in _loop184 and "CTX.write(getattr(session, \"dir\", None), msgs" in _loop184,
        "传的不是注入前那份")
    chk("★★★ 会话 id 只当目录名用：`..` / 分隔符一律拒（否则能顺着读别处）",
        '".." in _sid' in _ctx_branch, "没校验")
    chk("★★ 会话有两种落法，接口两种都试过（只认一种 ⇒ 另一种永远「没有上下文」）",
        '_base / "sessions" / _sid' in _ctx_branch and '(_base, _base / "sessions")' in _ctx_branch,
        "只扫了一层")

    # ── 三、模型清单：要回名字，绝不回 key ──
    # ★ 判据不能搜 `"api_key"` 这个字面量（第一版就这么写的，然后永远红）：
    #   probe 的**参数名**就叫 api_key，源码里当然有它。
    #   要判的是"这把 key 会不会跟着返回值出去"。拿一把一次性的假 key 试，
    #   而且专门走**失败路径** —— 错误消息里夹带凭据是最常见的那种泄露。
    _FAKE184 = "sk" + "-" + ("Zq9_" * 8)
    _r184k = _M184.probe(base_url="http://127.0.0.1:9/v1", api_key=_FAKE184, timeout=2)
    chk("★★★ 拉模型清单时，key 不许跟着返回值出去（失败路径尤其要看）",
        _FAKE184 not in json.dumps(_r184k, ensure_ascii=False), _r184k)
    _r184 = _M184.probe(base_url="http://127.0.0.1:9/v1", api_key="x" * 8, timeout=2)
    chk("★★ 拉不到时**说清是哪一层失败**（连不上 / 端点回错 / 不是 JSON），不当成空清单",
        _r184.get("ok") is False and (_r184.get("why") or ""), _r184)

    # ── 六、read_file 的单位：行号 vs 字符 ──
    # ★ 2026-10-27 实测：让一个新 agent 去改功能，它拿 `grep -n` 的**行号**当 `offset` 传
    #   （offset 其实是**字符**偏移），工具不报错、照样返回另一段内容 ——
    #   于是它一直在读错位置，10 轮预算全花在"找那个判据组"，一个字没写。
    #   同一套工具说两种单位，是工具的问题，不是模型笨。
    _tl184 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    chk("★★★ `read_file` 有按**行**读的入口（`line`），因为 grep / code_search 给的都是行号",
        '"line": {"type": "integer"' in _tl184 and "if int(line or 0) > 1" in _tl184,
        "只能按字符偏移，模型几乎必然传错")
    chk("★★★ `offset` 越界必须**报错**，不许静默夹到文件尾"
        "（夹了以后返回的是另一段内容，看着像成功）",
        "已经越界" in _tl184 and "请改用 line 参数" in _tl184, "越界被夹逼了")

    # ── 七、让 agent「自己改、自己验」这条路要通 ──
    # ★ 用户 2026-10-27 拍板选②：写入即重签。三条边界都要在。
    _re_rs = (ROOT / "loop" / "ruleedit.py").read_text(encoding="utf-8")
    _sw_rs = (ROOT / "bin" / "swap.py").read_text(encoding="utf-8")
    chk("★★★ 写入后自动重签**只对已在名单里的脚本**（绝不为新脚本造条目 —— "
        "否则 agent 写一个脚本再执行它，白名单就自己长出来了）",
        "def resign_after_write(" in _re_rs and "if not SBR.allow_entry(path, root)" in _re_rs,
        "会给新脚本自动建条目")
    chk("★★★ 重签走 `add_script` 这**一个**写入口（留底 + 原子替换 + 清缓存），"
        "并且每次留痕 `src=auto:write`",
        'src="auto:write"' in _re_rs, "另开了一条写路")
    chk("★★★ 两个写入口都要续签：`write_file/edit_file` **和** `swap.py commit`"
        "（镜像落回原位也是换掉原件；只钩前者的话，走镜像那条路改完代码、"
        "自己跑验收还是会被拦 —— 第五轮实测就卡在这里）",
        "_resign_if_allowed" in _tl184 and "resign_after_write" in _sw_rs,
        "镜像落盘那条路没续签")
    chk("★★ 重签失败不能让这次写入失败（文件已经写好了），但要留一句话",
        "重签失败" in _tl184 or 'if _rs:' in _tl184, "把写入也带崩了")
    _sbr184 = (ROOT / "loop" / "sandbox_rules.py").read_text(encoding="utf-8")
    chk("★★★ 命令入口容错：`cmd` 传成 JSON 字符串时也要归一成词表 —— "
        "否则一条普通的 `ls` 会按一个叫 `[\"ls\", \"loop\"]` 的「命令」去查白名单，"
        "必然不匹配（实测被要求人工批准）",
        "def _as_argv(" in _sbr184 and "_as_argv(cmd)" in _sbr184, "只认数组")
    _re184 = (ROOT / "loop" / "ruleedit.py").read_text(encoding="utf-8")
    _rl184 = (ROOT / "bin" / "rules.py").read_text(encoding="utf-8")
    chk("★★★ `script_allow` 撤得掉（承诺「随时能撤」就得真能撤；"
        "原来 CLI 调的 `domain=\"script\"` 那条分支从来没命中过）",
        "def revoke_script(" in _re184 and "RE.revoke_script(a.path)" in _rl184,
        "撤不掉脚本条目")
    chk("★★ `edit_file` 缺镜像时的提示要**写全**（工具名 + 完整路径 + 参数形状）—— "
        "只写 `swap.py stage x` 会让模型去试 `--help` 和 `ls bin`",
        "run_script`，script=`bin/swap.py`" in _tl184, "提示没写全")
    chk("★★★ `edit_file` 的说明要告诉模型**收尾怎么清**镜像中间文件（commit 后 tidy）——"
        " 不说的话它只会把副本改写成一行说明，垃圾照样留在交付目录里",
        "tidy" in _tl184, "模型不知道有清的口子")
    chk("★★★ 镜像刚 commit 过之后接着改，**不该**被判「读完变过」——"
        " commit 换了原件、账本记的还是旧 sha，原来一定会拒（2026-10-31 实测一次任务撞 2 次）",
        "_from_commit" in _tl184 and "_sha_of(_bak)" in _tl184, "commit 后仍会被拦")
    chk("★★★ 但人手工改过的原件仍然要拦：判据是「账本那个 sha 正好等于 .bak 里的内容」，"
        "不是「变了就放」",
        "重新 read_file 一遍再改" in _tl184 and "_bak.exists()) and _sha_of(_bak) == st.get(\"sha\")" in _tl184,
        "这道门被放宽了")
    chk("★★★ `edit_file` 的说明要跟**这一档的实际行为**一致：没有镜像层时不许再说"
        "「先跑仓库根的 swap.py」—— 说明说错比没说更贵，它会把模型引上一条不存在的路"
        "（2026-10-31 实测：子目录工程照做两次、撞两次墙，最后整份重写）",
        "这一档**没有镜像层**" in _tl184 and "if no_stage else" in _tl184,
        "说明还在指引一条不存在的路")
    chk("★★★ 传 `.stage` 路径要**自动折回原名**，而且读和改用同一把钥匙 —— "
        "只在改里剥后缀的话，会报「改之前必须先读 x.stage」，而它刚读过"
        "（实测：模型连错两次、烧三轮）",
        "def _strip_stage(" in _tl184
        and "_strip_stage(_abs(path, root))" in _tl184
        and "p = _strip_stage(p)" in _tl184, "读改两把钥匙")

    # ── 八、还剩多少：界面要说得出「还剩百分之几」 ──
    # ★ 用户 2026-10-28：「我只想知道还剩多少」。分母为 0（没设上限）时不许编一个数。
    chk("★★ `remaining(d)` = 100 - 已用百分比，保留一位小数",
        _C184.remaining({"used_tokens": 500, "budget_tokens": 1000}) == 50.0,
        _C184.remaining({"used_tokens": 500, "budget_tokens": 1000}))
    chk("★★ 上限为 0 时 `remaining(d)` 返回 None（没有分母就没有「还剩」，不许拿 100 顶上）",
        _C184.remaining({"used_tokens": 5, "budget_tokens": 0}) is None,
        _C184.remaining({"used_tokens": 5, "budget_tokens": 0}))

    group("=== d185 做减法：流里只留「谁说了什么」===")

    # ── 网络出口：两条路都要能用 ──
    # ★ 上一版只做了"默认直连"。那只覆盖了"代理坏了"这一半；
    #   另一半（直连不通、必须靠代理，比如境外模型）会直接失败。
    #   实测：模拟直连必失败 → 8.2 秒后自动退到代理并成功，且把出口记住。
    _pv185 = (ROOT / "loop" / "provider.py").read_text(encoding="utf-8")
    chk("★★★ 直连不通时会**自动退到环境代理**再试一次"
        "（代理坏了走直连、直连坏了走代理 —— 只做一半等于没解决）",
        "_NP.env_proxy()" in _pv185 and "_NP.opener(_px)" in _pv185, "只有一条路")
    chk("★★★ 流式那条也要退，而且**只在「一个字都还没吐」时**退"
        "（吐过字再换出口，人会看到两段开头接在一起，以为模型在胡说）",
        "if acc.empty() and not self.proxy:" in _pv185, "流式没有兜底，或时机错了")
    chk("★★ 环境代理**只当兜底**，不当默认（它的端口什么时候变，我们不知道）",
        "def proxy_setting()" in (ROOT / "loop" / "netpath.py").read_text(encoding="utf-8")
        and "def env_proxy()" in (ROOT / "loop" / "netpath.py").read_text(encoding="utf-8"),
        "两个概念又混成一个了")

    # ── 「我输入的东西它读不到」 ──
    # ★ 2026-10-27 用户报：点「新对话」之后输入什么都是空的，事件流里 `user` 只有一个换行。
    #   根因：`_continue` 把"还没有消息"一律当成**采访之后的回答**，
    #   于是那句话被写进 `interview.json.answer`，而启动 run-task 时只有
    #   `--task task.md`（里面是空的）—— 契约读到空任务，回头问"这次要做什么"，
    #   而人刚刚才说过。界面上就是"输入被吞了"。
    _sv185 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★★ 空会话的第一句话**写进 task.md**（它就是这一轮的任务书）—— "
        "写去别处的话，启动时读到的还是空任务",
        "_t0 = (d / \"task.md\").read_text(encoding=\"utf-8\").strip()" in _sv185
        and "if not _t0:" in _sv185
        and "(d / \"task.md\").write_text(text" in _sv185, "又送回 interview.json 了")
    chk("★★★ 采访之后的回答**仍然不许覆盖** task.md（那是原任务书）—— 两种空会话要分开",
        '_ob["answer"] = text' in _sv185, "把原任务冲掉了")

    group("=== d184 权限档位能直接选 + 模型收进浮窗（2026-10-27）===")
    _sv186 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★★ 改到 trusted **必须确认**（它等于以后都不问，点错一次就整轮不问）",
        'if want == "trusted" and not body.get("confirm")' in _sv186
        and "need_confirm" in _sv186, "trusted 不用确认就能切")
    chk("★★★ 档位要**记住**（下次启动仍用它），且只在没给 --policy 时才读它",
        "_save_policy" in _sv186 and "or _load_policy()" in _sv186,
        "改了不落盘，或落盘之后覆盖了显式参数")

    # ── 正文契约（2026-10-27）：过程不写进正文 ──
    # ★ 实测：改前一条回答 2059 字，开头「我读了这两个文件头部……前 4000/17315 字」；
    #   改后 1553 字，第一段就是结论。但改提示词只管一次，所以要有判据盯着它别退回去。
    _rt186 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    try:
        _say_probe = subprocess.run([sys.executable, "bin/probe-say.py", "--self-test"],
                                    cwd=str(ROOT), capture_output=True, timeout=120,
                                    env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _say_ov = (_say_probe.stdout or b"").decode("utf-8", "replace")
        _say_ev = (_say_probe.stderr or b"").decode("utf-8", "replace")
    except Exception as _e186b:
        _say_probe = None
        _say_ov = ""
        _say_ev = "%s: %s" % (type(_e186b).__name__, _e186b)
    chk("★★★ 系统提示词里有**正文契约**（只写结论/待定/失败/证据位置；不写过程复述）",
        "【正文怎么写】" in _rt186 and "不是工作日志" in _rt186
        and "我读了什么" in _rt186, "没写，或者写得含糊")
    chk("★★★ 正文体检的判据自己能**红也能绿**（坏样本必须红，好样本必须绿）—— "
        "判据不过自己这一关，就不算判据",
        bool(_say_probe) and _say_probe.returncode == 0 and "2/2" in _say_ov,
        (_say_ev or _say_ov)[-200:])

    group("=== d185 会话切换的三处串台（2026-10-27）===")

    # ── 采访之后那一轮，「你说了什么」不许退回任务书（2026-10-27 用户：「这个对话发了两次」）──
    _rt187 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★★ 进事件流的那句话走 `bubble_text`（--say → 采访回答 → 任务书），"
        "不许再写成「--say 或任务书」—— 那会让人打的回答一个字都进不了流",
        "def bubble_text(" in _rt187
        and 'text=bubble_text(task, a.say, _asked_before' in _rt187
        and '_sess.emit("user", text=((a.say or "").strip() or task' not in _rt187,
        "还在用旧写法")
    try:
        _iv = subprocess.run([sys.executable, "bin/probe-interview.py"], cwd=str(ROOT),
                             capture_output=True, timeout=120,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _iv_o = (_iv.stdout or b"").decode("utf-8", "replace")
        _iv_e = (_iv.stderr or b"").decode("utf-8", "replace")
    except Exception as _e187:
        _iv = None
        _iv_o = ""
        _iv_e = "%s: %s" % (type(_e187).__name__, _e187)
    chk("★★★ 采访流水五种情况都判对（含「旧写法确实会给出不同结果」—— 证明这条判据不是白测）",
        bool(_iv) and _iv.returncode == 0 and "5/5" in _iv_o, (_iv_e or _iv_o)[-200:])

    # ── 「说完了还在显示思考中」与「本我没跑」这两条噪声（2026-10-27 真人流程跑出来的）──
    chk("★★★ 本轮说完就**清草稿**（`think.txt`）—— 否则本我跑的那 1~3 分钟里，"
        "界面每 120ms 把旧草稿当「思考中」画回来，人看到「答案出来了它还在想」"
        "（实测：正文 27s 出完，思考块挂到 81s）",
        '_think_path.write_text("", encoding="utf-8")' in _rt187, "没清草稿")

    # ── loop 体检：事件形状的不变量 + 往循环里灌故障（2026-10-27）──
    chk("★★★ 空回复不许当「做完了」（实测判成功、正文为空 —— 界面上是跑完了加一片空白）",
        "既没有调用工具，也没有给出正文" in (ROOT / "loop" / "loop.py").read_text(encoding="utf-8"),
        "空回复还是会被判 success")
    for _name, _arg, _want, _label in (
            ("probe-loop.py", "--self-test", "7/7", "事件流不变量自检"),
            ("probe-loop-fault.py", "", "4/4", "循环故障注入（报错/空回复/坏工具/原地重复）")):
        try:
            _pr = subprocess.run([sys.executable, "bin/" + _name] + ([_arg] if _arg else []),
                                 cwd=str(ROOT), capture_output=True, timeout=180,
                                 env={**os.environ, "PYTHONIOENCODING": "utf-8"})
            _po = (_pr.stdout or b"").decode("utf-8", "replace")
            _pe = (_pr.stderr or b"").decode("utf-8", "replace")
            _ok = _pr.returncode == 0 and _want in _po
        except Exception as _e188:
            _po, _pe, _ok = "", "%s: %s" % (type(_e188).__name__, _e188), False
        chk("★★★ " + _label, _ok, (_pe or _po)[-240:])

    # ── 改动清单：开工前留基线，收尾算「改/新增/删」，喂给本我（2026-10-27 用户提议）──
    _sn187 = (ROOT / "loop" / "snapshot.py").read_text(encoding="utf-8")
    _rv187 = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
    chk("★★★ 基线能力在快照模块里（`baseline` / `changes`），并且**跳过产物区和依赖目录**"
        "（否则本我审的是 report.html 和 locks，不是代码）",
        "def baseline(" in _sn187 and "def changes(" in _sn187
        and "BASE_IGNORE" in _sn187 and "def _skip_root(" in _sn187, "没有基线能力")
    chk("★★★ 判「改」用**内容哈希**，不用时间戳（`touch` 一下就报一堆假改动，"
        "假改动一多这份单子就没人看）",
        'prev["h"] != cur["h"]' in _sn187, "还在按时间戳判")
    chk("★★★ 开跑前留基线、收尾算清单，并落成 changes.json 交给本我",
        "_SNAP.baseline(work_root" in _rt187 and "_SNAP.changes(work_root" in _rt187
        and '"--changes"' in _rt187, "没接进流程")
    chk("★★★ 本我的提示词里有「真正变了哪些文件」这一节，并且写明它只说变没变、不说对不对",
        "## ③b 这一轮工作区里" in _rv187 and "不说「改得对不对」" in _rv187, "本我看不到改动清单")
    chk("★★★ 改动带**真 diff**（按行），并说明「看不到差异不等于没改」"
        "（大文件/二进制只报变了，不能让人以为没动）",
        "### 具体差异" in _rv187 and "这里没有差异**不等于**没改" in _rv187
        and "difflib.unified_diff" in _sn187, "没有真差异，或没说清看不到的情况")
    chk("★★★ 新增/删除也要能出差异（第一版把删除当成「没原件」漏掉了）",
        '_added_set = {x["path"] for x in added}' in _sn187
        and '_removed_set = {x["path"] for x in removed}' in _sn187, "增删两头的处理不全")
    try:
        _bl = subprocess.run([sys.executable, "bin/probe-baseline.py"], cwd=str(ROOT),
                             capture_output=True, timeout=180,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _bl_o = (_bl.stdout or b"").decode("utf-8", "replace")
        _bl_e = (_bl.stderr or b"").decode("utf-8", "replace")
    except Exception as _e187b:
        _bl, _bl_o, _bl_e = None, "", "%s: %s" % (type(_e187b).__name__, _e187b)
    chk("★★★ 基线体检十一条全过（噪声 / 真改动 / 只动时间 / 增删 / 大文件 / 产物区 / 真 diff 四类）",
        bool(_bl) and _bl.returncode == 0 and "11/11" in _bl_o, (_bl_e or _bl_o)[-220:])

    # ── 读和输出都**不设上限**（2026-10-27 用户：「我不是说不要在读取和输出上做任何限制吗」）──
    #   原来 read_file 默认只给前 4000 字（模型还会自己再压到 2500），命令输出只留末尾 2000 字。
    #   后果不是"省了点 token"，是它读到一半、看不到报错的头一条，然后反复重读。
    _lib = "\n".join([
        "import sys; sys.path.insert(0, '.')",
        "from loop import tools as T",
        "r = T._read_file('loop/tools.py', ledger={}, root='.')",
        "print('READ', r.get('chars'), r.get('total_chars'), bool(r.get('truncated')))",
        "r2 = T._read_file('loop/tools.py', max_chars=1500, line=50, ledger={}, root='.')",
        "print('FORCED', r2.get('chars'), r2.get('total_chars'), r2.get('offset'))",
        "e = T.exec_readonly(['git', 'log', '--format=%H'], root='.')",
        "print('EXEC', len(e.get('out') or ''), e.get('out_chars'))",
    ])
    try:
        _lu = subprocess.run([sys.executable, "-c", _lib], cwd=str(ROOT),
                             capture_output=True, timeout=180,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _lu_o = (_lu.stdout or b"").decode("utf-8", "replace")
        _lu_e = (_lu.stderr or b"").decode("utf-8", "replace")
    except Exception as _elu:
        _lu, _lu_o, _lu_e = None, "", "%s: %s" % (type(_elu).__name__, _elu)
    _rd = [l.split() for l in _lu_o.splitlines() if l.startswith("READ ")]
    _ex = [l.split() for l in _lu_o.splitlines() if l.startswith("EXEC ")]
    chk("★★★ `read_file` 默认**整篇给全**（不传 max_chars 时 chars == total_chars，且 truncated=false）"
        "—— 读到一半就被截断，它还得再读一遍，而「只读到一部分不算读过」这道门又要求它读到要改的地方",
        bool(_rd) and len(_rd[0]) == 4 and _rd[0][1] == _rd[0][2] and _rd[0][3] == "False",
        (_lu_e or _lu_o)[-200:])
    _fc = [l.split() for l in _lu_o.splitlines() if l.startswith("FORCED ")]
    chk("★★★ 就算它自己传了 `max_chars` 也**不截断**（实测模型会自己压到 2500 / 1500，"
        "然后把「被截断了」这件事当成事实告诉我们）—— 起点能由 line 决定，终点不能由它砍",
        bool(_fc) and len(_fc[0]) == 4
        and int(_fc[0][1]) + int(_fc[0][3]) == int(_fc[0][2]), (_lu_e or _lu_o)[-200:])
    chk("★★★ 命令输出默认**全给**（8 千字的 git log 原样回来，不是只留末尾 2000 字）"
        "—— 报错的头一条常常就在前面那半",
        bool(_ex) and len(_ex[0]) == 3 and _ex[0][1] == _ex[0][2]
        and int(_ex[0][1] or 0) > 5000, (_lu_e or _lu_o)[-200:])

    # ══════════════════════════════════════════════════════════════════
    # 2026-10-27 深审的六条：每一条都是"真跑一次"，不是抄字符串
    # ══════════════════════════════════════════════════════════════════
    # 这一组的存在理由：它们原来全部属于"验收全绿、问题照旧"——
    # 未知工具放行、停止钩子全局、会话同秒复用、快照失败静默、工具结果 4000 截断、
    # 事件只 write 不 flush。判据必须落在**行为**上，否则改回去也不会红。

    # ── ① 未知工具：四档全拒（原来 workspace/trusted 放行）──
    try:
        from loop.policy import Policy as _PolNew, resolve_kind as _rk_new
        _pu = _PolNew("workspace", root=ROOT)
        _pt = _PolNew("trusted", root=ROOT)
        _u_ws, _ = _pu.check("future_write_tool", {"path": str(ROOT / "a.txt")})
        _u_t, _ = _pt.check("future_danger_tool", {})
        _u_ro, _ = _PolNew("readonly", root=ROOT).check("future_thing", {})
    except Exception as _e_un:
        _u_ws = _u_t = _u_ro = "炸了：%s: %s" % (type(_e_un).__name__, _e_un)
    chk("★★★ 说不清自己是哪一类的工具**四档全拒**（原来 workspace/trusted 直接放行 —— "
        "以后每加一个工具都自动多一个洞）",
        _u_ws is False and _u_t is False and _u_ro is False,
        "未知工具被放过了：workspace=%r trusted=%r readonly=%r" % (_u_ws, _u_t, _u_ro))

    # 注册表里**每一个**工具都必须自己声明类别 —— 否则"新工具忘了声明"这件事没人发现
    try:
        from loop.tools import default_registry as _dreg_new
        _rt_new = _dreg_new(ROOT)
        _unclassified = sorted(n for n in _rt_new.names()
                               if not getattr(_rt_new.get(n), "kind", ""))
    except Exception as _e_kr:
        _unclassified = ["查不出来：%s" % _e_kr]
    chk("★★★ 注册表里每个工具都声明了 kind（漏一个的后果是**那个工具直接被拒**，"
        "而不是悄悄绕过所有检查）",
        not _unclassified, "没声明 kind 的：%s" % "、".join(_unclassified[:8]))

    chk("★★ 类别不是摆设：四类都有工具，且 read/write/exec 落在该落的工具上"
        "（`kind` 由注册处声明，门禁只负责判定 —— 单一真源，不可能漂移）",
        _rk_new("x", "read") == "read" and _rk_new("x", "") == ""
        and _rk_new("read_file") == "read" and _rk_new("write_file") == "write"
        and _rk_new("run_check") == "exec" and _rk_new("list_dir") == "read"
        and _rk_new("ask_human") == "meta", "分档对不上")

    # ── ② 停止钩子：按线程隔离，只停该停的那个 ──
    try:
        _stop_out = subprocess.run([sys.executable, "-c", r'''
import threading, time, sys
sys.path.insert(0, ".")
from loop import tools as T
res = {}
def w(name, flag):
    T.set_stop(lambda: flag["v"])
    try:
        r = T._run_check_inner(["python", "-c", "import time; time.sleep(5)"], 30)
    finally:
        T.set_stop(None)
    res[name] = r
a, b = {"v": False}, {"v": False}
ta = threading.Thread(target=w, args=("A", a)); tb = threading.Thread(target=w, args=("B", b))
ta.start(); tb.start(); time.sleep(1.2); a["v"] = True
ta.join(); tb.join()
print("A", res["A"].get("stopped"), res["A"].get("rc"))
print("B", res["B"].get("stopped"), res["B"].get("rc"))
'''], cwd=str(ROOT), capture_output=True, timeout=120,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _so = (_stop_out.stdout or b"").decode("utf-8", "replace")
        _se = (_stop_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_st:
        _stop_out, _so, _se = None, "", "%s: %s" % (type(_e_st).__name__, _e_st)
    chk("★★★ 两个任务各挂各的停止钩子：**只停被叫停的那个**，另一个照常跑完"
        "（原来挂进程级全局：A 会读到 B 的钩子，先结束的那个还把全局还原成 None）",
        "A True 130" in _so and "B None 0" in _so, (_se or _so)[-260:])

    # ── ③ 会话编号：同一秒内也不许撞 ──
    try:
        _sid_out = subprocess.run([sys.executable, "-c", r'''
import sys, tempfile, pathlib, threading
sys.path.insert(0, ".")
from loop import session as S
ids = [S.new_id() for _ in range(200)]
S.SESSIONS = pathlib.Path(tempfile.mkdtemp())
dirs = []
def mk():
    dirs.append(S.Session().dir)
ts = [threading.Thread(target=mk) for _ in range(8)]
[t.start() for t in ts]; [t.join() for t in ts]
print("IDS", len(set(ids)))
print("DIRS", len({str(d) for d in dirs}))
'''], cwd=str(ROOT), capture_output=True, timeout=120,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _sido = (_sid_out.stdout or b"").decode("utf-8", "replace")
        _side = (_sid_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_sid:
        _sid_out, _sido, _side = None, "", "%s: %s" % (type(_e_sid).__name__, _e_sid)
    chk("★★★ 会话号**同秒内也唯一**，且自动编号的目录绝不复用别人那个"
        "（原来只有秒级精度 + mkdir(exist_ok=True)：第二个会话静默写进第一个的目录）",
        "IDS 200" in _sido and "DIRS 8" in _sido, (_side or _sido)[-260:])

    # ── ④ 快照失败：不许静默 ──
    try:
        _snap_out = subprocess.run([sys.executable, "-c", r'''
import sys, tempfile, pathlib, json
sys.path.insert(0, ".")
from loop import loop as L, session as S, snapshot as SN
from loop.provider import Reply
from loop.tools import default_registry
from loop.policy import Policy
tmp = pathlib.Path(tempfile.mkdtemp())
sess = S.Session(tmp / "sess"); SN.init(sess.dir)
n = {"i": 0}
class P:
    model = "fake"
    def chat(self, msgs, tools, should_stop=None):
        n["i"] += 1
        if n["i"] == 1:
            return Reply(tool_calls=[{"id": "c1", "name": "write_file",
                                      "args": {"path": str(tmp / "a.txt"), "content": "hi"}}])
        return Reply(text="好了")
SN.take = lambda *a, **k: (_ for _ in ()).throw(OSError("磁盘满了（模拟）"))
L.run("写个文件", P(), default_registry(tmp), verify=None, max_turns=3,
      session=sess, policy=Policy("workspace", root=tmp))
evs = sess.events()
f = [e for e in evs if e.get("act") == "snapshot_failed"]
t = [e for e in evs if e.get("act") == "tool"]
print("EVT", len(f))
print("SAID", "没有撤回底稿" in str(t[0].get("out") if t else ""))
'''], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _spo = (_snap_out.stdout or b"").decode("utf-8", "replace")
        _spe = (_snap_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_sp:
        _snap_out, _spo, _spe = None, "", "%s: %s" % (type(_e_sp).__name__, _e_sp)
    chk("★★★ 快照存不下时**必须说出来**：事件里有一条 `snapshot_failed`，"
        "工具结果里写明「没有撤回底稿」（原来是 `except: pass` —— 改了但撤不回，没人知道）",
        "EVT 1" in _spo and "SAID True" in _spo, (_spe or _spo)[-260:])

    # ── ⑤ 长工具结果：落盘 + 给引用，不是盲截 ──
    try:
        _long_out = subprocess.run([sys.executable, "-c", r'''
import sys, tempfile, pathlib, json
sys.path.insert(0, ".")
from loop import loop as L, session as S, snapshot as SN
from loop.provider import Reply
from loop.tools import default_registry
from loop.policy import Policy
tmp = pathlib.Path(tempfile.mkdtemp())
(tmp / "big.txt").write_text("x" * 30000 + "\nTAIL-MARK\n", encoding="utf-8")
sess = S.Session(tmp / "sess"); SN.init(sess.dir)
seen = {}
n = {"i": 0}
class P:
    model = "fake"
    def chat(self, msgs, tools, should_stop=None):
        seen["m"] = msgs
        n["i"] += 1
        if n["i"] == 1:
            return Reply(tool_calls=[{"id": "c1", "name": "read_file",
                                      "args": {"path": "big.txt"}}])
        return Reply(text="好了")
L.run("读大文件", P(), default_registry(tmp), verify=None, max_turns=3,
      session=sess, policy=Policy("workspace", root=tmp))
tm = [m for m in seen["m"] if getattr(m, "role", "") == "tool"][0]
d = json.loads(tm.content)
ref = d.get("out_ref") or ""
full = pathlib.Path(ref).read_text(encoding="utf-8") if ref else ""
print("ALIVE", bool(ref) and pathlib.Path(ref).exists())
print("TAIL", "TAIL-MARK" in full)
print("SHORT", len(tm.content) < 3000)
'''], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _lo_o = (_long_out.stdout or b"").decode("utf-8", "replace")
        _lo_e = (_long_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_lo:
        _long_out, _lo_o, _lo_e = None, "", "%s: %s" % (type(_e_lo).__name__, _e_lo)
    chk("★★★ 超长工具结果**不盲截**：消息里换成「落盘路径 + 字数」，"
        "而落盘那份是完整全文（原来 `[:4000]` 会把 JSON 切坏，报错的头一条也常在后半段）",
        "ALIVE True" in _lo_o and "TAIL True" in _lo_o and "SHORT True" in _lo_o,
        (_lo_e or _lo_o)[-260:] if (_lo_e or _lo_o) else "没有输出")

    # ── ⑥ 事件：普通 flush、关键 fsync ──
    _sesssrc = (ROOT / "loop" / "session.py").read_text(encoding="utf-8")
    chk("★★★ 事件写完**真的在盘上**：普通事件 flush，关键事件（end / error / paused / "
        "needs_human / snapshot_failed）再 fsync（原来只有 write —— 强杀后最后几条没了，"
        "于是「状态说结束了、事件流没有 end」）",
        "f.flush()" in _sesssrc and "os.fsync(f.fileno())" in _sesssrc
        and "_FSYNC_ACTS" in _sesssrc, "还是只 write 不 flush")

    try:
        _fl_out = subprocess.run([sys.executable, "-c", r'''
import sys; sys.path.insert(0, ".")
from loop.session import _FSYNC_ACTS
need = {"end", "error", "paused", "needs_human", "snapshot_failed"}
print("COVER", sorted(need - _FSYNC_ACTS))
'''], cwd=str(ROOT), capture_output=True, timeout=60,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _flo = (_fl_out.stdout or b"").decode("utf-8", "replace")
        _fle = (_fl_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_fl:
        _fl_out, _flo, _fle = None, "", "%s: %s" % (type(_e_fl).__name__, _e_fl)
    chk("★★ 会被 fsync 的那一组里，至少含这五类：收尾、报错、暂停、等人、没底稿",
        "COVER []" in _flo, (_fle or _flo)[-200:])


    # ══════════════════════════════════════════════════════════════════
    # 「无输出才杀」+「窗口问接口」（2026-10-28，用户：时间与预算先不设限）
    # ══════════════════════════════════════════════════════════════════
    # 起因是真实故障：全量验收要 160 秒，而 `run_acceptance` 写死 120 秒
    # ⇒ **每一次都失败**，模型只能反复重试或绕路，人看到的是"跑着跑着就失败了"。
    # 判据换成"多久没有输出"：只要还在吐字就一直跑，卡住不动才杀。

    try:
        _idle_out = subprocess.run([sys.executable, "-c", r"""
import sys
sys.path.insert(0, ".")
from loop import tools as T
r1 = T._run_check_inner(["python", "-u", "-c",
    "import time\nfor i in range(16):\n    print('tick', i, flush=True)\n    time.sleep(0.5)"],
    idle_timeout=3)
print("SLOW", r1.get("ok"), r1.get("rc"), (r1.get("out") or "").count("tick"))
r2 = T._run_check_inner(["python", "-u", "-c",
    "import time\nprint('starting', flush=True)\ntime.sleep(6)"], idle_timeout=1.5)
print("IDLE", r2.get("idle_killed"), "starting" in (r2.get("out") or ""))
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _idle_o = (_idle_out.stdout or b"").decode("utf-8", "replace")
        _idle_e = (_idle_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_idle:
        _idle_out, _idle_o, _idle_e = None, "", "%s: %s" % (type(_e_idle).__name__, "")
    chk("★★★ 慢但**还在输出**的命令不被杀（8 秒跑满 16 行）—— 总时长上限惩罚的是"
        "「慢但活着」，而那是验收、装依赖、跑测试的常态",
        "SLOW True 0 16" in _idle_o, (_idle_e or _idle_o)[-260:])
    chk("★★★ 卡住不动才杀，而且**保住已经输出的部分**（原来是整段丢掉，只回一句「超时」）",
        "IDLE True True" in _idle_o, (_idle_e or _idle_o)[-260:])

    _tlsrc = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    chk("★★★ 三个执行入口默认**不设总时长**（跑验收 160 秒不该失败）",
        "def _run_check(cmd: list[str], timeout: float | None = None" in _tlsrc
        and "def exec_readonly(cmd, timeout: float | None = None" in _tlsrc
        and "timeout: float | None = None, **_kw) -> dict:" in _tlsrc,
        "还有入口写死了默认秒数")

    _lpsrc = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    chk("★★ 一批工具的等待也不设默认（单个命令已由静默判据管着，再压一层总时长只会白杀）",
        "tool_timeout: float | None = None" in _lpsrc
        and "_deadline = (_t_batch + float(tool_timeout)) if tool_timeout else 0.0" in _lpsrc,
        "批次等待还有默认秒数")

    try:
        from loop.limits import probe_window as _pw, _pick as _pick_lim
        _pick_ok = (_pick_lim({"context_window": 1048576}) == 1048576
                    and _pick_lim({"context_length": 200000}) == 200000
                    and _pick_lim({"limits": {"context": 128000}}) == 128000
                    and _pick_lim({"id": "x"}) is None)
        _none_ok = _pw("http://127.0.0.1:9", "", "m", timeout=0.5) is None
    except Exception as _e_lim2:
        _pick_ok = _none_ok = "炸了：%s" % _e_lim2
    chk("★★★ 窗口问接口：认各家不同的字段名（`context_window` / `context_length` / "
        "`limits.context`），拿不到就返回 None 而不是猜一个数",
        _pick_ok is True and _none_ok is True, "字段名兼容或降级不对")

    chk("★★★ 配置里的窗口数只是**兜底**：run-task 启动时去问接口，问到就用接口的"
        "（原来写死 150000，而接口报 1048576 —— 只有真实窗口的 1/7）",
        "probe_window" in (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
        and int(json.loads((ROOT / "harness" / "charter.json")
                           .read_text(encoding="utf-8")).get("context_limit") or 0) >= 1000000,
        "还是我们自己拍的那个数")

    _cpsrc = (ROOT / "loop" / "compact.py").read_text(encoding="utf-8")
    chk("★★★ 压缩是**保命机制**不是预算：阈值 0.90（原来 0.60，在 1M 窗口上"
        "等于 40 万 token 就把还热着的上下文反复摘要掉）",
        '"at": 0.90' in _cpsrc, "还在 0.60 就压")
