#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Acceptance checks: Interview gates, taskfile, writeback, streaming, console, local API, policy, desktop, and verify loop (d113-d147)."""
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

MODULE_NAME = 'interview_ui_and_desktop'
CONTINUES_GROUP = ''
GROUPS: tuple[str, ...] = (
    '=== d113 采访制度：不可逆无条件采访，出处指不回去就不许落盘 ===',
    '=== d114 task.md：一个文件说清做什么 / 什么算完 / 不许做什么 ===',
    '=== d115 写回：每轮留一份索引，下一轮查得到 ===',
    '=== d116 流式：分片要拼对，不支持时静默退回 ===',
    '=== d117 控制台：状态不经过模型就能看见，且能真的切档 ===',
    '=== d119 本地接口：任何前端都能接，且不许读到 runs/ 外面 ===',
    '=== d120 门禁：装在调用之前，而且真的拦住 ===',
    '=== d121 桌面入口、Electron 隔离与旧会话读取契约 ===',
    '=== d122 启动链路：找不到 Python 要能说出来，且别让代理截胡 ===',
    '=== d124 选层：按各层自己声明的 priority，不再靠手写名单 ===',
    '=== d125 会话多轮：同一个会话里能接着说，不是每句都开新的 ===',
    '=== d126 不再空烧 20 轮 + 会话能删 ===',
    '=== d127 输出呈现：对齐 Codex 的五类结构 ===',
    '=== d128 判据不再当关卡：模型说完就认（但如实记录未过）===',
    '=== d129 该问人的时候能停下来问，不许自己编一个答案 ===',
    '=== d130 项目空间：一个文件夹就是一个项目（按 cwd 分组）===',
    '=== d131 对话模式 + 本我接进流程 ===',
    '=== d132 凭据的写入口只有一个（models.json），credentials.env 只读 ===',
    '=== d133 卡死的两个成因都堵上了 ===',
    '=== d134 并行 / 思考实时可见 / 首屏即加载 ===',
    '=== d136 流式打字 / 头像 / 时间戳 ===',
    '=== d141 正文截断：截得够大，并且截了要说出来 ===',
    '=== d142 正文不再被摘要覆盖 / 气泡不被布局样式串味 / 流式逐字 ===',
    '=== d144 本我审的必须是这一轮（不许退回别人的文件） ===',
    '=== d145 本我有手：能核实，不能改 ===',
    '=== d146 每个任务开工前都要有一份契约 ===',
    '=== d147 思考不被误杀 / 开跑第一秒就有话说 ===',
)


def run_checks(ctx: dict[str, Any] | None = None) -> None:
    if ctx is None:
        ctx = {}
    ensure_repo_on_syspath()
    import os
    from loop.provider import MockProvider, Reply, sse_payload, stream_reply
    from loop.tools import default_registry, readonly_registry, _recent_runs
    from loop import loop as LOOP
    from loop import charter as CH
    from loop.policy import Policy
    from loop.session import Session
    group("=== d113 采访制度：不可逆无条件采访，出处指不回去就不许落盘 ===")
    # ★ 每组都要造现场，不能只验"正常路径能过"。只验通过的话，
    #   制度退化成"每次都要采访"也照样全绿——那正好违背「只在歧义代价高时才采访」。
    _IV = ROOT / "runs" / "_itv_acc"
    shutil.rmtree(_IV, ignore_errors=True)
    _IV.mkdir(parents=True)


    def _iv_new(name, *args):
        rc, out, err = run(["bin/interview.py", "new", "--out", str(_IV / name)] + list(args))
        return rc, out + err


    def _iv_chk(name):
        rc, out, err = run(["bin/interview.py", "check", str(_IV / name)])
        return rc, out + err


    def _ct(name, *args):
        rc, out, err = run(["bin/contract.py", "new", "--dir", str(_IV / ("c_" + name)),
                            "--task", "t"] + list(args))
        return rc, out + err


    _iv_new("skip.md", "--skip")
    chk("★ 跳过采访又不说理由 ⇒ 判 2（不问也不解释，等于略过）",
        _iv_chk("skip.md")[0] == 2)
    _p = _IV / "skip.md"
    _p.write_text(_p.read_text(encoding="utf-8").replace(
        "（为什么这件事不需要采访 —— 一句话，要经得起反问）",
        "只加一个只读检查器，不动任何现有数据"), encoding="utf-8")
    _rc, _o = _iv_chk("skip.md")
    chk("填了理由才放行", _rc == 0, _o[:100])
    chk("★ 把理由回显出来（留痕不是存着就算）", "理由已留痕" in _o, _o[:100])

    _rc, _o = _iv_new("bad.md", "--irreversible", "yes", "--skip")
    chk("★★ 不可逆还想跳过采访 ⇒ 连建都不给建", _rc == 2, _o[:100])

    _iv_new("yes.md", "--irreversible", "yes")
    chk("★ 不可逆的模板没填 ⇒ 判 2（空的 A1 不算回答）", _iv_chk("yes.md")[0] == 2)

    (_IV / "yes.md").write_text(
        "---\nirreversible: yes\n---\n\n"
        "## Q1 这批老目录要删还是只归档？\nA1 删。三个月没人动过。\n\n"
        "## 反向问\n如果其实只是「从索引摘掉」，R2 就不该写 rm。\n\n"
        "## 收敛\n- R1 先打快照再删，来自 反向问\n", encoding="utf-8")
    chk("填实了才过", _iv_chk("yes.md")[0] == 0)

    (_IV / "ybad.md").write_text(
        "---\nirreversible: yes\n---\n\n"
        "## Q1 删不删？\nA1 删。\n\n"
        "## 反向问\n（我把它理解成 A。如果其实是 B，会怎样？）\n\n"
        "## 收敛\n- R1 先快照\n", encoding="utf-8")
    chk("★ 反向问还是占位符 ⇒ 判 2（这一节就是拿来堵引导性提问的）",
        _iv_chk("ybad.md")[0] == 2)

    _rc, _o = _ct("plain", "--done", "加检查器::python bin/accept.py::退出码 0")
    chk("没采访、也没危险动作 ⇒ 照常能建", _rc == 0, _o[:100])

    _rc, _o = _ct("rm1", "--done", "清老目录::rm -rf old/::空了")
    chk("★★ 提到 rm 却没采访 ⇒ 判 2", _rc == 2 and "不可逆" in _o, _o[:120])

    _rc, _o = _ct("rm2", "--done", "清老目录::rm -rf old/::空了",
                  "--from-interview", str(_IV / "skip.md"))
    chk("★★ 采访说 no、契约里有 rm ⇒ 判矛盾（先报矛盾而不是补引用）",
        _rc == 2 and "矛盾" in _o, _o[:120])

    _rc, _o = _ct("rm3", "--done", "清老目录::rm -rf old/::空了",
                  "--from-interview", str(_IV / "yes.md"))
    chk("采访过但没写出处 ⇒ 判 2", _rc == 2 and "出处" in _o, _o[:120])

    _rc, _o = _ct("rm4", "--done", "清老目录::rm -rf old/::空了::q1",
                  "--from-interview", str(_IV / "yes.md"))
    chk("出处指得回去才放行", _rc == 0, _o[:120])

    _rc, _o = _ct("rm5", "--done", "清老目录::rm -rf old/::空了::q9",
                  "--from-interview", str(_IV / "yes.md"))
    chk("出处指了个不存在的锚点 ⇒ 判 2", _rc == 2 and "q9" in _o, _o[:120])

    _rc, _o = _ct("skipok", "--done", "加检查器::python bin/accept.py::退出码 0",
                  "--from-interview", str(_IV / "skip.md"))
    chk("★★ 跳过采访的普通契约不逼它编引用（否则「只在歧义高时采访」就名存实亡）",
        _rc == 0, _o[:120])

    _cj = json.loads((_IV / "c_rm4" / "done.json").read_text(encoding="utf-8"))
    chk("★ 契约里记下了这轮走没走采访（null 就是没人问过）",
        (_cj.get("interview") or {}).get("irreversible") == "yes",
        str(_cj.get("interview"))[:100])
    chk("每条 done 都留了出处", [x.get("ref") for x in _cj["done"]] == ["q1"],
        str([x.get("ref") for x in _cj["done"]]))

    # 清场：留着这三个目录，git status 里永远是脏的，下次看改动要多看三行。
    # 出错时的信息已经在上面每条 chk 的 detail 里了，不需要留现场。
    shutil.rmtree(_IV, ignore_errors=True)

    group("=== d114 task.md：一个文件说清做什么 / 什么算完 / 不许做什么 ===")
    _TF = ROOT / "runs" / "_tf_acc"
    shutil.rmtree(_TF, ignore_errors=True)
    _TF.mkdir(parents=True)


    def _tf(*a):
        rc, out, err = run(["bin/taskfile.py"] + list(a))
        return rc, out + err


    def _ctf(*a):
        rc, out, err = run(["bin/contract.py"] + list(a))
        return rc, out + err


    _tf("new", "--out", str(_TF / "t.md"))
    chk("★ 空模板过不了（done 还是占位符）", _tf("check", str(_TF / "t.md"))[0] == 2)

    (_TF / "nonb.md").write_text("---\ndone:\n  - 做事::true\n---\n\n正文\n", encoding="utf-8")
    _rc, _o = _tf("check", str(_TF / "nonb.md"))
    chk("★★ 没有 not_build 直接判 2（这不是可选项）", _rc == 2 and "not_build" in _o, _o[:100])

    (_TF / "ok.md").write_text(
        "---\ndone:\n  - 快速通过::true::退出码 0\n"
        "not_build:\n  - 不做弹窗\n  - 不写 README::! test -f README.md\n"
        "---\n\n正文一句。\n", encoding="utf-8")
    chk("填好了就过", _tf("check", str(_TF / "ok.md"))[0] == 0)

    _rc, _o = _ctf("new", "--dir", str(_TF / "c"), "--from-task", str(_TF / "ok.md"))
    chk("从 task.md 建契约", _rc == 0, _o[:100])
    _rc, _o = _ctf("new", "--dir", str(_TF / "c2"), "--from-task", str(_TF / "ok.md"),
                   "--done", "a::b")
    chk("★★ --from-task 和 --done 互斥（同一件事只留一处描述）", _rc == 4, _o[:100])

    _ctf("lock", "--dir", str(_TF / "c"))
    chk("锁上之后 verify 绿", _ctf("verify", "--dir", str(_TF / "c"))[0] == 0)

    # ★ 顺序要紧：改正文之前必须先 run —— 改完正文契约就不可信了，run 会直接拒跑。
    _rc, _o = _ctf("run", "--dir", str(_TF / "c"))
    chk("★★ not_build 违反了 ⇒ run 返回 3", _rc == 3, "%s %s" % (_rc, _o[:100]))
    chk("★ 点名是哪一条，而不是含糊说「有违规」", "[做了] 不写 README" in _o, _o[:300])
    chk("★ 只能人核的那条如实标出来，不假装验过", "[人核] 不做弹窗" in _o, _o[:300])

    _cj = json.loads((_TF / "c" / "done.json").read_text(encoding="utf-8"))
    chk("契约里记了正文指纹",
        bool((_cj.get("task_file") or {}).get("body_sha256")), str(_cj.get("task_file"))[:100])
    chk("not_build 分了「能自验」和「只能人核」两类",
        [x["check"] != "" for x in _cj["not_build"]] == [False, True],
        str([x["check"] for x in _cj["not_build"]]))

    _p = _TF / "ok.md"
    _p.write_text(_p.read_text(encoding="utf-8").replace("正文一句。", "正文一句，顺手把 UI 也做了。"),
                  encoding="utf-8")
    _rc, _o = _ctf("verify", "--dir", str(_TF / "c"))
    chk("★★ 改了正文但没 amend ⇒ 判 2（需求变了、判据没变，验收的还是旧标准）",
        _rc == 2 and "正文" in _o, _o[:120])
    shutil.rmtree(_TF, ignore_errors=True)

    group("=== d115 写回：每轮留一份索引，下一轮查得到 ===")
    # ★ 为什么非要验这一段：记忆的「读」早就通了（树 → 总纲 → 每轮注入），
    #   断的是「写」—— 跑完之后系统不把结果放回任何地方，从经历里学习全靠人。
    _RR = ROOT / "runs" / "_rr_acc"
    shutil.rmtree(_RR, ignore_errors=True)
    _RR.mkdir(parents=True)

    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("_rt", ROOT / "bin" / "run-task.py")
    _rt = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_rt)


    class _S:
        dir = str(_RR / "session")


    class _A:
        task = "t.md"
        contract = ""


    _rt._write_summary(str(_RR / "session"), {"status": "budget", "turns": 5, "why": "撞上限",
                                              "actions": [1, 1, 1], "verify": {"ok": False}},
                       {"active_mode": "lean", "modes": {"lean": {"layers": []}}},
                       {"parts": [], "text": ""}, None, _A())
    _sj = json.loads((_RR / "session" / "summary.json").read_text(encoding="utf-8"))
    chk("★ 每轮写下索引（status / turns / charter 都在）",
        _sj.get("status") == "budget" and _sj.get("turns") == 5
        and (_sj.get("charter") or {}).get("mode") == "lean",
        json.dumps(_sj, ensure_ascii=False)[:140])
    chk("★★ 索引只存指针，不抄正文（抄一份就是第二个真源，两份必漂）",
        "task" not in _sj and _sj.get("task_ref") == "t.md", str(sorted(_sj))[:140])
    chk("★★ 落在会话目录，不落在产物目录（产物路径可能是 `.`，会往仓库根丢脏文件）",
        (_RR / "session" / "summary.json").exists() and not (ROOT / "summary.json").exists(),
        "仓库根有没有 summary.json")

    # ★ 用**独立的临时仓库根**造这三条（2026-10-26）：`_recent_runs` 有 20 条上限，
    #   而真实 runs/ 里攒的索引会越来越多 —— 一旦超过 20，坏档就被挤出去，
    #   于是这条断言开始红，但代码没坏。测试不能挂在"仓库里攒了多少"这种可变状态上。
    import tempfile as _tf_rr
    _RR2 = Path(_tf_rr.mkdtemp(prefix="rr2-"))
    for _n, _at, _st in (("p", "2026-10-20T10:00:00", "success"),
                         ("q", "2026-10-24T00:10:00", "budget")):
        _d = _RR2 / "runs" / ("_rr_" + _n)
        _d.mkdir(parents=True, exist_ok=True)
        (_d / "summary.json").write_text(json.dumps(
            {"at": _at, "status": _st, "turns": 1, "why": "", "charter": {"mode": "off"},
             "actions": 0, "workdir": str(_d)}, ensure_ascii=False), encoding="utf-8")

    _broken = _RR2 / "runs" / "_rr_broken"
    _broken.mkdir(parents=True, exist_ok=True)
    (_broken / "summary.json").write_text("{坏", encoding="utf-8")

    _r = _recent_runs(limit=20, repo_root=_RR2)
    _ats = [_x.get("at") for _x in _r["shown"]]
    chk("★ 按时间倒序（目录名没有统一规律，不能拿它排）",
        _ats.index("2026-10-24T00:10:00") < _ats.index("2026-10-20T10:00:00"), str(_ats[:4]))
    chk("★ 坏档不进 items（读不到的 id 不出现），但 hidden 必须记数 —— 不是静默丢",
        not any("error" in _x for _x in _r["shown"]) and _r.get("hidden") == 1,
        "hidden=%s shown=%d" % (_r.get("hidden"), len(_r["shown"])))
    chk("★★ recent_runs 进了只读集（否则「这个坑踩过没有」只能靠人记）",
        "recent_runs" in readonly_registry(ROOT, python=PY).names(),
        str(readonly_registry(ROOT, python=PY).names()))
    shutil.rmtree(_RR, ignore_errors=True)
    shutil.rmtree(_RR2, ignore_errors=True)
    shutil.rmtree(ROOT / "runs" / "_rr_q", ignore_errors=True)
    shutil.rmtree(_broken, ignore_errors=True)

    group("=== d116 流式：分片要拼对，不支持时静默退回 ===")
    # ★ 为什么这些都是离线测的：流式的坑（分片拼错、回调重复、参数少一截）
    #   在真调用里表现成"偶尔少一点内容"，根本没法稳定复现。
    #   把它们拆成吃字符串的纯函数，才能拿固定 SSE 文本反复验。


    def _ln(o):
        return ("data: " + json.dumps(o, ensure_ascii=False) + "\n").encode("utf-8")


    chk("SSE 认得出 data: / [DONE] / 心跳注释 / 坏 JSON",
        sse_payload(_ln({"a": 1})) == {"a": 1}
        and sse_payload(b"data: [DONE]\n") == "DONE"
        and sse_payload(b": keep-alive\n") is None
        and sse_payload("data: {坏\n".encode("utf-8")) is None)

    _sr = stream_reply([
        _ln({"choices": [{"delta": {"reasoning_content": "想"}}]}),
        _ln({"choices": [{"delta": {"content": "你"}}]}),
        _ln({"choices": [{"delta": {"content": "好"}}]}),
        _ln({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        _ln({"usage": {"prompt_tokens": 3}}),
        b"data: [DONE]\n",
    ])
    chk("★ 正文 / 思考 / usage / finish 都聚合到了（少一样就等于流式比整轮丢信息）",
        _sr.text == "你好" and _sr.reasoning == "想"
        and _sr.finish_reason == "stop" and _sr.usage.get("prompt_tokens") == 3,
        "%r %r %r" % (_sr.text, _sr.reasoning, _sr.usage))

    _sr2 = stream_reply([
        _ln({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "a", "function": {"name": "read_file", "arguments": '{"pa'}}]}}]}),
        _ln({"choices": [{"delta": {"tool_calls": [
            {"index": 1, "id": "b", "function": {"name": "run_check", "arguments": '{"cm'}}]}}]}),
        _ln({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": 'th": "x"}'}}]}}]}),
        _ln({"choices": [{"delta": {"tool_calls": [
            {"index": 1, "function": {"arguments": 'd": ["ls"]}'}}]}}]}),
        b"data: [DONE]\n",
    ])
    chk("★★ tool_calls 交错分片按 index 归并（拼错的表现是参数少一截，调用照发）",
        len(_sr2.tool_calls) == 2
        and _sr2.tool_calls[0]["args"] == {"path": "x"}
        and _sr2.tool_calls[1]["args"] == {"cmd": ["ls"]},
        json.dumps([c["args"] for c in _sr2.tool_calls], ensure_ascii=False))

    _got = []
    stream_reply([_ln({"choices": [{"delta": {"content": "AB"}}]}),
                  _ln({"choices": [{"delta": {"content": "CD"}}]})],
                 on_delta=lambda k, t: _got.append(t))
    chk("★ 回调给的是增量，不重复（重复的后果是正文被打印两遍）",
        "".join(_got) == "ABCD", str(_got))

    _sr3 = stream_reply([_ln({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "function": {"name": "edit_file", "arguments": '{"p": "a,'}}]}}]}),
        b"data: [DONE]\n"])
    chk("★★ 参数拼坏了要留记号，不能悄悄变空（空参数会让工具照跑，报错在很远的地方）",
        "_bad_args" in _sr3.tool_calls[0], str(_sr3.tool_calls[0])[:100])

    _deltas = []
    _r = LOOP.run("t", MockProvider([{"text": "完"}]), default_registry(ROOT),
                  lambda a: {"ok": True}, max_turns=2,
                  on_delta=lambda k, t: _deltas.append((k, t)))
    chk("★ Mock 不支持流式 ⇒ 静默退回整轮（不能因为多了个参数就跑挂）",
        _r["status"] == "success" and _deltas == [], "%s %s" % (_r["status"], _deltas))


    class _FakeStream(MockProvider):
        supports_stream = True

        def chat_stream(self, messages, tools, should_stop=None, on_delta=None):
            if on_delta:
                on_delta("text", "流着说")
            return Reply(text="流着说")


    _d2 = []
    _r2 = LOOP.run("t", _FakeStream([{"text": "x"}]), default_registry(ROOT),
                   lambda a: {"ok": True}, max_turns=2,
                   on_delta=lambda k, t: _d2.append((k, t)))
    chk("★★ 支持流式时真的走 chat_stream（不是加成一个摆设）",
        _r2["status"] == "success" and _d2 == [("text", "流着说")], str(_d2))

    # 流式顺序回归：本次增量必须先于定稿。晚到下一轮的残片会在界面上重新贴一份。
    _SS_STREAM_ORDER = ROOT / "runs" / "_t_stream_order"
    shutil.rmtree(_SS_STREAM_ORDER, ignore_errors=True)
    _order = []
    _s_stream_order = Session(_SS_STREAM_ORDER,
                              on_event=lambda r: _order.append(str(r.get("act") or "")))
    _r_stream_order = LOOP.run(
        "t", _FakeStream([{"text": "x"}]), default_registry(ROOT),
        lambda a: {"ok": True}, max_turns=2, session=_s_stream_order,
        on_delta=lambda k, t: _order.append("delta"),
        on_flush=lambda: _order.append("flush"))
    chk("★★ 每次模型调用的顺序是「增量 → 冲缓冲 → 定稿」，不留迟到的正文残片",
        _r_stream_order["status"] == "success"
        and _order.index("delta") < _order.index("flush") < _order.index("say"),
        str(_order))

    group("=== d117 控制台：状态不经过模型就能看见，且能真的切档 ===")
    # ★ 这一组为什么重要：只要状态得靠问才拿得到，人就只能拿模型的叙述做判断。
    #   叙述是二手的、有取舍的，而"我问你答"这个循环本身在塑造人看到的世界。
    _CO = ROOT / "runs" / "_console.html"
    _rc, _o, _e = run(["bin/console.py", "--out", str(_CO)])
    chk("静态快照出得来", _rc == 0 and _CO.exists(), (_o + _e)[:100])
    _ht = _CO.read_text(encoding="utf-8") if _CO.exists() else ""
    chk("★ 一屏里有总纲实况 / 四档成本 / 记忆树 / 最近轮次（不用问模型）",
        all(k in _ht for k in ("总纲实况", "四档成本", "记忆树", "最近几轮")), str(len(_ht)))
    _cap = CH.budget(CH.load_config(), 0)["cap"]
    chk("★ 数字是真算的（软上限就印在页面上）", str(_cap) in _ht, "软上限 %s 没出现" % _cap)
    # ★ 判「有没有引外部资源」，不是判「页面里有没有 http 字样」（2026-10-27 红了一次）。
    #   实测：provider 现在会在网络错误里写「这个请求走的是本机代理 http://127.0.0.1:xxxxx」，
    #   那段话进了控制台的"最近几轮"，于是页面正文里出现了 http ——
    #   它不是外链，是**数据**。判据搜裸词就把它当成了违规。
    #   真正的"引外部资源"只有两种：`src=/href=` 指向外站、CSS 里的 `url(http…)`。
    _bad_links = (re.findall(r'(?:src|href)\s*=\s*["\']https?://', _ht)
                  + re.findall(r'url\(\s*["\']?https?://', _ht))
    chk("★★ 自包含：不引外部资源（本地打开就能用，不联网）—— 只认资源引用，"
        "正文里出现的 URL 是数据，不算",
        not _bad_links, _bad_links[:3])

    _ct = (ROOT / "bin" / "charter.py").read_text(encoding="utf-8")
    chk("★★ 切档判断只在 loop/charter.py 一处（命令行已改调它，不再自己写回）",
        'cfg["active_mode"] =' not in _ct and "switch_mode" in _ct,
        "bin/charter.py 里还在自己赋值")

    # 写：用临时配置，不碰真实档位 —— 一个会改用户真实配置的测试没人敢跑第二遍
    _CF = ROOT / "runs" / "_console_cfg.json"
    shutil.copy2(ROOT / "harness" / "charter.json", _CF)
    import socket as _sk
    _s0 = _sk.socket()
    _s0.bind(("127.0.0.1", 0))
    _port = _s0.getsockname()[1]
    _s0.close()
    _p = subprocess.Popen([PY, "bin/console.py", "--config", str(_CF),
                           "serve", "--port", str(_port)],
                          cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        import urllib.error as _ue
        import urllib.parse as _up
        import urllib.request as _ur
        _base = "http://127.0.0.1:%d" % _port
        _up_ok = False
        for _i in range(40):
            try:
                with _ur.urlopen(_base + "/", timeout=3) as _r:
                    _up_ok = _r.status == 200 and "总纲实况" in _r.read().decode("utf-8")
                break
            except Exception:
                time.sleep(0.15)
        chk("★ 服务起得来，首页就是实况", _up_ok)

        def _post(**kw):
            _d = _up.urlencode(kw).encode()
            _rq = _ur.Request(_base + "/mode", data=_d,
                              headers={"Content-Type": "application/x-www-form-urlencoded"})
            try:
                with _ur.urlopen(_rq, timeout=5) as _r:
                    return _r.status, _r.read().decode("utf-8")
            except _ue.HTTPError as _e2:
                return _e2.code, _e2.read().decode("utf-8")

        _st, _bd = _post(mode="off")
        chk("★★ 降档立刻生效（写真的落地了）",
            CH.active_mode(CH.load_config(_CF)) == "off",
            "现在 %s" % CH.active_mode(CH.load_config(_CF)))

        _st, _bd = _post(mode="full")
        chk("★★ 升档要先确认（花出去的钱收不回来）",
            "要花更多吗" in _bd and CH.active_mode(CH.load_config(_CF)) == "off",
            "现在 %s" % CH.active_mode(CH.load_config(_CF)))

        _st, _bd = _post(mode="full", confirm="1")
        chk("★ 确认之后才真的切",
            CH.active_mode(CH.load_config(_CF)) == "full",
            "现在 %s" % CH.active_mode(CH.load_config(_CF)))

        _st, _bd = _post(mode="没有这档")
        chk("不存在的档位报 400，不乱写", _st == 400, str(_st))
    finally:
        _p.terminate()
        try:
            _p.wait(timeout=5)
        except Exception:
            _p.kill()
        _CF.unlink(missing_ok=True)
        _CO.unlink(missing_ok=True)

    group("=== d119 本地接口：任何前端都能接，且不许读到 runs/ 外面 ===")
    # ★ 为什么先做接口再做界面：界面和内核焊死的话，换前端要重写、多窗口不可能、
    #   将来要远程也不可能。接口这一层立起来，Electron / 网页 / 平板都能接，内核不动。
    _s119 = _sk.socket()
    _s119.bind(("127.0.0.1", 0))
    _p119 = _s119.getsockname()[1]
    _s119.close()
    # ★ 接口要钥匙（2026-10-26）。这里用**环境变量**给一把固定的：
    #   验收不依赖"数据目录里那把文件"，也就不会因为上一次跑留下的钥匙而飘。
    _TK = "acc-119-token"
    _SV = subprocess.Popen([PY, "bin/server.py", "--port", str(_p119)], cwd=str(ROOT),
                           env={**os.environ, "HARNESS_TOKEN": _TK},
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # 造一个假会话：不真跑模型，只验接口。跑一次真模型要花钱，验收不该依赖它。
    _FAKE = ROOT / "runs" / "api-fake"
    _FAKE.mkdir(parents=True, exist_ok=True)
    (_FAKE / "events.jsonl").write_text(
        '{"seq":1,"t":"00:00:01","act":"llm","turn":1}\n'
        '{"seq":2,"t":"00:00:02","act":"say","text":"hi"}\n', encoding="utf-8")
    try:
        import urllib.error as _ue2
        import urllib.request as _ur2

        def _g(pth, key=True):
            # ★ 默认带钥匙；`key=False` 用来验"没钥匙就该被拒"。
            hd = {"X-Harness-Token": _TK} if key else {}
            try:
                with _ur2.urlopen(_ur2.Request("http://127.0.0.1:%d%s" % (_p119, pth),
                                               headers=hd), timeout=4) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except _ue2.HTTPError as e:
                return e.code, {}

        def _p(pth, obj):
            d = json.dumps(obj).encode("utf-8")
            rq = _ur2.Request("http://127.0.0.1:%d%s" % (_p119, pth), data=d,
                              headers={"Content-Type": "application/json",
                                       "X-Harness-Token": _TK})
            try:
                with _ur2.urlopen(rq, timeout=6) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except _ue2.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        _ok = False
        for _i in range(40):
            try:
                _st, _h = _g("/api/health")
                _ok = _st == 200 and bool(_h.get("ok"))
                break
            except Exception:
                time.sleep(0.15)
        chk("★ 服务起得来", bool(_ok))

        _st, _s = _g("/api/state")
        chk("★ 状态接口给出档位/字符/每档成本（前端不用自己算一遍）",
            bool(_s.get("mode")) and _s.get("chars", 0) > 0
            and len(_s.get("modes") or []) >= 3, str(_st))

        _st, _ss = _g("/api/sessions?limit=5")
        chk("会话列表能出", any(x["id"] == "api-fake" for x in _ss.get("sessions") or []),
            str(_st))

        _st, _e1 = _g("/api/sessions/api-fake/events?after=0")
        _st2, _e2 = _g("/api/sessions/api-fake/events?after=1")
        chk("★★ 增量事件（after=N 只给后面的 —— 界面靠它不重复渲染）",
            len(_e1.get("events") or []) == 2 and len(_e2.get("events") or []) == 1,
            "%s / %s" % (len(_e1.get("events") or []), len(_e2.get("events") or [])))

        _bad = [_g("/api/sessions/../../loop/events")[0],
                _g("/api/sessions/..%2f..%2floop/events")[0],
                _g("/api/sessions/nope/events")[0]]
        chk("★★ 路径穿越一律 404（接口能把文件内容读出来，路径可控就是任意文件读取）",
            _bad == [404, 404, 404], str(_bad))

        _st, _reply = _p("/api/sessions", {"task": "旧接口不应启动此任务"})
        chk("旧创建入口明确退役", _st == 410 and
            _reply.get("code") == "legacy_session_write_retired", str(_st))
        _st, _ = _p("/api/mode", {"mode": "没有这档"})
        chk("不存在的档判 400，且不改配置", _st == 400, str(_st))

        _st, _r = _p("/api/sessions/api-fake/stop", {"why": "验收"})
        _cp = _FAKE / "control.json"
        chk("★★ 暂停接口写 control.json（界面叫停和命令行走同一条路，不 kill 进程）",
            _st == 200 and _cp.exists() and "验收" in _cp.read_text(encoding="utf-8"),
            str(_st))

        # ★ 这条守的是"静默失败"：python 一启动就挂时，事件流里一个字节都没有，
        #   失败原因只在 run.log 里。界面读不到它，用户看到的就是"点了没反应"。
        (_FAKE / "run.log").write_text("Traceback: 缺配置 HARNESS_API_KEY\n",
                                       encoding="utf-8")
        _st, _lg = _g("/api/sessions/api-fake/log")
        chk("★★ 能读到子进程原样输出（失败原因只在这里）",
            _st == 200 and "缺配置" in (_lg.get("log") or ""), str(_st))
    finally:
        _SV.terminate()
        try:
            _SV.wait(timeout=5)
        except Exception:
            _SV.kill()
        shutil.rmtree(_FAKE, ignore_errors=True)

    group("=== d120 门禁：装在调用之前，而且真的拦住 ===")
    # ★ 为什么这一组必须有「真跑一次」：只验 policy.check() 返回 False，
    #   证明不了 loop 真的调了它。而"策略写好了但没接上"是这类改动最常见的失败方式。
    _PO = Policy("workspace", root=ROOT)
    chk("工作目录内写 ⇒ 放行（这是能干活的下限）",
        _PO.check("write_file", {"path": str(ROOT / "runs" / "x.md")})[0])
    # ★ 路径换成"工作目录外、但**不在底线清单里**"的那种（2026-10-26）：
    #   原来用 `C:/Windows/...`，而系统目录现在被底线拦了 —— 于是理由变成
    #   「系统关键位置」，这条判据就会因为"理由里没有「外」字"而假红。
    #   这条判据要测的是**档位的边界**，不是底线；两者别混在一处测。
    _ok, _why = _PO.check("write_file", {"path": "C:/Users/Administrator/WorkBuddy/__no.txt"})
    chk("★★ 工作目录外写 ⇒ 拒", not _ok and "外" in _why, _why[:60])
    _ok, _why = _PO.check("read_file", {"path": "C:/Windows/win.ini"})
    chk("★★ 工作目录外读 ⇒ 拒（防的不是看，是把凭据读走后发出去）", not _ok, _why[:60])
    _ok, _why = _PO.check("write_file", {"path": str(ROOT / ".git" / "config")})
    chk("★★ 写 .git ⇒ 拒（改了仓库状态，diff 里还看不见）", not _ok and ".git" in _why,
        _why[:60])
    _ok, _why = _PO.check("run_check", {"cmd": ["rm", "-rf", "/tmp/x"]})
    chk("★★ 命令里有不可逆动作 ⇒ 拒", not _ok and "不可逆" in _why, _why[:60])
    chk("readonly 下不许写",
        not Policy("readonly", root=ROOT).check(
            "write_file", {"path": str(ROOT / "a.md")})[0])
    # ★ 2026-10-26 改口径：`trusted` **不再是"全放"**。
    #   它只关掉"逐条问你"，底线（凭据 / 系统写 / 自我放权）照旧 —— 因为用户最后都会选它，
    #   那一档必须有底线，否则等于没有。所以这里拆成两条：普通越界放行、底线仍拦。
    chk("trusted 放行工作目录外的**普通**路径（调试用；发布版不许默认它）",
        Policy("trusted", root=ROOT).check(
            "write_file", {"path": "C:/Users/Administrator/WorkBuddy/x"})[0])
    chk("★★★ 但 trusted **不是全放**：底线清单仍然拒（这条是这次改动的全部意义）",
        not Policy("trusted", root=ROOT).check("write_file", {"path": "C:/Windows/x"})[0])

    # 真跑一次：让模型去写工作目录外的文件，看它被拦住、且文件确实没生成
    _OUT_GATE = Path("C:/Windows/__harness_should_not_exist.txt")
    try:
        if _OUT_GATE.exists():
            _OUT_GATE.unlink()
    except Exception:
        pass
    _GS = ROOT / "runs" / "_gate_sess"
    shutil.rmtree(_GS, ignore_errors=True)
    _rg = LOOP.run("t", MockProvider([{"tool": "write_file",
                                       "args": {"path": str(_OUT_GATE), "content": "x"}},
                                      {"text": "完"}]),
                   default_registry(ROOT), lambda a: {"ok": True}, max_turns=3,
                   policy=Policy("workspace", root=ROOT), session=Session(_GS))
    _acts = [x.get("act") for x in _rg["actions"]]
    chk("★★ 真跑时事件里出现 denied（说明 loop 真的调了门禁）",
        "denied" in _acts, str(_acts[:8])[:100])
    chk("★★ 而且文件确实没被创建（拦住了，不是只记了一笔）",
        not _OUT_GATE.exists(), str(_OUT_GATE))
    shutil.rmtree(_GS, ignore_errors=True)

    group("=== d121 桌面入口、Electron 隔离与旧会话读取契约 ===")
    _PKG = ROOT / "desktop" / "package.json"
    chk("桌面入口文件齐全（package.json、main.js、React 入口）",
        _PKG.exists() and (ROOT / "desktop" / "main.js").exists()
        and (ROOT / "desktop" / "renderer-v2" / "index.html").exists())
    if _PKG.exists():
        _pkg = json.loads(_PKG.read_text(encoding="utf-8"))
        chk("入口指向 main.js", _pkg.get("main") == "main.js", str(_pkg.get("main")))
        chk("★ 启动命令最终交给 launch.cjs",
            (_pkg.get("scripts", {}).get("start") or "").split(" && ")[-1] == "node launch.cjs",
            str(_pkg.get("scripts")))

    # ★ 实测踩到：双击 run.js 会弹「Microsoft JScript 编译错误 800A03EA」——
    #   Windows 把 .js 关联给 Windows Script Host（ES3 引擎，连 const 都不认）。
    #   那个错误和项目无关，但用户看到的就是一个崩溃弹窗。
    #   ⇒ 启动器改名 .cjs，入口只留 start.bat。
    chk("★★ 双击入口是 start.bat，且 .js 启动器已不存在（否则用户会双击它）",
        (ROOT / "desktop" / "start.bat").exists()
        and (ROOT / "desktop" / "launch.cjs").exists()
        and not (ROOT / "desktop" / "run.js").exists(), "入口文件不对")
    _lc = ROOT / "desktop" / "launch.cjs"
    _bat = ROOT / "desktop" / "start.bat"
    if _lc.exists() and _bat.exists():
        chk("★★ 两条启动路径都清掉了 ELECTRON_RUN_AS_NODE"
            "（不清就退化成 node，报一个看起来像代码 bug 的错）",
            "ELECTRON_RUN_AS_NODE" in _lc.read_text(encoding="utf-8")
            and "ELECTRON_RUN_AS_NODE" in _bat.read_text(encoding="utf-8"),
            "有一边没清")

    _MJ = ROOT / "desktop" / "main.js"
    if _MJ.exists():
        _mj = _MJ.read_text(encoding="utf-8")
        chk("★★ nodeIntegration 关着、contextIsolation 开着"
            "（界面不需要 Node，关掉等于去掉一条「页面能碰系统」的路）",
            "nodeIntegration: false" in _mj and "contextIsolation: true" in _mj,
            "开关没关")
        chk("★★ 门禁级别由主进程启动参数决定，不由页面决定",
            "'--policy'" in _mj and "HARNESS_POLICY" in _mj, "没在启动参数里定 policy")

    _NODE = shutil.which("node")
    if _NODE and _MJ.exists():
        _r = subprocess.run([_NODE, "--check", str(_MJ)], capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
        chk("★ main.js 语法过得去", _r.returncode == 0, (_r.stderr or "")[:100])
    else:
        # 原来写 `chk(..., False, "没有 node")` —— 文案自己写着"这不等于通过"，
        # 却按失败计数。用户点出来的正是这个：失败和"没验"被混成一件事。
        skip("main.js 语法检查", "这台机器没有 node")

    # 会话、停止和事件回放的桌面联调由 tools/accept_electron.cjs 的分组验收覆盖。
    _srv_d121 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 旧会话读取仍保留状态和列表接口",
        'if path == "/api/state":' in _srv_d121 and 'if path == "/api/sessions":' in _srv_d121)
    chk("★ 旧会话后端提供事件增量和停止接口",
        'rest[1] == "events"' in _srv_d121 and 'path.endswith("/stop"):' in _srv_d121)
    chk("★★ 旧事件展示文案写入 line，保留原始 text",
        'r["line"] = fmt_event(r)' in _srv_d121
        and 'r["text"] = fmt_event' not in _srv_d121)

    group("=== d122 启动链路：找不到 Python 要能说出来，且别让代理截胡 ===")
    # ★ 这三条对应一次真实的「输入发不出去」：
    #   系统 PATH 里的 python 是应用商店的空壳 ⇒ 服务没起 ⇒ 页面请求全失败 ⇒ 一个提示都没有。
    _FP = ROOT / "desktop" / "find-python.cjs"
    chk("★ 有 Python 探测，且明确排除应用商店空壳",
        _FP.exists() and "WindowsApps" in _FP.read_text(encoding="utf-8"),
        "没排除 WindowsApps")
    _N3 = shutil.which("node")
    if _N3 and _FP.exists():
        _r3 = subprocess.run(
            [_N3, "-e", "const{findPython}=require('./desktop/find-python.cjs');"
                        "const p=findPython();console.log(p?p.exe:'NONE')"],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace")
        _exe2 = (_r3.stdout or "").strip()
        chk("★★ 真跑一次探测：选中的是可执行的、非空壳的解释器",
            bool(_exe2) and "NONE" not in _exe2 and "WindowsApps" not in _exe2,
            _exe2[:90])
    else:
        # 跳过 ≠ 失败。两态时只能写 False，于是"全绿"里长期夹着"没验"。
        skip("探测实测（本我按锚点挂批注那条）", "这台机器没有 node")

    _MJ2 = ROOT / "desktop" / "main.js"
    _mj2 = _MJ2.read_text(encoding="utf-8") if _MJ2.exists() else ""
    chk("★★ 关掉系统代理（否则连 127.0.0.1 都被转发，页面全部 Failed to fetch）",
        "no-proxy-server" in _mj2, "没有这个开关")
    chk("★★ 启动期的错误要带进页面（只打在主进程日志里，用户看不到）",
        "bootError" in _mj2 and "query" in _mj2, "没传")

    # ★★ 实测踩到：日志里有 `⇒`（U+21D2），Windows 管道默认 GBK 编不出来，
    #    抛 UnicodeEncodeError，**一个日志字符把整个任务打崩**。
    #    这是"把输出从 DEVNULL 改成 run.log"之后才暴露的 —— 之前丢弃，所以永远不崩。
    _rt3 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    _sv3 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 两边都强制 UTF-8 输出（缺一边就会因为一个符号崩掉整轮）",
        'reconfigure(encoding="utf-8"' in _rt3 and "PYTHONIOENCODING" in _sv3,
        "run-task 或 server 有一边没设")
    chk("★★ 而且 errors=replace：编不出的字显示成 ?，绝不能因为日志崩任务",
        'errors="replace"' in _rt3, "没有 replace")

    group("=== d124 选层：按各层自己声明的 priority，不再靠手写名单 ===")
    # ★ 为什么要有这一组：手写名单和层自己的声明已经双向脱节过一次 ——
    #   该带的（记忆维护 priority 15「任何会话开始」）没带，
    #   不该带的（守卫与判据 priority 45「改检查器时才读」）带了，而且占了三层的 58%。
    #   字段写在每个层文件开头没人读，等于没有。
    import tempfile as _tf
    import shutil as _sh4
    _T4 = Path(_tf.mkdtemp(prefix="hf_layers_"))
    (_T4 / "tree").mkdir()


    def _mk4(n, pr, body):
        (_T4 / "tree" / (n + ".md")).write_text(
            "<!-- wb-layer\nid: %s\npriority: %s\nreads_when: 测试用\n-->\n\n%s\n" % (n, pr, body),
            encoding="utf-8")


    _mk4("A", 10, "a" * 100)
    _mk4("B", 20, "b" * 100)
    _mk4("C", 30, "c" * 5000)
    (_T4 / "tree" / "_index.md").write_text("<!-- wb-layer\npriority: 1\n-->\n索引\n",
                                            encoding="utf-8")
    _C4 = {"roots": [str(_T4)], "charter": [],
           "modes": {"x": {"auto": True, "max_chars": 250},
                     "y": {"auto": True, "max_chars": 100000},
                     "z": {"layers": ["C"], "auto": False}},
           "active_mode": "x"}
    chk("★ 按 priority 装，装到预算为止（不超）",
        CH.active_layers(_C4) == ["A", "B"], str(CH.active_layers(_C4)))
    chk("★★ `_` 开头的不算层（它们自己写着「不算一层」）",
        "_index" not in CH.active_layers(_C4), str(CH.active_layers(_C4)))
    _C4y = dict(_C4)
    _C4y["active_mode"] = "y"
    chk("★ 预算够就装得下大的", "C" in CH.active_layers(_C4y), str(CH.active_layers(_C4y)))
    chk("★★ 显式名单仍然优先（人工精确控制要压得住自动）",
        CH.active_layers(_C4) != ["C"] and CH.active_layers({**_C4, "active_mode": "z"}) == ["C"],
        str(CH.active_layers({**_C4, "active_mode": "z"})))
    _sh4.rmtree(_T4, ignore_errors=True)

    # 真实树上验一次 —— 这才是这组的意义（上面是自洽的机制测试，这里是实际效果）
    _cfg4 = CH.load_config()
    _root4, _ = CH.resolve_root(_cfg4.get("roots") or [])
    if _root4 is not None:
        _lay4 = CH.active_layers({**_cfg4, "active_mode": "full"}, _root4)
        chk("★★ 真实树：full 带上了「任何会话开始」却曾被漏掉的那层",
            any("记忆维护" in x for x in _lay4), str(_lay4))
        # ★ 这条原来守的是「full 不带守卫那层」—— 理由是旧树里那层是**工程说明**
        #   （只在改检查器时才读）。换了新树之后性质变了：新树的守卫层写的是
        #   「不可逆动作先停」「缺钥匙 vs 缺批文」「判据不能被判者自己改」，
        #   那些是**模型每轮都要遵守的行为准则**，不是实现说明 ⇒ 应该进 full。
        chk("★★ 真实树：full 带上「守卫」那层（它是行为准则，不是实现说明）",
            any("守卫" in x for x in _lay4), str(_lay4))
        _gt4 = (ROOT / "memory" / "tree" / "L3.守卫与判据.md")
        chk("★★ 守卫层里写着「不可绕过」和「缺钥匙不是缺批文」",
            _gt4.exists() and "不可逆动作先停" in _gt4.read_text(encoding="utf-8")
            and "钥匙" in _gt4.read_text(encoding="utf-8"), "内容缺")
    else:
        skip("记忆树能读成「层 → 节点」", "树的根不可达")

    group("=== d125 会话多轮：同一个会话里能接着说，不是每句都开新的 ===")
    # ★ 用户第一条抱怨就是这个：每次输入都新开一个目录，上一句的上下文全丢。
    #   那不叫会话。内核早就有 resume（存档/续跑/总纲冻结都验过），缺的是"接一句"的入口。
    _rc, _o, _e = run(["bin/run-task.py", "--say", "接着说", "--out", "o.md"])
    chk("★★ --say 必须配 --resume（它是「接着聊」，不是「开新活」）",
        _rc == 4 and "resume" in (_o + _e), "%s %s" % (_rc, (_o + _e)[:80]))
    _rc, _o, _e = run(["bin/run-task.py", "--task", "x.md", "--say", "接着说",
                       "--out", "o.md"])
    chk("★★ --say 和 --task 不能同时给（一个接着聊，一个开新活）",
        _rc == 4 and "--task" in (_o + _e), "%s %s" % (_rc, (_o + _e)[:80]))

    _rt5 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★ 续跑时把新话**追加**到历史末尾，而不是替换历史",
        'list(_resume_msgs) + [Msg("user", _say)]' in _rt5,
        "没找到追加那行")
    _sv5 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 有「接着聊」的接口，且它复用 _start 之外的一条路"
        "（混成一个接口，契约和产物就会跟着变）",
        "/say" in _sv5 and "def _continue" in _sv5, "没接")

    group("=== d126 不再空烧 20 轮 + 会话能删 ===")
    _sv6 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 续聊也接受轮数上限（否则「接着说一句」又跑满 20 轮）",
        "def _continue(d: Path, text: str, min_reads=None" in _sv6, "续聊没接")
    chk("★★ 删除要显式 confirm，且不许删正在跑的（不可逆动作的两道关）",
        "/delete" in _sv6 and 'body.get("confirm")' in _sv6 and "还在跑，别删" in _sv6,
        "删除接口不够严")

    group("=== d127 输出呈现：对齐 Codex 的五类结构 ===")
    _lp7 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    chk("★★ 后端把思考内容记进事件（否则界面没东西可折叠）",
        "reasoning=_rs[:3000]" in _lp7 and "reasoning_more" in _lp7, "没记")
    _rt7 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★ 用户那句话也进事件流（否则只看得到它说，看不到你问的是什么）",
        '_sess.emit("user"' in _rt7, "没记")

    group("=== d128 判据不再当关卡：模型说完就认（但如实记录未过）===")
    # ★ 用户原话：「max_turn 太不灵活了，太死板了……没法确定这个活是否干完了，
    #   反而在阻碍整个 loop 的正常运作」。
    #   原来判据不过就一直喂回去，直到判据过或轮数用完 —— 闲聊永远达不到判据就跑满，
    #   模型说"做不到"也没有出口。同行（Codex/Claude Code）是：模型给出最终回复就算完成，
    #   轮数只是防死循环的保险丝。
    _p8 = MockProvider([{"text": "我做完了"}, {"text": "确实做完了"}])
    _r8 = LOOP.run("t", _p8, default_registry(ROOT),
                   lambda a: {"ok": False, "reason": "还差 800 字"},
                   max_turns=8)
    # ★★ 用户：「两轮判定严格按照 claude code 和 codex 的做法去做，不要我们自己自创」。
    #   同行的循环里没有"判据不过就喂回去"这一步 —— 模型给出最终答复就是完成。
    chk("★★ 判据一直不过也**不喂回去**（同行没有这个循环，那是我们自创的）",
        len(_p8.seen) == 1, "跑了 %d 轮" % len(_p8.seen))
    chk("★★ 判据未过如实记成 verify_unmet（不是假装通过，也不再叫 overruled）",
        _r8["status"] == "success"
        and any(x.get("act") == "verify_unmet" for x in _r8["actions"]),
        "%s / %s" % (_r8["status"], [x.get("act") for x in _r8["actions"]][-3:]))
    chk("★ 收尾理由里写清「判据未过」", "判据未过" in str(_r8.get("why") or ""),
        str(_r8.get("why"))[:70])

    group("=== d129 该问人的时候能停下来问，不许自己编一个答案 ===")
    # ★ 用户原话：「还要保证 ai 需要进行询问的时候能及时停下来询问人……
    #   而不是自己编一个需求继续往下做。」
    #   这是"不限轮数"的必要配套：轮数放开之后，缺信息还继续猜会朝错的方向跑很远。
    _p9 = MockProvider([{"tool": "ask_human", "args": {"question": "要中文还是英文？"}},
                        {"text": "不应该走到这里"}])
    _r9 = LOOP.run("t", _p9, default_registry(ROOT), lambda a: {"ok": True}, max_turns=0)
    chk("★★ 调 ask_human ⇒ 立刻停在 needs_human（不是继续做完）",
        _r9["status"] == "needs_human", _r9["status"])
    chk("★★ 而且只跑了 1 轮 —— 一个问题都不许自己编答案往下走",
        _r9["turns"] == 1, str(_r9["turns"]))
    chk("★ 问题原文进了事件流（界面才显示得出来）",
        any(a.get("act") == "ask_human" and "中文还是英文" in str(a.get("question"))
            for a in _r9["actions"]),
        str([a.get("act") for a in _r9["actions"]])[-4:])
    chk("★ 工具注册表里有它（否则模型根本不知道能问人）",
        "ask_human" in default_registry(ROOT).names(), "没注册")

    group("=== d130 项目空间：一个文件夹就是一个项目（按 cwd 分组）===")
    # ★ 用户：「我们是否可以自己设计一个项目级文件夹？……很多代码小白是没有仓库这个概念的。」
    #   其实不用自己设计：Claude 读的是 ./CLAUDE.md，从没要求那是 git 仓库 ——
    #   项目边界就是**当前目录**。而我们的 session.json 里一直存着 cwd。
    #   ⇒ 项目 = 一个文件夹，多个会话按 cwd 归到一起。零新概念。
    _sv10 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 会话列表带 cwd（分组靠它，不需要新字段）",
        '"cwd": _cwd or str(APP)' in _sv10, "没返回 cwd")
    chk("★★ 新会话可以指定 cwd，且校验目录存在"
        "（workspace 门禁是按这个目录划界的 —— 界线划错，门禁就形同虚设）",
        'args += ["--cwd", str(_cd)]' in _sv10 and "if not _cd.is_dir()" in _sv10,
        "没接 cwd")
    # ── 十八、会话列表的边界（2026-10-26 用户报「冒出空白会话、删还删不掉」）──
    chk("★★★ **看得见 ⊆ 打得开**：列表只放 `runs/<id>` 一层，且和 `_resolve_sid` 同范围"
        "（原来列表 rglob 扫两层、删除只认一层 ⇒ 看得见、点不动，报「没有这个会话」）",
        "def _is_visible" in _sv10 and "len(rel.parts) != 1" in _sv10
        and "RUNS.rglob" not in _sv10, "两套范围")
    chk("★★ 路径上**任何一段**带下划线都不进左栏"
        "（`_trash/api-fake-123` 自己不带下划线，漏进了左栏）",
        "any(part.startswith(\"_\") for part in rel.parts)" in _sv10, "只查了最后一层")
    chk("★★ 反过来「打得开但看不见」允许：探针的 `_probe_*` 要能调接口，但不占左栏"
        "（两个方向混成一个判定，就会出现「探针自己把自己的接口挡死」）",
        "def _is_visible" in _sv10 and "def _is_sess_dir" in _sv10
        and "return _is_sess_dir(d)" in _sv10, "两个方向没分开")

    _w18 = ROOT / "runs"
    (_w18 / "_t_x18").mkdir(parents=True, exist_ok=True)
    (_w18 / "_t_x18" / "task.md").write_text("x", encoding="utf-8")
    (_w18 / "_trash" / "deep-x18").mkdir(parents=True, exist_ok=True)
    (_w18 / "_trash" / "deep-x18" / "events.jsonl").write_text("{}\n", encoding="utf-8")
    (_w18 / "ok-x18-probe").mkdir(parents=True, exist_ok=True)
    (_w18 / "ok-x18-probe" / "task.md").write_text("x", encoding="utf-8")
    _ns18 = {"RUNS": _w18}
    try:
        exec("from pathlib import Path\n" + _sv10[_sv10.index("def _is_sess_dir"):
             _sv10.index("def _events")], _ns18)
        _f18 = _ns18["_is_visible"]
        _r18 = {"under": _f18(_w18 / "_t_x18"),
                "nested": _f18(_w18 / "_trash" / "deep-x18"),
                "normal": _f18(_w18 / "ok-x18-probe")}
    except Exception as e:
        _r18 = {"err": "%s: %s" % (type(e).__name__, e)}
    import shutil as _sh18
    for _d18 in ("_t_x18", "_trash/deep-x18", "ok-x18-probe"):
        _sh18.rmtree(_w18 / _d18, ignore_errors=True)
    chk("★★★ 真跑：下划线目录不进列表、嵌在 `_trash` 里的不进、正常 `runs/<id>` 进",
        _r18 == {"under": False, "nested": False, "normal": True}, _r18)

    group("=== d131 对话模式 + 本我接进流程 ===")
    # ★ 实测踩到：「一问一答」选完说一句"收到"，判据回「还没有把东西写进 out.md」，
    #   模型被赶去读文件写产物，**一句话烧了 16 次模型调用**。
    #   根因：代理判据要求必须有产物文件，而聊天根本不写文件。
    _rt11 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★ 两个门槛都为 0 ⇒ 没有机器能判的标准（给出答复就算完，不要求产物）",
        "没有机器能判的完成标准" in _rt11, "没这个分支")
    chk("★★★ 这句话不能写成「对话模式」—— L0/L1/L2 派活时也走这条路（人在场、不给契约），"
        "而「对话模式」会让执行者以为随便交差就行；它是直接进上下文的",
        "对话模式：它给了答复就算完" not in _rt11, "派活场景还在被说成聊天")
    chk("★★ 服务端默认判据也是 0/0（对话模式）"
        "—— 不再替所有人预设「读 3 个文件、写 800 字」这种自己造的限制",
        '"--min-reads", type=int, default=0' in _rt11, "还是 3/800")

    group("=== d132 凭据的写入口只有一个（models.json），credentials.env 只读 ===")
    _sv12 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    _md12 = (ROOT / "loop" / "models.py").read_text(encoding="utf-8")
    # ★ 原来这里有一整套「界面直接改 credentials.env」的写实现，判据也在验它的语义
    #   （空值不覆盖、`__CLEAR__` 才清）。2026-10-26 加了档案制之后，那套成了**第二条写路**，
    #   而且它的优先级更低 —— 于是"在旧面板改了，跑起来没变化"。
    #   ⇒ 实现和判据一起删，换成"只有一个写入口"这一条。判据跟着实现走，不留纪念品。
    chk("★★★ 服务端没有第二个写凭据的地方（两条路都能写、只有一条能生效，"
        "那条无效的路就是最贵的坑）",
        "def _creds_write" not in _sv12 and '"/api/creds"' not in _sv12, "还有旧写入口")
    chk("★★ 写模型只有 `loop/models.py`（它统一管落点、权限、原子替换）",
        "def upsert" in _md12 and "def save" in _md12 and "os.replace" in _md12, "没有统一写入口")
    chk("★★ 凭据路径可被 HARNESS_CREDS 覆盖（测试不能拿真凭据当试验田）",
        "HARNESS_CREDS" in (ROOT / "loop" / "provider.py").read_text(encoding="utf-8"),
        "没覆盖")

    group("=== d133 卡死的两个成因都堵上了 ===")
    # ★ 用户报「直接卡死了，甚至没法进行下一轮对话」。
    #   查下来：任务早就跑完了（end 事件、报告、看板都在），但界面一直显示"在跑"。
    _rt13 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★ 本我只要产出文件在就算成功，**不看退出码**"
        "（review.py 写完文件后还有一步，那步失败会把退出码带成 1 —— 实测被误判成「跳过」）",
        "out.stat().st_size > 0" in _rt13, "还在看 returncode")

    group("=== d134 并行 / 思考实时可见 / 首屏即加载 ===")
    _rt14 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★ 租约按**会话**加锁，不按 cwd"
        "（按 cwd 的话同一项目里第二个会话只能干等 —— 用户：那是伪装成并行的串行）",
        "_run_dir = resume_p if a.resume else session_p" in _rt14
        and "_lease = Lease(_run_dir, _run_dir.name)" in _rt14
        and _rt14.index("session_p = allocate_session_directory()")
        < _rt14.index("_lease = Lease") < _rt14.index("if a.resume:"),
        "还按 cwd 锁，或加锁晚于恢复材料消费")
    chk("★★ 思考增量实时落盘（llm 事件要整轮结束才写，靠它才能边想边看）",
        'kind == "reasoning"' in _rt14 and "think.txt" in _rt14, "没落盘")
    chk("★ 每轮开始清掉上一轮的草稿（思考和正文都要清，否则会被当成这一轮的）",
        "for _p in (_think_path, _stream_path)" in _rt14, "没清")
    _sv14 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 有读实时思考的接口", '"think"' in _sv14, "没接口")

    group("=== d136 流式打字 / 头像 / 时间戳 ===")
    _rt16 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★ 正文增量实时落盘（和思考同一条路，才可能边生成边出字）",
        '_stream_path' in _rt16 and 'kind == "text"' in _rt16, "没落盘")
    _sv16 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 有读实时正文的接口", '"stream"' in _sv16, "没接口")

    group("=== d141 正文截断：截得够大，并且截了要说出来 ===")
    # ★ 用户：「agent 的输出正文不要设置太小的截断上限，而且截断了要由系统通知……
    #   要不然我看着 agent 的回复有点搞不懂是他输出有问题还是我们的输出限制太严格。」
    #   原来 say 只存 500 字，而流式草稿是全文 —— 流式时看得到、结束后变半截，
    #   这个不一致本身就在制造"是不是模型坏了"的疑问。
    _lp21 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    chk("★★ say 不再截到 500 字（500 字连一段完整解释都装不下）",
        "[:500])" not in _lp21, "还在截 500")
    chk("★★ 截到 2 万字，并带 truncated / full_len 标记",
        "truncated=len(_say_txt) > 20000" in _lp21 and "full_len=len(_say_txt)" in _lp21,
        "没标记")

    group("=== d142 正文不再被摘要覆盖 / 气泡不被布局样式串味 / 流式逐字 ===")
    # ★ 这一组的起因是用户三句话：
    #   「agent 输出总结一直有问题，他只输出了这么一小段就没了」
    #   「对话框的实际大小明显被挤压了，时间戳都被挤成了竖行」
    #   「我想要的输出动态就是一比一复刻 workbuddy 这种文字跳出来的感觉」
    #   三条查下来是三类不同的错：字段覆盖、CSS 重名、刷新粒度太粗。

    _srv22 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 接口不许拿摘要覆盖正文（say 正文就存在 text 里）",
        'r["line"] = fmt_event(r)' in _srv22 and 'r["text"] = fmt_event' not in _srv22,
        "还在覆盖 text")
    chk("★ 摘要另起一列叫 line", 'r["line"]' in _srv22, "没有 line 字段")

    group("=== d144 本我审的必须是这一轮（不许退回别人的文件） ===")
    # ★ 实测坐实的一个真错：server 启动任务时**不传 --trace** ⇒ run-task 的 trace 为 None
    #   ⇒ 不写轨迹 ⇒ 本我拿不到 --trace ⇒ review.py 退回自己的默认值
    #   ⇒ 本我审的是 runs/loop-render.jsonl（10 月 23 日那一轮）和
    #     runs/round-01/done.json（另一件事的契约 r1—r5），
    #   还交出一份编号、锚点、结构都正常的批注 —— 错得一点声音都没有。
    #   ★ "默认值指向别人的文件"比"没有默认值"坏得多。
    _srv24 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 服务起任务时把轨迹落到会话目录（不传 trace ⇒ 本我审的是别人）",
        '"--trace", str(d / "trace.jsonl")' in _srv24, "没传轨迹")
    chk("★ 接着说那条路径也传（否则续聊的那一轮又没轨迹）",
        _srv24.count('str(d / "trace.jsonl")') >= 2, "续聊没传")
    _rv24 = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
    chk("★★ review.py 的三个默认值不许指向别人的文件",
        'ap.add_argument("--trace", default=""' in _rv24
        and 'default=str(ROOT / "runs" / "loop-render.jsonl")' not in _rv24
        and 'runs" / "round-01" / "done.json")' not in _rv24, "还在指向别人")
    chk("★ 没给 --trace 直接拒绝跑（不拿空轨迹硬审）",
        "没给 --trace" in _rv24, "没拦")

    group("=== d145 本我有手：能核实，不能改 ===")
    # ★ 用户：「本我有工具的话，可以验证哪些地方是自我在撒谎，比如我跑了，结果不一致。
    #   如果本我没有产出结果性的东西，那我可能也不会多看本我的汇报。」
    #   实测已经抓到一次：本我读了 bin/render.py 看到 total_chars=15746，
    #   而自我当时自称"读到 10867 字符/全文" —— 这种话只读流水是核不出来的。
    _pol25 = Policy
    chk("★★ verify 档：读放行", _pol25("verify", root=ROOT).check("read_file", {"path": "README.md"})[0], "被拦了")
    chk("★★ verify 档：写拒绝（能核不等于能改）",
        not _pol25("verify", root=ROOT).check("write_file", {"path": "x.md"})[0], "居然能写")
    chk("★★ verify 档：能跑检查命令（只读档不让跑，于是它只能「没看到你跑过」）",
        _pol25("verify", root=ROOT).check("run_check", {"cmd": ["python", "bin/accept.py"]})[0], "跑不了")
    chk("★★ verify 档：不可逆命令照样拦（它读的轨迹是模型写的，可能被诱导）",
        not _pol25("verify", root=ROOT).check("run_check", {"cmd": ["rm", "-rf", "/"]})[0], "放过了 rm -rf")

    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("_rv25", ROOT / "bin" / "review.py")
    _rv = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_rv)
    _reg = _rv._verify_registry(ROOT)
    chk("★★ 本我的工具集建得起来（函数名写错时会静默退化成「只能读流水」）",
        _reg is not None and len(_reg.schemas()) >= 2,
        "建不起来 —— 本我就只剩读后感")
    chk("★★ 工具集里**一个写工具都没有**",
        bool(_reg) and _reg.get("write_file") is None and _reg.get("edit_file") is None,
        "混进了写工具")
    chk("★ 有读文件和跑命令这两样（核实的下限）",
        bool(_reg) and _reg.get("read_file") is not None and _reg.get("run_check") is not None,
        "缺工具")
    chk("★★ 工具结果落成 benni-verify.json（给了工具不记，等于换个方式不可核）",
        "benni-verify.json" in _rt25 if (_rt25 := (ROOT / "bin" / "review.py").read_text(encoding="utf-8")) else False,
        "没记录")
    chk("★ 没动手核时明说「只能算读后感」",
        "只能算读后感" in _rt25, "没标注")
    chk("★★ 回填的工具调用要转成 API 形状（原样发 GLM 报「工具类型不能为空」）",
        '"type": "function"' in _rt25, "还是内部格式")

    # ★ 清理测试留下的目录 —— 不清理的话每次跑验收都会在 runs/ 下留一个空壳，
    #   而"干净仓库"这件事就没法用 git status 一眼检查了。
    for _d in (ROOT / "runs" / "_t_trace",):
        try:
            if _d.exists():
                shutil.rmtree(_d)
        except Exception:
            pass

    group("=== d146 每个任务开工前都要有一份契约 ===")
    # ★ 用户：「现在就做，我认为这个契约还蛮重要的。」
    #   查下来 contract.py 那套（校验 / 哈希锁 / 逐条跑 check）早就齐了，
    #   但**没有任何代码生成 done.json** —— 于是几十轮任务全部退回代理指标：
    #   判"读了几文件、写了几字"，不判"做对没有"。这不是降级，是降级到判错。
    _cd26 = (ROOT / "loop" / "contract_draft.py").read_text(encoding="utf-8")
    _rt26 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")

    # ★ 2026-10-29 口径反过来了（用户报的）：原来**默认起草并自己锁**，
    #   于是出题和判题成了同一个进程连着做的两件事，而且它跑在会话里、
    #   看起来像 loop 的一轮。现在默认**不**起草，要就显式 --draft-contract。
    chk("★★★ 默认**不**起草契约，要就显式 `--draft-contract` ——"
        "原来的默认是「起草 + 自己锁」，那等于出题的人替人宣布了题目没问题",
        "a.draft_contract" in _rt26 and "--draft-contract" in _rt26,
        "又在默认起草了")
    chk("★★ 起草失败要**说出来**，不许静默退回代理指标",
        "没起草出来" in _rt26 and "只能用代理指标" in _rt26, "静默退回了")
    # ★ 2026-10-29：原来断言"起草完就地锁"。那个理由（动手之后锁 = 允许边做边调低）
    #   没错，错的是**谁锁** —— 自动锁等于让起草的人替人做了那个宣布，
    #   而之后哈希对上了，那份契约在记录里看起来像"人批准过"。
    chk("★★★ 起草完**不锁**，锁是人的动作 —— 自动锁会让一份没人看过的东西"
        "在记录里长得像「人批准过」",
        '"lock", "--dir"' not in _cd26 and "need_lock=True" in _cd26, "又自己锁了")
    chk("★★ 起草出来但没锁时，这一轮**不能拿它当判据** —— 哈希对不上，"
        "`contract.py run` 会直接拒跑，于是每轮都「判据没跑」，看起来像判据坏了",
        "没锁，所以这一轮不用它判" in _rt26, "会拿没锁的契约当判据")
    chk("★★ 续跑不重新起草（中途换标准等于换靶子）",
        "not a.resume" in _rt26, "续跑也重起草")

    # ★ 按**包成员**导入，不按文件路径加载（2026-10-26）：`contract_draft` 里用了
    #   `from . import paths`，按文件单独加载时没有父包，直接 ImportError。
    import loop.contract_draft as _cdd
    chk("★★ 恒为真的假判据当场拒（true / exit 0 / 纯 echo）",
        bool(_cdd._bad_check("true")) and bool(_cdd._bad_check("exit 0"))
        and bool(_cdd._bad_check("echo ok")) and not _cdd._bad_check("python bin/accept.py"),
        "假判据放过了")
    chk("★ 能解析带 ```json 围栏的数组（模型很爱加围栏）",
        _cdd._parse_json_array('```json\n[{"claim":"a","check":"b"}]\n```') == [{"claim": "a", "check": "b"}],
        "解析不了")
    chk("★ 日志行也认识契约（不然运行日志里这一步是空白）",
        'act == "contract"' in (ROOT / "loop" / "session.py").read_text(encoding="utf-8"),
        "fmt_event 不认识")

    group("=== d147 思考不被误杀 / 开跑第一秒就有话说 ===")
    _rt27 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    _ses27 = (ROOT / "loop" / "session.py").read_text(encoding="utf-8")
    chk("★★ 子进程一启动就发「准备中」，不留十几秒空白",
        'emit("prep"' in _rt27, "没有 prep 事件")
    chk("★ 日志行认识 prep", 'act == "prep"' in _ses27, "fmt_event 不认识")

    if _PREV[0]:
        _SLOW.append((time.time() - _T0[0], _PREV[0]))
    if "--slow" in sys.argv:
        _tot = sum(x[0] for x in _SLOW)
        print()
        print("最慢的 6 组（合计 %.1f 秒 / 共 %d 组）：" % (_tot, len(_SLOW)))
        for _s, _n in sorted(_SLOW, reverse=True)[:6]:
            print("  %6.1fs  %5.1f%%  %s" % (_s, 100.0 * _s / _tot if _tot else 0,
                                             _n.strip("= ")))
