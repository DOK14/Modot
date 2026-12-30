#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Acceptance checks: Charter, budget tiers, retries, session persistence, interrupt, lease, parallel tools, compact, and residue (d97-d112)."""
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

MODULE_NAME = 'session_runtime_and_compact'
CONTINUES_GROUP = ''
GROUPS: tuple[str, ...] = (
    '=== d97 总纲从树里现拼：根可达 / 层都在 / 软上限报警 / 取舍方案 ===',
    '=== d99 档位：不是开关，是「这一档花多少」 ===',
    '=== d100 一条回复要多个工具时：要点头就全停，但每个都要留痕 ===',
    '=== d101 重试：只重试会自己好的，4xx 语义错立刻停 ===',
    '=== d102 会话：每步落盘、能存档、能续跑 ===',
    '=== d103 存档要存续跑需要的东西：cwd / 模型 / 档位 / 总纲正文 ===',
    '=== d104 暂停要**立刻**生效，不能等模型调用返回 ===',
    '=== d105 两套流水一套读法：同名不同义不许混 ===',
    '=== d106 契约真的要进循环：判据是 done.json，不是「做了多少」 ===',
    '=== d107 工作目录租约：防的不是并发，是互踩 ===',
    '=== d108 子 agent 前置：同一进程里跑多个 agent，别互相污染 ===',
    '=== d109 并行工具调用：只并发只读的，其余串行 ===',
    '=== d110 上下文压缩：先清 reasoning，再压工具结果，配对不许断 ===',
    '=== d111 tool_calls 的配对必须**连续**（压缩和总纲都得守着它） ===',
    '=== d112 残留扫描器：脏样本必须报出来，干净仓库必须不报 ===',
)


def run_checks(ctx: dict[str, Any] | None = None) -> None:
    if ctx is None:
        ctx = {}
    ensure_repo_on_syspath()
    import os
    from loop.provider import (
        MockProvider,
        OpenAICompatProvider,
        Reply,
        Msg,
        Interrupted,
        retryable,
        backoff,
    )
    from loop.tools import default_registry, readonly_registry, Tool, Registry
    from loop import loop as LOOP
    from loop import charter as CH
    from loop import usage as US
    from loop import compact as CP
    from loop import verify as VF
    from loop.lease import Lease, describe
    from loop.session import Session, normalize_harness, normalize_platform, timeline
    group("=== d97 总纲从树里现拼：根可达 / 层都在 / 软上限报警 / 取舍方案 ===")
    # ★ 总纲不是一份手写文件 —— 手写就等于树的副本，两份必漂。
    #   它只认「选哪几层」，正文每次从树里现拼。这一组验的就是这条链，
    #   而且用**夹具树**，不碰真源根（换机器不该红）。
    _TT = ROOT / "runs" / "_t_tree"
    shutil.rmtree(_TT, ignore_errors=True)
    (_TT / "tree" / "L1.甲").mkdir(parents=True, exist_ok=True)
    (_TT / "tree" / "L1.甲.md").write_text("# 甲\n" + "甲" * 80, encoding="utf-8")
    (_TT / "tree" / "L1.甲" / "子.md").write_text("子层" * 60, encoding="utf-8")
    (_TT / "tree" / "L2.乙.md").write_text("# 乙\n" + "乙" * 200, encoding="utf-8")
    _CFG = ROOT / "runs" / "_t_cfg.json"
    _CFG.write_text(json.dumps({"roots": [str(_TT)], "charter": ["L1.甲", "L2.乙"],
                                # ★ 2026-10-26：习惯区也算进总纲预算（它确实占上下文），
                                #   这条用例测的是"够不够"，限额得留出习惯区那一千多字。
                                "context_limit": 20000, "charter_ratio": 0.5},
                               ensure_ascii=False), encoding="utf-8")

    rc, out, _ = run(["bin/charter.py", "build", "--config", str(_CFG)])
    chk("按清单从树里拼得出来", rc == 0, out[:80])
    chk("★ 子层算进父层（只拿本体就会少一大半）", "子.md" in out, out[:120])
    chk("报了两层", "L1.甲" in out and "L2.乙" in out)
    chk("报了占上下文多少", "占上下文" in out, out[:80])

    rc, out, _ = run(["bin/charter.py", "check", "--config", str(_CFG)])
    chk("预算够时判 0", rc == 0, out[:80])

    # 把预算压到装不下 —— 判 5 而不是 3：东西没错，只是太胖，要人来挑
    _CFG.write_text(json.dumps({"roots": [str(_TT)], "charter": ["L1.甲", "L2.乙"],
                                "context_limit": 2000, "charter_ratio": 0.1},
                               ensure_ascii=False), encoding="utf-8")
    rc, out, _ = run(["bin/charter.py", "check", "--config", str(_CFG)])
    chk("★ 超软上限判 5（不是 3：不是坏了，是要人挑）", rc == 5, "%s %s" % (rc, out[:60]))
    chk("说清了「不是坏，是要你挑一下」", "挑" in out, out[:120])

    rc, out, _ = run(["bin/charter.py", "plan", "--config", str(_CFG)])
    chk("★ 报警之后给得出取舍方案（只说超了等于没说）", rc == 0 and "丢" in out, out[:120])
    chk("方案里带省了多少、剩多少", "省" in out and "剩" in out, out[:120])

    # 根不可达：不许静默当成"没有总纲"
    _CFG.write_text(json.dumps({"roots": [str(ROOT / "runs" / "_nowhere")],
                                "charter": ["L1.甲"], "context_limit": 2000,
                                "charter_ratio": 0.5}, ensure_ascii=False), encoding="utf-8")
    rc, out, _ = run(["bin/charter.py", "check", "--config", str(_CFG)])
    chk("根不可达判 3 并说不许静默跑", rc == 3 and "静默" in out, "%s %s" % (rc, out[:60]))
    shutil.rmtree(_TT, ignore_errors=True)
    _CFG.unlink(missing_ok=True)

    rc, out, _ = run(["bin/charter.py", "check"])
    chk("仓库里那份配置指向的真树也合规", rc in (0, 5), out[:80])

    group("=== d99 档位：不是开关，是「这一档花多少」 ===")
    # ★ 业务方："总纲能力该有用户级开关，并且提醒开启后会占上下文、增加 token 消耗，
    #   跟市面上 agent 的各种模式一个思路。"
    #   所以档位必须**带价**：只说开/关，人不知道自己换的是什么。
    _TT3 = ROOT / "runs" / "_t_tree3"
    shutil.rmtree(_TT3, ignore_errors=True)
    (_TT3 / "tree").mkdir(parents=True, exist_ok=True)
    (_TT3 / "tree" / "A层.md").write_text("A" * 200, encoding="utf-8")
    (_TT3 / "tree" / "B层.md").write_text("B" * 800, encoding="utf-8")
    _CF3 = ROOT / "runs" / "_t_mode.json"
    _CF3.write_text(json.dumps({
        "roots": [str(_TT3)], "charter": ["A层", "B层"],
        "context_limit": 10000, "charter_ratio": 0.5, "active_mode": "off",
        "modes": {
            "off": {"layers": [], "request": False, "note": "不注入"},
            "lean": {"layers": ["A层"], "request": False, "note": "只带一层"},
            "full": {"layers": None, "request": True, "note": "全带"},
        }}, ensure_ascii=False), encoding="utf-8")

    rc, out, _ = run(["bin/charter.py", "modes", "--config", str(_CF3)])
    chk("三档都列出来（2026-10-26 删掉 adaptive：它和 lean 只差「能不能申请」，"
        "而 full 本来就能申请 ⇒ 多一档只是多一次选错的概率）",
        rc == 0 and all(m in out for m in ("off", "lean", "full"))
        and "adaptive" not in out, out[:90])
    _rows = CH.mode_table(CH.load_config(_CF3))
    _m = {r["mode"]: r["chars"] for r in _rows}
    chk("★ 每档字符数是真的去树里拼出来的（full 最大；off 档只留习惯区 —— "
        "跨项目的偏好不参与「这次带几层」的取舍）",
        _m.get("full", 0) > _m.get("lean", 0) > 0
        and _m.get("off", 0) < _m.get("lean", 0), str(_m))
    chk("说了成本随轮数线性涨", "线性" in out or "轮数" in out, out[:90])

    rc, out, _ = run(["bin/charter.py", "use", "full", "--config", str(_CF3)])
    chk("★ 升到更贵的档不给 --yes ⇒ 判 6", rc == 6, "%s %s" % (rc, out[:60]))
    chk("升档前说了要多花多少", "多" in out and "字符" in out, out[:80])

    rc, out, _ = run(["bin/charter.py", "use", "full", "--config", str(_CF3), "--yes",
                      "--why", "验证用"])
    chk("加 --yes 才真的切", rc == 0, "%s %s" % (rc, out[:60]))

    rc, out, _ = run(["bin/charter.py", "use", "lean", "--config", str(_CF3)])
    chk("降档不用确认", rc == 0, "%s %s" % (rc, out[:60]))
    _c = json.loads(_CF3.read_text(encoding="utf-8"))
    chk("降档真写回文件了", _c.get("active_mode") == "lean", str(_c.get("active_mode")))
    chk("切换留了痕", (ROOT / "harness" / "mode.log").exists())

    _c["active_mode"] = "lean"
    chk("lean 档不许申请加层", CH.allow_request(_c) is False)
    _c["active_mode"] = "full"
    chk("full 档允许申请加层（「可申请」这个能力压在 full 上，不再单独占一档）",
        CH.allow_request(_c) is True)
    _c["active_mode"] = "off"
    chk("off 档不带头也不许申请",
        CH.active_layers(_c) == [] and CH.allow_request(_c) is False)

    rc, out, _ = run(["bin/charter.py", "use", "没有这档", "--config", str(_CF3)])
    chk("不存在的档判 3 并列出可选的", rc == 3 and "可选" in out, out[:70])
    shutil.rmtree(_TT3, ignore_errors=True)
    _CF3.unlink(missing_ok=True)

    group("=== d100 一条回复要多个工具时：要点头就全停，但每个都要留痕 ===")
    # ★ 实测出来的真 bug（2026-10-23）：一条回复要 2 个工具，第 1 个撞 consumed 档，
    #   原来在 for 里直接 return ⇒ 第 2 个（只读、完全安全）一次都没执行，
    #   而且轨迹里一个字都没有。危害不是"少做一件事"，是**状态对不上**：
    #   assistant 消息里带着 N 个 tool_call，结果里 0 个。一做 resume 就是坏档。
    _dir2 = []

    class _Multi(MockProvider):
        def chat(self, messages, tools, should_stop=None):
            return Reply(tool_calls=[{"id": "a", "name": "danger_one", "args": {}},
                                     {"id": "b", "name": "safe_two", "args": {}}])

    _reg4 = Registry()
    _reg4.add(Tool("danger_one", "会改下游。", {"type": "object", "properties": {}},
                   lambda: _dir2.append("danger") or {"ok": True}, zone="consumed"))
    _reg4.add(Tool("safe_two", "只读。", {"type": "object", "properties": {}},
                   lambda: _dir2.append("safe") or {"ok": True}, zone="offflow"))
    r = LOOP.run("t", _Multi([]), _reg4, lambda a: {"ok": True}, max_turns=3)
    chk("状态是 needs_human", r["status"] == "needs_human", r["status"])
    chk("★ 一个都不执行（整条一起停，不留半截）", _dir2 == [], str(_dir2))
    _nr = [a for a in r["actions"] if a.get("act") == "not_run"]
    chk("★ 每个调用都留了痕（不是只记第一个）", len(_nr) == 2, str([a.get("tool") for a in _nr]))
    chk("留痕里区分了「要点头」和「被连累」",
        any("要人点头" in (a.get("why") or "") for a in _nr)
        and any("连累" in (a.get("why") or "") or "一起停" in (a.get("why") or "") for a in _nr),
        str([a.get("why") for a in _nr])[:100])
    _nh = [a for a in r["actions"] if a.get("act") == "needs_human"][0]
    chk("needs_human 记了「几个被挡 / 总共几个」",
        _nh.get("blocked") == 1 and _nh.get("total") == 2,
        "blocked=%s total=%s" % (_nh.get("blocked"), _nh.get("total")))

    group("=== d101 重试：只重试会自己好的，4xx 语义错立刻停 ===")
    # ★ 实测：原来 retries=0，一次 429 或网络抖动 ⇒ 整轮任务废掉，钱还不退。
    #   但不能什么都重试 —— 我们踩过的两次 400 都是消息格式问题，重试只会同样失败还多花钱。
    chk("429/5xx/超时 可重试",
        all(retryable(c) for c in (408, 425, 429, 500, 502, 503, 504, 529)),
        str([c for c in (408, 425, 429, 500, 502, 503, 504, 529) if not retryable(c)]))
    chk("★ 400/401/403/404/422 不重试（重试一百次也一样，还多花钱）",
        not any(retryable(c) for c in (400, 401, 403, 404, 422)),
        str([c for c in (400, 401, 403, 404, 422) if retryable(c)]))
    chk("退避是递增的", backoff(0) < backoff(1) < backoff(2), str([backoff(i) for i in range(3)]))
    chk("退避有封顶（不会等到天荒地老）", backoff(10) <= 8.0, str(backoff(10)))
    os.environ["T10_BASE_URL"] = "http://127.0.0.1:9/v1"
    os.environ["T10_API_KEY"] = "x"
    os.environ["T10_MODEL"] = "m"
    os.environ["T10_RETRIES"] = "5"
    chk("重试次数可配（不许硬编）", OpenAICompatProvider(profile="T10").retries == 5,
        str(OpenAICompatProvider(profile="T10").retries))
    for _k in ("T10_BASE_URL", "T10_API_KEY", "T10_MODEL", "T10_RETRIES"):
        os.environ.pop(_k, None)

    group("=== d102 会话：每步落盘、能存档、能续跑 ===")
    # ★ 业务方："把底层和地基都搭好，目标是平台级。"
    #   三块地基里这块最难，因为它是另外两块的前提：
    #   没有落盘 ⇒ UI 看不见；没有存档 ⇒ 停了就没了；没有 paused ⇒ 停等于崩。
    _SS = ROOT / "runs" / "_t_sess"
    shutil.rmtree(_SS, ignore_errors=True)
    _s1 = Session(_SS)
    _s1.emit("llm", turn=1, prompt_tokens=10, completion_tokens=5)
    chk("★ 事件是**立刻**落盘的（不是等跑完才写）",
        _s1.events_path.exists() and "llm" in _s1.events_path.read_text(encoding="utf-8"),
        str(_s1.events_path))
    chk("事件带序号（能排序、能断点读）", _s1.seq == 1)
    # ★ 续开同一个会话，序号必须接着数。实测踩过：续跑时从 1 重来，
    #   同一个文件里出现两批 seq=1,2,3…… 按序号排/去重/断点续读全废，
    #   而界面上只表现为"顺序有点乱"，很难联想到是计数器没接上。
    _s9 = Session(_SS)
    chk("★ 续开同一个会话时 seq 接着数，不从 1 重来", _s9.seq == 1, str(_s9.seq))
    chk("新事件的序号比旧的大", _s9.emit("llm", turn=2)["seq"] == 2, str(_s9.seq))

    _mm = Msg("assistant", "hi", reasoning="我想了想")
    chk("★ 存档保留 reasoning（丢了续跑时 thinking 模式会 400，而报错跟存档无关）",
        Msg.load(_mm.dump()).reasoning == "我想了想", Msg.load(_mm.dump()).reasoning)

    _m0 = [Msg("user", "做一些事"),
           Msg("assistant", "", tool_calls=[{"id": "a", "type": "function",
                                             "function": {"name": "x", "arguments": "{}"}},
                                            {"id": "b", "type": "function",
                                             "function": {"name": "y", "arguments": "{}"}}]),
           Msg("tool", "{}", tool_call_id="a")]
    _fx = LOOP.repair_msgs(list(_m0))
    chk("★ 补齐缺失的 tool 结果（不补，再发过去会 400）",
        len(_fx) == 4 and _fx[-1].tool_call_id == "b", str([m.role for m in _fx]))

    _SS2 = ROOT / "runs" / "_t_sess2"
    shutil.rmtree(_SS2, ignore_errors=True)
    _p9 = MockProvider([{"text": "不该被调用"}])
    _s2 = Session(_SS2)
    r = LOOP.run("t", _p9, Registry(), lambda a: {"ok": True}, max_turns=3,
                 session=_s2, should_stop=lambda: True)
    chk("★ should_stop ⇒ paused（第五个出口）", r["status"] == "paused", r["status"])
    chk("停在**发出去之前**（一次模型都没调，钱没白花）", len(_p9.seen) == 0, str(len(_p9.seen)))
    _st2 = _s2.load()
    # 没传 system，所以这里只有 task 一条 —— 断言"至少一条且最后是 user"，
    # 不硬写 2（写死个数，以后别处加 system 这条会无意义地红）
    chk("存档里有状态和 msgs",
        _st2.get("status") == "paused" and len(_st2.get("msgs") or []) >= 1
        and (_st2["msgs"][-1] or {}).get("role") == "user",
        "%s / %d 条" % (_st2.get("status"), len(_st2.get("msgs") or [])))

    _mr = LOOP.repair_msgs([Msg.load(d) for d in _st2["msgs"]])
    _s3 = Session(_SS2)          # 同一个目录：续跑要接着往后写，不能擦历史
    _p10 = MockProvider([{"text": "接着跑完了"}])
    r2 = LOOP.run("", _p10, Registry(), lambda a: {"ok": True}, max_turns=2,
                  session=_s3, resume_msgs=_mr)
    chk("★ 从存档续跑能跑到 success", r2["status"] == "success", r2["status"])
    chk("续跑接着往后写（旧事件没被覆盖）", len(_s3.events()) > len(_s1.events()),
        "%d > %d" % (len(_s3.events()), len(_s1.events())))

    shutil.rmtree(_SS, ignore_errors=True)
    shutil.rmtree(_SS2, ignore_errors=True)

    group("=== d103 存档要存续跑需要的东西：cwd / 模型 / 档位 / 总纲正文 ===")
    # ★ 只测"能跑通"不够。实测发现原来存档里 **续跑要用的 7 个字段一个都没存**，
    #   最要命的是 cwd：不存的话，续跑时工具的相对路径全指错地方，而且**不会报错** ——
    #   它会安静地读到另一个目录里的同名文件，然后基于错的东西继续干。
    #   这里用"连不上的假凭据"跑真 run-task：能验字段，不花钱，也不会卡住。
    _SS3 = ROOT / "runs" / "_t_sess3"
    shutil.rmtree(_SS3, ignore_errors=True)
    _TK = ROOT / "runs" / "_t_task.md"
    _TK.write_text("# 随便一个任务\n\n读一个文件然后收工。", encoding="utf-8")
    _saved = {k: os.environ.get(k) for k in
              ("HARNESS_BASE_URL", "HARNESS_API_KEY", "HARNESS_MODEL", "HARNESS_RETRIES")}
    os.environ.update({"HARNESS_BASE_URL": "http://127.0.0.1:9/v1",
                       "HARNESS_API_KEY": "x", "HARNESS_MODEL": "fake-model",
                       "HARNESS_RETRIES": "0"})
    try:
        # ★ 显式给 --mode：这两条测的是「续跑沿用存档」，不该依赖全局档位。
        #   实测：用户把档位切到 off 之后，第一次跑存的总纲是空的，
        #   续跑就没得沿 —— 测试红了，但代码没坏。**测试不能挂在可变的外部状态上。**
        # ★ 关掉契约起草和收尾提炼：这条测的是存档字段。
        #   不关的话，提炼会用**真实**的 HARNESS_REVIEW 凭据跑一次，
        #   于是每跑一遍验收就往 memory/inbox 里塞一份假候选 —— 污染人的待办队列。
        run(["bin/run-task.py", "--task", str(_TK), "--out", "o.md",
             "--session", str(_SS3), "--max-turns", "1", "--mode", "full",
             "--no-contract", "--no-distill"])
        _st3 = json.loads((_SS3 / "session.json").read_text(encoding="utf-8"))
        chk("★ 存了工作目录（不存 ⇒ 续跑安静地读错目录）", bool(_st3.get("cwd")),
            str(_st3.get("cwd"))[:60])
        chk("存了模型名（续跑换模型会让行为漂）", _st3.get("model") == "fake-model",
            str(_st3.get("model")))
        chk("存了档位", bool(_st3.get("mode")), str(_st3.get("mode")))
        chk("★ 存了总纲正文（续跑要冻结，不能现拼）",
            len(_st3.get("charter_text") or "") > 100, str(len(_st3.get("charter_text") or "")))

        # ★ 第一次跑用的是假端点，chat 第一轮必失败 ⇒ 存档里没有 msgs
        #   （msgs 是在循环里存的，失败的轮次走不到那一步）。
        #   而续跑要求有 msgs 才接得上。这里补一条最小消息 ——
        #   这条测的本来就是「续跑是否沿用存档的总纲」，不是「第一次跑能不能连上模型」。
        #   ★ 教训：测试不能依赖「上一次真调模型能成功」，否则它测的是网络不是逻辑。
        _st3["msgs"] = [{"role": "user", "content": "接着来"}]
        (_SS3 / "session.json").write_text(
            json.dumps(_st3, ensure_ascii=False, indent=2), encoding="utf-8")

        rc, out, _ = run(["bin/run-task.py", "--resume", str(_SS3), "--out", "o.md",
                          "--max-turns", "1"])
        chk("★ 续跑用存档那份总纲、不重新拼（会话内换约束，解释就失真了）",
            "沿用存档" in out, out[-160:])
        chk("续跑的工作目录跟着存档走", "跟着存档走" in out, out[-160:])
    finally:
        for _k, _v in _saved.items():
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v
    shutil.rmtree(_SS3, ignore_errors=True)
    _TK.unlink(missing_ok=True)

    group("=== d104 暂停要**立刻**生效，不能等模型调用返回 ===")
    # ★ 实测出来的真缺陷（2026-10-23）：不放线程时，信号到达后要等这次 HTTP 读完才被处理，
    #   延迟 4.13 秒（= 卡住的剩余时间，最坏到 timeout=300 秒）。
    #   更糟的是那一次刚好成功 ⇒ 状态是 success，**pause 压根没发生**。
    #   ⇒ "能暂停"当时只是"能等"。
    import threading as _th2                                            # noqa: E402
    from http.server import BaseHTTPRequestHandler as _BH, HTTPServer as _HS   # noqa: E402

    class _Slow(_BH):
        def do_POST(self):
            time.sleep(0.8)                      # 故意慢，模拟真实模型调用
            b = json.dumps({"choices": [{"message": {"content": "完"}}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def log_message(self, *a):
            pass

    _srv = _HS(("127.0.0.1", 0), _Slow)
    _th2.Thread(target=_srv.serve_forever, daemon=True).start()
    _bk = {k: os.environ.get(k) for k in
           ("T12_BASE_URL", "T12_API_KEY", "T12_MODEL", "T12_RETRIES", "T12_TIMEOUT")}
    os.environ.update({"T12_BASE_URL": "http://127.0.0.1:%d" % _srv.server_address[1],
                       "T12_API_KEY": "x", "T12_MODEL": "m",
                       "T12_RETRIES": "0", "T12_TIMEOUT": "30"})
    try:
        _pv = OpenAICompatProvider(profile="T12")
        _t0 = time.time()
        _what = "没抛"
        try:
            # ★ 停止回调是**参数**，不是 _pv.should_stop = ...
            #   改成参数是因为实测发现：挂在实例上时，同一进程里父子两个 agent 会互相覆盖，
            #   停一个可能把另一个也停了（tools/subagent-probe.py 的 B 场景）。
            _pv.chat([Msg("user", "x")], [], should_stop=lambda: True)
        except Interrupted:
            _what = "抛了"
        _dt = time.time() - _t0
        chk("★ 停止请求一来就抛 Interrupted（不把主线程闷在 socket 里）", _what == "抛了", _what)
        chk("★ 而且是**立刻**（远小于 0.8 秒的响应时间）", _dt < 0.4, "%.2f 秒" % _dt)
    finally:
        for _k, _v in _bk.items():
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v
        _srv.shutdown()

    class _IntP(MockProvider):
        """轮首不要求停，但模型调用里抛出中断 —— 专门走 except 分支。"""

        def chat(self, messages, tools, should_stop=None):
            raise Interrupted("假装调用中途被叫停")

    _SS4 = ROOT / "runs" / "_t_sess4"
    shutil.rmtree(_SS4, ignore_errors=True)
    _s4 = Session(_SS4)
    r = LOOP.run("t", _IntP([]), Registry(), lambda a: {"ok": True},
                 max_turns=3, session=_s4, should_stop=lambda: False)
    chk("★ 调用被中断 ⇒ paused（不是 error，也不是 success）", r["status"] == "paused", r["status"])
    chk("轨迹里记了「这一次的钱已经花掉」",
        any(a.get("act") == "interrupted" for a in r["actions"]),
        str([a.get("act") for a in r["actions"]]))
    chk("中断后也存了档（能续跑）", (_s4.load() or {}).get("status") == "paused",
        str((_s4.load() or {}).get("status")))
    shutil.rmtree(_SS4, ignore_errors=True)

    group("=== d105 两套流水一套读法：同名不同义不许混 ===")
    # ★ 钩子和循环**都叫 `act`，但意思完全不同**：
    #   钩子里 `act` 是**工具名**（run / read / write），
    #   循环里 `act` 是**事件类型**（tool / llm / say），工具名在 `tool` 字段。
    #   直接按 act 拼在一起，等于把"动作类型"和"工具名"当成同一列 —— 读起来全错。
    _h1 = {"t": "20:00:01", "act": "tool", "tool": "read_file", "ok": True, "out": "读到 100 字"}
    _n1 = normalize_harness(_h1)
    chk("harness：act=tool 归到 kind，工具名进 name",
        _n1["kind"] == "tool" and _n1["name"] == "read_file", str(_n1))

    _p1 = {"t": "2026-10-23T20:00:02", "act": "run", "cmd": "git status", "rc": "0", "out": ""}
    _n2 = normalize_platform(_p1)
    chk("★ platform：act=run 归到 **name**，不是 kind —— 这就是规范化的全部意义",
        _n2["kind"] == "tool" and _n2["name"] == "run", str(_n2))
    chk("两边 kind 对齐、name 各归各位", _n1["kind"] == _n2["kind"] and _n1["name"] != _n2["name"],
        "%s/%s vs %s/%s" % (_n1["kind"], _n1["name"], _n2["kind"], _n2["name"]))
    chk("来源标得出来（并读之后仍分得清谁做的）",
        _n1["src"] == "harness" and _n2["src"] == "platform")

    chk("rc 为空表示「这个工具没有返回码概念」，不是失败",
        normalize_platform({"act": "write", "rc": "", "cmd": "x"})["ok"] is None,
        str(normalize_platform({"act": "write", "rc": "", "cmd": "x"})["ok"]))
    chk("rc=0 才是成，rc≠0 是败",
        normalize_platform({"act": "run", "rc": "0"})["ok"] is True
        and normalize_platform({"act": "run", "rc": "2"})["ok"] is False)

    _TD = ROOT / "runs" / "_t_actions"
    shutil.rmtree(_TD, ignore_errors=True)
    _TD.mkdir(parents=True, exist_ok=True)
    _day = time.strftime("%Y-%m-%d")
    (_TD / ("actions-%s.jsonl" % _day)).write_text(
        json.dumps(_p1, ensure_ascii=False) + "\n", encoding="utf-8")
    _TL = ROOT / "runs" / "_t_tl3"
    shutil.rmtree(_TL, ignore_errors=True)
    _s7 = Session(_TL)
    _s7.emit("tool", tool="read_file", ok=True, out="读到 100 字")
    _rows = timeline(_s7, with_platform=True, root=_TD)
    chk("★ 并读会标出两种来源", {r["src"] for r in _rows} == {"harness", "platform"},
        str({r["src"] for r in _rows}))
    chk("并读按时间排（不会把两天的混在一起）",
        [r["t"] for r in _rows] == sorted(r["t"] for r in _rows), str([r["t"] for r in _rows]))
    chk("平台侧文件不存在时读空、不报错",
        timeline(_s7, with_platform=True, root=ROOT / "runs" / "_nowhere") != [],
        "harness 侧仍在")
    shutil.rmtree(_TD, ignore_errors=True)
    shutil.rmtree(_TL, ignore_errors=True)

    group("=== d106 契约真的要进循环：判据是 done.json，不是「做了多少」 ===")
    # ★ 实测发现的真问题：run-task 之前**完全不认 done.json** —— 它的验证器是
    #   --min-reads / --min-chars 两个数字。也就是说那套哈希锁和逐条 check，
    #   在真跑任务时**一次都没被用过**。
    #   代理指标判「做了多少」，契约判「做对没有」—— 有真判据还用代理指标，就是降级。
    _CD = ROOT / "runs" / "_t_contract2"
    _WD = ROOT / "runs" / "_t_cwd2"
    shutil.rmtree(_CD, ignore_errors=True)
    shutil.rmtree(_WD, ignore_errors=True)
    _WD.mkdir(parents=True)
    (_WD / "a.txt").write_text("ok\n", encoding="utf-8")

    run(["bin/contract.py", "new", "--dir", str(_CD), "--task", "看 a.txt",
         "--done", "a.txt 在::test -f a.txt::rc=0"])
    run(["bin/contract.py", "lock", "--dir", str(_CD)])
    _v = VF.verify_by_contract(_CD, _WD)
    chk("契约全绿 ⇒ ok", _v.get("ok") is True, str(_v)[:60])

    run(["bin/contract.py", "new", "--dir", str(_CD), "--task", "x",
         "--done", "必须有个不存在的文件::test -f 不存在.txt::rc=0", "--force"])
    run(["bin/contract.py", "lock", "--dir", str(_CD)])
    _v = VF.verify_by_contract(_CD, _WD)
    chk("契约有红条 ⇒ ok=False，但**不 blocked**（这是它能靠努力解决的事）",
        _v.get("ok") is False and not _v.get("blocked"), str(_v)[:90])

    # 偷改契约但不走 amend ⇒ 哈希对不上 ⇒ rc=2
    _dj = json.loads((_CD / "done.json").read_text(encoding="utf-8"))
    _dj["done"][0]["pass"] = "随便过"
    (_CD / "done.json").write_text(json.dumps(_dj, ensure_ascii=False, indent=2), encoding="utf-8")
    _v = VF.verify_by_contract(_CD, _WD)
    chk("★ 契约被偷改 ⇒ blocked=True（判据不可信，得找人，不是让它继续跑）",
        _v.get("blocked") is True, str(_v)[:90])
    chk("blocked 的理由里说明了「不是你的问题」",
        "不是你的问题" in (_v.get("reason") or ""), (_v.get("reason") or "")[:80])

    _v = VF.verify_by_contract(ROOT / "runs" / "_nowhere2", _WD)
    chk("★ 契约目录里没有 done.json ⇒ blocked=True，不是「当没有契约继续跑」",
        _v.get("blocked") is True, str(_v)[:80])

    r = LOOP.run("t", MockProvider([{"text": "做完了"}, {"text": "还没完"}, {"text": "又完"}]),
                 Registry(),
                 lambda a: {"ok": False, "blocked": True, "reason": "契约被改过，得找人"},
                 max_turns=3)
    chk("★ 验证器说 blocked ⇒ 立刻 needs_human（不接着跑下一轮）",
        r["status"] == "needs_human" and r["turns"] == 1,
        "%s / turns=%s" % (r["status"], r["turns"]))
    chk("轨迹里记了 blocked，人能看到为什么停",
        any(a.get("act") == "blocked" for a in r["actions"]),
        str([a.get("act") for a in r["actions"]]))

    shutil.rmtree(_CD, ignore_errors=True)
    shutil.rmtree(_WD, ignore_errors=True)

    group("=== d107 工作目录租约：防的不是并发，是互踩 ===")
    # ★ 冲突点在**工作目录**，不在会话：会话目录天然一个会话一个。
    #   两个会话在同一个 repo 里改文件，会互相覆盖，而且**谁都不会报错**。
    _LD = ROOT / "runs" / "_t_lease_cwd"
    _LD2 = ROOT / "runs" / "_t_lease_cwd2"
    shutil.rmtree(_LD, ignore_errors=True)
    shutil.rmtree(_LD2, ignore_errors=True)
    _LD.mkdir(parents=True)
    _LD2.mkdir(parents=True)

    _a, _b = Lease(_LD, "sess-A"), Lease(_LD, "sess-B")
    chk("A 先拿到", _a.acquire()[0] is True)
    _okb, _holder_b, _ = _b.acquire()
    chk("★ B 在同一目录拿不到，而且知道是谁在占",
        _okb is False and (_holder_b or {}).get("session") == "sess-A",
        str(_holder_b)[:70])
    chk("拒绝时能说清「谁 / 什么时候开始 / 多久前心跳」",
        "sess-A" in describe(_holder_b), describe(_holder_b)[:90])

    _a.release()
    chk("A 释放后 B 能拿到", _b.acquire()[0] is True)
    _b.release()

    # 过期接管：进程被 kill -9 / 断电时，租约文件会留下
    _c = Lease(_LD, "sess-C")
    _c.acquire()
    _p = _c.path
    _h = json.loads(_p.read_text(encoding="utf-8"))
    _h["heartbeat"] = "2000-01-01 00:00:00"          # 假装很久没心跳
    _p.write_text(json.dumps(_h, ensure_ascii=False), encoding="utf-8")
    _d = Lease(_LD, "sess-D")
    _okd, _, _whyd = _d.acquire()
    chk("★ 过期租约能接管 —— 否则一次异常退出就把这个目录永久锁死",
        _okd is True, _whyd)
    _h2 = json.loads(_p.read_text(encoding="utf-8"))
    chk("接管要留痕（记着从谁手里接的）", _h2.get("took_over_from") == "sess-C",
        str(_h2.get("took_over_from")))

    _e = Lease(_LD, "sess-E")                        # 从没拿到过
    _e.release()
    chk("★ 不是持有者时 release 不会删掉别人的租约", _p.exists(), "文件还在")
    _d.release()
    chk("持有者 release 之后文件消失", not _p.exists())

    _f, _g = Lease(_LD, "sess-F"), Lease(_LD2, "sess-G")
    chk("不同目录互不影响", _f.acquire()[0] is True and _g.acquire()[0] is True)
    _f.release()
    _g.release()
    shutil.rmtree(_LD, ignore_errors=True)
    shutil.rmtree(_LD2, ignore_errors=True)

    group("=== d108 子 agent 前置：同一进程里跑多个 agent，别互相污染 ===")
    # ★ 业务方问"子 agent 技术上能不能实现"。答案是能，但先得修三处 ——
    #   实测（tools/subagent-probe.py）时三处全串，而且**都不报错**：
    #   A 读记账是模块级一份 ⇒ 子读过的文件，父以为自己读过 ⇒「先读后改」当场失效
    #   B 停止回调挂在 provider 实例上 ⇒ 停一个把另一个也停了
    #   C 事件 seq 是各自的内存计数器 ⇒ 两个 Session 写同一目录出现 20/40 重号
    #   修完这三处，框架层才算"可以跑多个 agent"。这一组守的就是它们别退回去。

    print("  ── A 读记账必须各记各的 ──")
    _regA = default_registry(ROOT)
    _regB = default_registry(ROOT)
    _tA = ROOT / "runs" / "_t_led_a.txt"
    _tA.write_text("别的 agent 读过的文件\n", encoding="utf-8")
    _regA.get("read_file")({"path": str(_tA)})
    chk("A 读过的文件记在 A 自己账上", str(_tA.resolve()) in _regA.ledger,
        str(list(_regA.ledger))[:60])
    chk("★ A 读过的，B 的账上没有（否则 B 能绕过「先读后改」）",
        str(_tA.resolve()) not in _regB.ledger, str(list(_regB.ledger))[:60])
    shutil.copy2(_tA, ROOT / "runs" / "_t_led_a.txt.stage")
    _rB = _regB.get("edit_file")({"path": str(_tA), "old_string": "别的",
                                  "new_string": "我的"})
    chk("★ B 拿着 A 的读取记录去改 → 被拦（这道门还在）",
        (not _rB.get("ok")) and "必须先读" in (_rB.get("error") or ""),
        (_rB.get("error") or "")[:60])
    for _p in (ROOT / "runs" / "_t_led_a.txt", ROOT / "runs" / "_t_led_a.txt.stage"):
        _p.unlink(missing_ok=True)

    print("  ── B 停止回调必须是「这次调用」的，不能残留 ──")
    # 串行两次就够验：第一次带回调、第二次不带。
    # 若回调挂在实例上且没清，第二次会沿用上一次的（正是"停一个把另一个停了"的同一个病）。
    class _StopRec(MockProvider):
        def __init__(self):
            super().__init__([{"text": "完"}, {"text": "完"}])
            self.got = []

        def chat(self, messages, tools, should_stop=None):
            self.got.append(should_stop)
            return super().chat(messages, tools, should_stop=should_stop)

    _rec = _StopRec()
    _f = lambda: False                                   # noqa: E731
    LOOP.run("t", _rec, default_registry(ROOT), lambda a: {"ok": True},
             max_turns=2, should_stop=_f)
    LOOP.run("t", _rec, default_registry(ROOT), lambda a: {"ok": True}, max_turns=2)
    chk("第一次：回调真的传到了 provider", _rec.got[0] is _f, str(_rec.got[0]))
    chk("★ 第二次：不传就是 None（上一次的回调没有残留）", _rec.got[1] is None,
        str(_rec.got[1]))
    chk("★ provider 身上没有 should_stop 实例属性（有的话就会互相覆盖）",
        not hasattr(_rec, "should_stop") and not hasattr(_pv, "should_stop"),
        "还有" if (hasattr(_rec, "should_stop") or hasattr(_pv, "should_stop")) else "没有")

    print("  ── C 两个 Session 写同一目录，序号不许重号 ──")
    _SD = ROOT / "runs" / "_t_seq_share"
    shutil.rmtree(_SD, ignore_errors=True)
    _x1, _x2 = Session(_SD), Session(_SD)

    def _spam(sess, n, tag):
        for _i in range(n):
            sess.emit("probe", tag=tag, i=_i)

    _tx = [_th2.Thread(target=_spam, args=(_x1, 15, "A")),
           _th2.Thread(target=_spam, args=(_x2, 15, "B"))]
    for _t in _tx:
        _t.start()
    for _t in _tx:
        _t.join()
    _rows = [json.loads(x) for x in
             _x1.events_path.read_text(encoding="utf-8").splitlines() if x.strip()]
    _seqs = [r["seq"] for r in _rows]
    chk("两个 Session 各写 15 条，都落盘了", len(_rows) == 30, str(len(_rows)))
    chk("★ 序号不重（重号会让按序排/去重/断点续读全废，而界面只显得「顺序有点乱」）",
        len(set(_seqs)) == len(_seqs), "重 %d 个" % (len(_seqs) - len(set(_seqs))))
    shutil.rmtree(_SD, ignore_errors=True)

    print("  ── 一条边界：这三个修好，只说明「框架层可以」，不代表「子 agent 能用了」 ──")
    chk("★ 子 agent 还缺的三件设计（父怎么验收子 / 子能不能改文件 / 上下文怎么传）"
        "写在规格里，不是已经做了",
        "子 agent" in txt("docs/spec.md") and "没做" in txt("docs/spec.md"))

    group("=== d109 并行工具调用：只并发只读的，其余串行 ===")
    # ★ 业务方问"我们缺的是并行还是子 agent"，答案是并行（成本 1×，不引入新设计）。
    #   这一组守四件事：默认保守（新工具不并发）、只读才并发、结果按原序回填、开关能关。
    import time as _time2                                                  # noqa: E402

    _par_reg = Registry()

    def _slow_tool(i, delay):
        def f(**_kw):
            _time2.sleep(delay)
            return {"ok": True, "tag": i}
        return f

    for _i, _d in enumerate((0.15, 0.01, 0.05)):
        _par_reg.add(Tool("slow%d" % _i, "测试用，故意慢",
                          {"type": "object", "properties": {}},
                          _slow_tool(_i, _d), zone="offflow", readonly=True, kind="read"))
    # 三个同样慢、但**没标只读**的（模拟写类）。
    # ★ 故意用三个不同名字：同名同参连续三次会先撞 `stuck` 判据 ⇒ 一条都不执行、耗时 0.00s。
    #   这一点我第一版就踩了，看起来像"串行没生效"，其实是判据自己把调用拦了。
    for _k in range(3):
        _par_reg.add(Tool("writey%d" % _k, "测试用，模拟写类",
                          {"type": "object", "properties": {}},
                          _slow_tool(9, 0.1), zone="switchable", readonly=False, kind="write"))

    class _BatchP(MockProvider):
        def __init__(self, names):
            super().__init__([])
            self.names, self.n = names, 0

        def chat(self, messages, tools, should_stop=None):
            self.n += 1
            if self.n == 1:
                return Reply(tool_calls=[{"id": "c%d" % i, "name": n, "args": {}}
                                         for i, n in enumerate(self.names)])
            return Reply(text="完")

    chk("★ 新工具默认**不**并发（Tool.readonly 默认 False）",
        Tool("probe_ro", "x", {"type": "object", "properties": {}},
             _slow_tool(0, 0), zone="offflow").readonly is False, "默认值不对")

    _t0 = _time2.time()
    _rp = LOOP.run("t", _BatchP(["slow0", "slow1", "slow2"]), _par_reg,
                   lambda a: {"ok": True}, max_turns=3)
    _par_dt = _time2.time() - _t0
    chk("★ 三个只读并发：总耗时接近最慢那个（0.15s），不是三个相加（0.31s）",
        _par_dt < 0.18, "%.2fs" % _par_dt)
    _batch = [a for a in _rp["actions"] if a.get("act") == "tools_batch"]
    chk("记了批次事件（否则「到底并发没有」不可核）", len(_batch) == 1, str(len(_batch)))
    chk("批次里三个都算并行", _batch and _batch[0].get("parallel") == 3,
        str(_batch[0].get("parallel") if _batch else None))

    # ★ 顺序：并发完成顺序是 slow1(0.01) → slow2(0.05) → slow0(0.15)，
    #   但 tool 消息必须按**原调用顺序**回填，否则接口会 400（而那个 400 跟并发无关）。
    _ord = [a.get("tool") for a in _rp["actions"] if a.get("act") == "tool"]
    chk("★ 结果按**原调用顺序**回填（完成顺序是乱的，回填必须是有序的）",
        _ord == ["slow0", "slow1", "slow2"], str(_ord))

    _t0 = _time2.time()
    _rs = LOOP.run("t", _BatchP(["writey0", "writey1", "writey2"]), _par_reg,
                   lambda a: {"ok": True}, max_turns=3)
    _ser_dt = _time2.time() - _t0
    chk("★ 三个非只读串行：约三倍时间（0.3s 以上）", _ser_dt > 0.28, "%.2fs" % _ser_dt)
    chk("而且它们真的都执行了（不是被 stuck 拦掉）",
        len([a for a in _rs["actions"] if a.get("act") == "tool"]) == 3,
        str(len([a for a in _rs["actions"] if a.get("act") == "tool"])))

    _t0 = _time2.time()
    _r_off = LOOP.run("t", _BatchP(["slow0", "slow1", "slow2"]), _par_reg,
                      lambda a: {"ok": True}, max_turns=3, parallel_tools=False)
    _off_dt = _time2.time() - _t0
    chk("开关关掉 ⇒ 只读也串行（留一个能退回去的口子；三个加起来 0.21s，不是最慢那个 0.15s）",
        _off_dt > 0.19, "%.2fs" % _off_dt)

    # stuck 在并发下必须仍生效：同一条回复里三个完全相同的调用
    _r_stuck = LOOP.run("t", _BatchP(["slow1", "slow1", "slow1"]), _par_reg,
                        lambda a: {"ok": True}, max_turns=3, max_same=2)
    chk("★ 并发下 stuck 判据仍生效（顺序判据必须在动手之前跑完）",
        _r_stuck["status"] == "stuck", _r_stuck["status"])

    print("  ── 只读工具集：子 agent 的边界靠它，不靠提示词 ──")
    _ro = readonly_registry(ROOT)
    _ro_names = _ro.names()
    chk("只读集里有 read_file", "read_file" in _ro_names, str(_ro_names))
    chk("★ 只读集里**没有** write_file / edit_file（不是建议，是它压根没有那把锤子）",
        "write_file" not in _ro_names and "edit_file" not in _ro_names, str(_ro_names))
    chk("★ run_check 也不在里面 —— 它的命令黑名单只是「减少不是消除」",
        "run_check" not in _ro_names, str(_ro_names))
    chk("只读集里每个工具都真的标了 readonly",
        all(_ro.get(n).readonly for n in _ro_names), str(_ro_names))

    print("  ── 账本：没配单价就不报钱 ──")
    _UD = ROOT / "runs" / "_t_usage"
    shutil.rmtree(_UD, ignore_errors=True)
    _us = Session(_UD)
    _us.emit("llm", turn=1, prompt_tokens=1200, completion_tokens=300)
    _us.emit("tool", tool="read_file", ok=True, ctx_chars=900)
    _us.emit("llm", turn=2, prompt_tokens=2600, completion_tokens=450)
    _us.save(status="success", turns=2, msgs=[], profile="NOPRICE")
    _ub = US.summarize(_us)
    chk("token 加起来对（入 3800 / 出 750 / 合计 4550）",
        (_ub["prompt_tokens"], _ub["completion_tokens"], _ub["total_tokens"]) == (3800, 750, 4550),
        str((_ub["prompt_tokens"], _ub["completion_tokens"], _ub["total_tokens"])))
    chk("★ 没配单价 ⇒ cost 是 None，不是 0（把「没数据」写成 0 是最容易骗自己的）",
        _ub["cost"] is None, str(_ub["cost"]))
    chk("而且明说了为什么不算钱", "不报钱" in _ub["cost_note"], _ub["cost_note"][:50])
    os.environ["NOPRICE_PRICE_IN"] = "0.15"
    os.environ["NOPRICE_PRICE_OUT"] = "0.50"
    try:
        _ub2 = US.summarize(_us)
        chk("★ 配上单价就算钱，而且数对（3800/1e6*0.15 + 750/1e6*0.5 = 0.000945）",
            _ub2["cost"] == 0.000945, str(_ub2["cost"]))
    finally:
        os.environ.pop("NOPRICE_PRICE_IN", None)
        os.environ.pop("NOPRICE_PRICE_OUT", None)

    _UE = ROOT / "runs" / "_t_usage2"
    shutil.rmtree(_UE, ignore_errors=True)
    _ue = Session(_UE)
    _ue.emit("llm", turn=1)                      # 没有 usage 字段
    _ue.save(status="budget", turns=1, msgs=[])
    _ube = US.summarize(_ue)
    chk("★ 没有 usage ⇒ 明说「没拿到」，不是报 0",
        _ube["total_tokens"] == 0 and "没拿到" in _ube["usage_note"], _ube["usage_note"][:40])
    for _d2 in (_UD, _UE):
        shutil.rmtree(_d2, ignore_errors=True)

    group("=== d110 上下文压缩：先清 reasoning，再压工具结果，配对不许断 ===")
    # ★ 背景（量的，不是猜的）：拆真实会话发现上下文 74.6% 是 assistant 的 reasoning、
    #   15.2% 是工具结果。所以第一刀砍 reasoning，不是砍工具结果。
    #   前置实验（tools/reasoning-echo-probe.py）已确认真接口**接受**清掉的历史 reasoning。

    def _mk_msgs(hops=5, think=200, tool_chars=200):
        """造一段「assistant(带 tool_calls + reasoning) → tool」的循环。"""
        _m = [Msg("system", "你是助手"), Msg("user", "读几个文件")]
        for _i in range(hops):
            _a = Msg("assistant", "", tool_calls=[{
                "id": "c%d" % _i, "type": "function",
                "function": {"name": "read_file", "arguments": "{\"path\": \"f%d\"}" % _i}}])
            _a.reasoning = ("第 %d 轮：" % _i) + "思考" * think
            _m.append(_a)
            _m.append(Msg("tool", json.dumps({"ok": True, "content": "输出" * tool_chars},
                                             ensure_ascii=False), tool_call_id="c%d" % _i))
        _m.append(Msg("assistant", "收工"))
        _m[-1].reasoning = "最后这条的思考要留着"
        return _m

    _ms = _mk_msgs()
    _a0 = CP.audit(_ms)
    chk("体检把 reasoning 和工具结果**分开**算出来了（压缩前该砍谁，靠这个说）",
        _a0["chars"]["assistant_reasoning"] > 0 and _a0["chars"]["tool_result"] > 0
        and _a0["pct"]["assistant_reasoning"] + _a0["pct"]["tool_result"] > 70,
        str(_a0["pct"]))
    chk("旧估算仍可诊断用量，但不能触发自动压缩", CP.estimate_tokens(_ms) > 500,
        str(CP.estimate_tokens(_ms)))

    _out, _rep = CP.compact(_ms, {"keep_reasoning": 1, "keep_tool": 2, "min_tool_chars": 200})
    chk("★ 第一层：清了历史 reasoning（占大头的那个）",
        any(x["layer"] == "reasoning" and x["dropped"] == 5 for x in _rep["layers"]),
        str(_rep["layers"]))
    chk("★ 第二层：压了工具结果，但**最近 2 条留着**",
        any(x["layer"] == "tool" and x["dropped"] == 3 for x in _rep["layers"]),
        str(_rep["layers"]))
    chk("最后一条 assistant 的 reasoning 保留", _out[-1].reasoning == "最后这条的思考要留着",
        _out[-1].reasoning[:20])
    chk("★ 消息数**不变**（只换内容不删消息 —— 删了配对就断，断了下一次请求就 400）",
        len(_out) == len(_ms), "%d → %d" % (len(_ms), len(_out)))
    _ids_a = [tc["id"] for _m in _out if _m.role == "assistant" for tc in (_m.tool_calls or [])]
    _ids_t = [_m.tool_call_id for _m in _out if _m.role == "tool"]
    chk("★ tool_calls 和 tool 结果一一对应（压缩后仍然对得上）", _ids_a == _ids_t,
        str((_ids_a, _ids_t)))
    _tools = [_m for _m in _out if _m.role == "tool"]
    chk("★ 被压的工具结果里写了「重新调用，别凭记忆猜」",
        "重新调用" in _tools[0].content and "compacted" in _tools[0].content,
        _tools[0].content[:70])
    chk("被压的工具结果保留了原来的 ok 值（不能把成功写成未知）",
        json.loads(_tools[0].content).get("ok") is True, _tools[0].content[:60])
    chk("★ 压缩掉的原文没扔，交给了调用方落盘",
        len(_rep["spill"]) == 8 and all(x.get("text") for x in _rep["spill"]),
        str(len(_rep["spill"])))
    chk("省了 token（这次约省一半以上）", _rep["saved_tokens"] > _rep["after_tokens"] // 2,
        "%d → %d" % (_rep["before_tokens"], _rep["after_tokens"]))

    _short, _rep2 = CP.compact(_mk_msgs(hops=3, think=0, tool_chars=3), {"keep_tool": 0})
    chk("工具结果很短时不去压它（省不了多少，还白丢信息）",
        not any(x["layer"] == "tool" for x in _rep2["layers"]), str(_rep2["layers"]))

    print("  ── 旧估算阈值不再触发；实际限额由 provider 专项覆盖 ──")
    _CD = ROOT / "runs" / "_t_compact"
    shutil.rmtree(_CD, ignore_errors=True)
    _cs = Session(_CD)

    class _ManyHops(MockProvider):
        """连续返回 tool_calls，逼上下文涨起来。"""

        def __init__(self, hops=4):
            super().__init__([])
            self.hops, self.n = hops, 0

        def chat(self, messages, tools, should_stop=None):
            self.n += 1
            if self.n <= self.hops:
                # ★ 必须是简化格式 {id, name, args}。我第一版写成 OpenAI 原始格式
                #   （function.name），结果工具名取到 None、一条都没执行，
                #   报错还是"没有这个工具：None"——看起来像没注册，其实是格式不对。
                return Reply(tool_calls=[{"id": "h%d" % self.n, "name": "read_file",
                                          "args": {"path": "README.md"}}],
                             reasoning="这一轮我要读文件：" + "想" * 300)
            return Reply(text="完")

    _cr = LOOP.run("t", _ManyHops(4), default_registry(ROOT), lambda a: {"ok": True},
                   max_turns=6, session=_cs, compact_at=300,
                   # ★ keep_reasoning 显式给 1。不给的话默认是 2 ——
                   #   而"保留 2 条"在这段只有 4 轮的消息里，最后仍会剩 2 条带 reasoning，
                   #   判据就会误判成"压缩没生效"。**判据和被测量必须对齐。**
                   compact_cfg={"keep_reasoning": 1, "keep_tool": 1})
    _cev = [_a for _a in _cr["actions"] if _a.get("act") == "compact"]
    chk("★ 旧 compact_at 即使很低，也不能凭估算压缩", len(_cev) == 0,
        str(len(_cev)))
    _st_c = _cs.load() or {}
    _left = [m for m in (_st_c.get("msgs") or []) if (m.get("reasoning") or "")]
    _all_r = 4
    chk("★ 没有实际超限证据时，全部历史 reasoning 原样保留",
        len(_left) == _all_r,
        "%d 条带 reasoning（原本 %d 条）" % (len(_left), _all_r))

    _r_nc = LOOP.run("t", _ManyHops(3), default_registry(ROOT), lambda a: {"ok": True},
                     max_turns=6, compact_at=0)
    chk("compact_at=0 ⇒ 一次都不压（留一个能看原文的口子）",
        not [a for a in _r_nc["actions"] if a.get("act") == "compact"],
        str(len([a for a in _r_nc["actions"] if a.get("act") == "compact"])))

    _r_ns = LOOP.run("t", _ManyHops(3), default_registry(ROOT), lambda a: {"ok": True},
                     max_turns=6, compact_at=200, compact_cfg={"keep_tool": 0})
    _ev2 = [_a for _a in _r_ns["actions"] if _a.get("act") == "compact"]
    chk("★ 没有 session 时也不能凭粗估丢原文",
        not _ev2,
        str(_ev2[0].get("spill_error") if _ev2 else None))
    shutil.rmtree(_CD, ignore_errors=True)

    group("=== d111 tool_calls 的配对必须**连续**（压缩和总纲都得守着它） ===")
    # ★★ 这一组守的是 2026-10-23 真跑时踩到的 400：
    #   "An assistant message with 'tool_calls' must be followed by tool messages
    #    responding to each 'tool_call_id'. (insufficient tool messages...)"
    #   当时压缩本身没问题，根因是**总纲插在了 assistant 和它的 tool 结果之间**：
    #     [a(tc×2), tool, tool] --注入--> [a(tc×2), tool, user(总纲), tool]
    #   配对不仅要"有"，还要**连续**；中间夹一条 user 就算断。
    #   这个错误人眼看不出来，所以必须有一个能机械检查的函数（`pairing_errors`）。

    def _paired(ids):
        _m = [Msg("user", "任务"),
              Msg("assistant", "", tool_calls=[{"id": i, "name": "x", "args": {}} for i in ids])]
        for _i in ids:
            _m.append(Msg("tool", "{}", tool_call_id=_i))
        return _m

    _bad = [Msg("user", "u"),
            Msg("assistant", "", tool_calls=[{"id": "a", "name": "x", "args": {}},
                                              {"id": "b", "name": "y", "args": {}}]),
            Msg("tool", "{}", tool_call_id="a"),
            Msg("user", "中间插了一条 user"),
            Msg("tool", "{}", tool_call_id="b")]
    chk("★ 检查函数能发现「中间被插了 user」这种断法（否则这个 bug 只能靠运气撞到）",
        len(LOOP.pairing_errors(_bad)) == 1, str(LOOP.pairing_errors(_bad))[:70])
    chk("正常的配对不报错", LOOP.pairing_errors(_paired(["a", "b"])) == [],
        str(LOOP.pairing_errors(_paired(["a", "b"]))))

    _cp_msgs = _paired(["a", "b"])
    _cp_out, _ = CP.compact(_cp_msgs, {"keep_tool": 0, "keep_reasoning": 0})
    chk("★ 压缩之后配对仍然完整（压缩只换内容，不删消息）",
        LOOP.pairing_errors(_cp_out) == [], str(LOOP.pairing_errors(_cp_out))[:80])
    group("=== d112 残留扫描器：脏样本必须报出来，干净仓库必须不报 ===")
    # ★ 为什么非要用脏样本：一个只能扫本仓库的检查器，仓库干净时永远是绿的，
    #   这证明不了它抓得住 —— 和「验收只跑 happy path」是同一个病。
    #   所以先造两个已知有毛病的文件，看它报不报、rc 变不变。
    _RX = ROOT / "runs" / "_rx_sample"
    shutil.rmtree(_RX, ignore_errors=True)
    (_RX / "loop").mkdir(parents=True)
    (_RX / "bin").mkdir(parents=True)
    (_RX / "loop" / "bad.py").write_text(
        'def f(out):\n    if "rc" in out:\n        return 1\n    return 2\n', encoding="utf-8")
    (_RX / "bin" / "bad2.py").write_text(
        'def g():\n    """x ^\\s+y"""\n    return 1\n', encoding="utf-8")
    # ★ 还要有一个**根本 parse 不了**的文件（2026-10-26 加的 R9）：
    #   中文里混进 ASCII 双引号那一类错，肉眼看不出来，只有 parse 会指出行号。
    (_RX / "bin" / "bad3.py").write_text(
        'X = "中文里混了"半个引号"，就走不下去了"\n', encoding="utf-8")

    _rc, _out, _err = run(["bin/residue.py", "--root", str(_RX), "--strict"])
    chk("脏样本上 rc=1（不是永远绿）", _rc == 1, "%s %s" % (_rc, _out[:120]))
    chk("★ 抓到了「按 key 猜类型」那一处", "R1" in _out and "rc" in _out, _out[:200])
    chk("★ 抓到了「无效转义」那一处", "R0" in _out and "escape" in _out, _out[:200])
    chk("★ 抓到了「文件 parse 不了」那一处（R9）—— 中文里混进 ASCII 引号，"
        "肉眼看不见，只有 parse 指得出第几行", "R9" in _out and "parse" in _out, _out[:200])
    shutil.rmtree(_RX, ignore_errors=True)

    _rc2, _out2, _ = run(["bin/residue.py", "--strict"])
    chk("干净仓库上 rc=0", _rc2 == 0, _out2[:200])
    chk("★ 说清了自己的天花板：能排除的是「预设的九种」，不是「没有别的错」",
        "九种" in _out2, _out2[:300])
