#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Acceptance checks: Hook payloads, core loop, provider, render/review/audit, and contract locking (d1-d51)."""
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

MODULE_NAME = 'core_loop_and_review'
CONTINUES_GROUP = ''
GROUPS: tuple[str, ...] = (
    '=== d1 Bash 载荷 ===',
    '=== d2 Write 载荷 ===',
    '=== d3 垃圾载荷 ===',
    '=== d4 不合规五行应打回 ===',
    '=== d5 合规五行应放行 ===',
    '=== d6 统计带分母与来源 ===',
    '=== d7 空流水应拒绝启动 ===',
    '=== d8 真实钩子载荷 ===',
    '=== d9 回归：写到哪里不看 cwd ===',
    '=== d10 无 session_id 的夹具不许落盘（防污染）===',
    '=== d11 显示层分工（整份回复必须有本我区块）===',
    '=== d12 循环：模型说完成但验证器红 ⇒ 不许结束 ===',
    '=== d13 循环：原地打转被拦住 ===',
    '=== d14 循环：不限轮数时，模型说完就停（不会无限跑）===',
    '=== d15 循环：不可逆工具要人点头 ===',
    '=== d16 循环：工具抛异常不带崩 ===',
    '=== d17 循环：剧本用完必须显形，不许静默继续 ===',
    '=== d18 仓库里不许出现 API key ===',
    '=== d19 凭据必须在仓库外 ===',
    '=== d20 渲染：自我与本我必须分成两块 ===',
    '=== d21 没有本我时也要能出页（不能崩、也不能编一段出来）===',
    "=== d22 工具返回非 0 不许画成'失败' ===",
    "=== d23 空轨迹要拒绝，不许出一页空白说'没事' ===",
    '=== d24 锚点：批注要贴在它批的那一步下面 ===',
    '=== d25 要求带锚点时，缺了必须能指出来 ===',
    "=== d26 review：空轨迹必须拒绝，不许审出个'没问题' ===",
    '=== d27 review：入口坏了退 3、调不通退 4 —— 两种失败不许混成一个码 ===',
    '=== d34 模型产出不能覆盖人手写的那份 ===',
    '=== d28 ⑤ 只给一个百分比 ⇒ 必须拒收 ===',
    '=== d29 ⑤ 必须由程序填，模型的版本整行覆盖掉 ===',
    '=== d30 provider 必须把 usage 带回来 ===',
    '=== d31 复核执行器：把每条反驳真的跑一遍 ===',
    "=== d32 rc≠0 不许当成'命令失败' ===",
    '=== d33 缺复核命令的批注要能指出来 ===',
    '=== d35 ③ 不写「- 」也要能切成两条 ===',
    '=== d36 证据/复核 不写反引号也算有结构 ===',
    '=== d37 探测脚本：拿新 key 时能当场判断 ===',
    '=== d38 两份 prompt 不许漂移 ===',
    '=== d39 子字段带 - 不许另起一条 ===',
    '=== d40 audit 能用不带反引号的复核命令 ===',
    '=== d41 预算真能配（不是代码里有没有那句话） ===',
    '=== d42 预算用完必须显形 ===',
    '=== d43 词表判据只提示，不阻塞 ===',
    '=== d44 没锁的契约不算契约 ===',
    '=== d45 锁上之后才可信 ===',
    '=== d46 悄悄放宽标准必须被抓到 ===',
    '=== d47 重新 lock 蒙不过去 ===',
    '=== d48 改契约只能走 amend，且要理由 ===',
    '=== d49 run 只报 rc，不假装判过 ===',
    '=== d50 有红的必须报 3，且指出是哪条 ===',
    '=== d51 锁认内容，不认格式 ===',
)


def run_checks(ctx: dict[str, Any] | None = None) -> None:
    if ctx is None:
        ctx = {}
    ensure_repo_on_syspath()
    import shutil
    group("=== d1 Bash 载荷 ===")
    rc, out, err = run(["bin/record-action.py", "--dry"], txt("runs/_t1.json"))
    if not out.strip():
        chk("有输出", False, err[:80])
    else:
        r = json.loads(out)
        chk("act=Bash", r["act"] == "Bash")
        chk("rc=0", r["rc"] == "0")
        chk("out 抽到 stdout 而非整包", r["out"] == "已拷贝 1 个；复核 0 漂移", r["out"])

    group("=== d2 Write 载荷 ===")
    rc, out, err = run(["bin/record-action.py", "--dry"], txt("runs/_t2.json"))
    r = json.loads(out)
    chk("act=Write", r["act"] == "Write")
    chk("files 含目标文件", "L1.对话姿态.md" in r["files"])
    chk("rc 留空（不伪造返回码）", r["rc"] == "", repr(r["rc"]))

    group("=== d3 垃圾载荷 ===")
    rc, out, err = run(["bin/record-action.py", "--dry"], txt("bin/benni.py"))
    chk("无输出", out.strip() == "", out[:40])
    chk("退出码 0", rc == 0, str(rc))

    group("=== d4 不合规五行应打回 ===")
    rc, out, err = run(["bin/benni.py", "check", "runs/_bad.md"])
    d = json.loads(out)
    chk("ok=false", d["ok"] is False)
    chk("退出码 1", rc == 1, str(rc))
    chk("抓到 ④ 为空", any("④" in i for i in d["issues"]))
    chk("抓到 ③ 无有效条目", any("③" in i for i in d["issues"]))

    group("=== d5 合规五行应放行 ===")
    rc, out, err = run(["bin/benni.py", "check", "runs/_good.md"])
    d = json.loads(out)
    chk("ok=true", d["ok"] is True)
    chk("退出码 0", rc == 0, str(rc))
    chk("③ 有效 3 条", d["items_valid"] == 3, str(d["items_valid"]))
    chk("total == valid（无假条目）", d["items_total"] == 3, str(d["items_total"]))

    group("=== d6 统计带分母与来源 ===")
    rc, out, err = run(["bin/benni.py", "stats", "--actions", "runs/actions-2026-10-22.jsonl"])
    chk("带「共 35 条」", "共 35 条" in out)
    chk("区分 recon 35", "recon 35" in out)

    group("=== d7 空流水应拒绝启动 ===")
    rc, out, err = run(["bin/benni.py", "build-prompt", "--actions", "runs/_empty.jsonl"])
    chk("退出码 2", rc == 2, str(rc))
    chk('明确说「没得审」', "没得审" in err)

    group("=== d8 真实钩子载荷 ===")
    rc, out, err = run(["bin/record-action.py", "--dry"], txt("runs/_t3.json"))
    r = json.loads(out) if out.strip() else {}
    chk("act=Bash", r.get("act") == "Bash")
    chk("rc=0（取自 exitCode）", r.get("rc") == "0", repr(r.get("rc")))
    chk("out 为空（载荷无 stdout，不许编）", r.get("out") == "", repr(r.get("out")))
    chk("model 非空", bool(r.get("model")), repr(r.get("model")))
    chk("uid 非空（将来可回查输出）", bool(r.get("uid")), repr(r.get("uid")))

    group("=== d9 回归：写到哪里不看 cwd ===")
    import importlib.util
    import os
    import tempfile

    spec = importlib.util.spec_from_file_location("ra", str(ROOT / "bin" / "record-action.py"))
    ra = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ra)
    old = os.getcwd()
    try:
        os.chdir(tempfile.gettempdir())          # 站到别处，看它会不会写错位置
        p_from_tmp = ra._run_dir()
    finally:
        os.chdir(old)
    p_from_root = ra._run_dir()

    # ★ 别断言目录"叫什么"：断言它**跟着脚本走、与 cwd 无关**。
    #   2026-10-23 建独立仓库时踩过：原来写死 `name == "agent-run"`，
    #   仓库改名 agent-harness 就红 —— 把"名字"当成了"身份"。
    chk("与从项目根取到的一致", str(p_from_tmp) == str(p_from_root),
        "%s vs %s" % (p_from_tmp, p_from_root))
    chk("就是脚本所在的仓库根", p_from_tmp.resolve() == ROOT.resolve(),
        "%s vs %s" % (p_from_tmp, ROOT))
    chk("站到系统 temp 下也没变（不受 cwd 影响）",
        str(p_from_tmp) == str(p_from_root) and not str(p_from_tmp).startswith(tempfile.gettempdir()),
        str(p_from_tmp))

    group("=== d10 无 session_id 的夹具不许落盘（防污染）===")
    import shutil

    probe_dir = ROOT / "runs" / "_d10"
    if probe_dir.exists():
        shutil.rmtree(probe_dir, ignore_errors=True)
    probe_dir.mkdir(parents=True)
    before = list(probe_dir.glob("actions-*.jsonl"))
    rc, out, err = run(["bin/record-action.py", "--run-dir", str(probe_dir)], txt("runs/_t1.json"))
    after = list(probe_dir.glob("actions-*.jsonl"))
    chk("夹具（无 session_id）没生成流水文件", len(after) == len(before) == 0,
        "生成了 %d 个" % len(after))
    rc2, out2, _ = run(["bin/record-action.py", "--dry"], txt("runs/_t3.json"))
    chk("真实载荷（有 session_id）在 dry 下仍能打印", bool(out2.strip()))
    shutil.rmtree(probe_dir, ignore_errors=True)

    group("=== d11 显示层分工（整份回复必须有本我区块）===")
    rc, out, err = run(["bin/benni.py", "check", "--display", "runs/round-01/draft.md"])
    d = json.loads(out) if out.strip() else {}
    chk("无标记的回复被判不合规", d.get("ok") is False, str(d.get("ok")))
    chk("明确指出缺标记", any("本我区块标记" in i for i in (d.get("issues") or [])),
        str(d.get("issues"))[:60])
    rc2, out2, _ = run(["bin/benni.py", "check", "--display", "runs/round-01/reply.md"])
    d2 = json.loads(out2) if out2.strip() else {}
    chk("有标记的回复放行", d2.get("ok") is True, str(d2.get("verdict")))

    group("=== d12 循环：模型说完成但验证器红 ⇒ 不许结束 ===")
    sys.path.insert(0, str(ROOT))
    from loop.provider import (MockProvider, OpenAICompatProvider,      # noqa: E402
                               Reply, Msg, Interrupted, retryable, backoff,
                               sse_payload, stream_reply)
    from loop.tools import (default_registry, readonly_registry,      # noqa: E402
                            Tool, ZONES, Registry, _recent_runs,
                            _read_file, _edit_file, _write_file, _run_check, reset_read_state)
    from loop import loop as LOOP                   # noqa: E402
    from loop.charter import CharterState           # noqa: E402
    from loop import charter as CH                  # noqa: E402
    from loop import usage as US                    # noqa: E402
    from loop import compact as CP                  # noqa: E402
    from loop import verify as VF                   # noqa: E402
    from loop.lease import Lease, describe          # noqa: E402
    from loop.policy import Policy                  # noqa: E402
    from loop.session import (Session, normalize_harness,   # noqa: E402
                              normalize_platform, timeline)

    reg = default_registry(ROOT)
    tick = {"n": 0}

    def _verify_twice():
        tick["n"] += 1
        return {"ok": tick["n"] >= 2, "reason": "" if tick["n"] >= 2 else "还差一条"}

    r = LOOP.run("t", MockProvider([{"text": "我做完了"},
                                    {"tool": "read_file", "args": {"path": "README.md"}},
                                    {"text": "现在真做完了"}]),
                 reg, _verify_twice, max_turns=6)
    chk("最终 status=success", r["status"] == "success", r["status"])
    chk("第一次声称完成被驳回（有 ok=false 的 verify）",
        any(a["act"] == "verify" and not a.get("ok") for a in r["actions"]))

    group("=== d13 循环：原地打转被拦住 ===")
    r = LOOP.run("t", MockProvider([{"tool": "read_file", "args": {"path": "README.md"}}] * 6),
                 reg, lambda: {"ok": False, "reason": "x"}, max_turns=8, max_same=2)
    chk("status=stuck", r["status"] == "stuck", r["status"])

    group("=== d14 循环：不限轮数时，模型说完就停（不会无限跑）===")
    # ★ 设计变了（2026-10-24 用户拍板）：轮数上限不该存在。
    #   原话：「轮数上限这种限制是不应该加的……不卡时限，尽量提供资源，
    #         让 ai 自己确认自己是否都做到了。」
    #   所以这里测的从"跑满就停"变成"说完就停" —— 轮数不设限也不会失控，
    #   因为停在行为判据上（最终答复 / stuck / 人叫停），不是停在数字上。
    r = LOOP.run("t", MockProvider([{"text": "做完了"}, {"text": "确实做完了"}]),
                 reg, lambda: {"ok": False, "reason": "永远不绿"}, max_turns=0)
    # ★ 2026-10-25 改了：判据不再驱动重试（对齐 Codex/Claude Code 的"说完就停"），
    #   所以剧本第二步根本不会被用到 —— 第一次给出最终答复就结束。
    chk("★★ max_turns=0 = 不限；模型给出最终答复就停（判据不过也不重跑）",
        r["status"] == "success" and r["turns"] == 1,
        "%s / %s 轮" % (r["status"], r["turns"]))

    group("=== d15 循环：不可逆工具要人点头 ===")
    reg2 = default_registry(ROOT)
    reg2.add(Tool("delete_all", "删掉所有东西。", {"type": "object", "properties": {}},
                  lambda: {"ok": True}, zone="consumed", kind="write"))
    r = LOOP.run("t", MockProvider([{"tool": "delete_all", "args": {}}]), reg2,
                 lambda: {"ok": True}, max_turns=4)
    chk("status=needs_human", r["status"] == "needs_human", r["status"])
    chk("记下了 zone（人该看到的是「落在哪一档」）",
        any(a.get("zone") == "consumed" for a in r["actions"]), str(r["actions"][0])[:80])

    group("=== d16 循环：工具抛异常不带崩 ===")
    reg3 = default_registry(ROOT)
    reg3.add(Tool("boom", "会炸。", {"type": "object", "properties": {}},
                  lambda: (_ for _ in ()).throw(ValueError("炸了")), zone="offflow",
                  kind="meta"))
    r = LOOP.run("t", MockProvider([{"tool": "boom", "args": {}}, {"text": "算了"}]),
                 reg3, lambda: {"ok": True}, max_turns=4)
    chk("没抛出去，仍返回结果", isinstance(r, dict) and "status" in r)
    chk("第一条动作记成 tool（没变成 error）",
        r["actions"][0]["act"] == "tool", r["actions"][0]["act"])

    group("=== d17 循环：剧本用完必须显形，不许静默继续 ===")
    # 注意：循环**不该崩**（崩了就没法记流水），但必须把原因报出来。
    r = LOOP.run("t", MockProvider([{"text": "完了"}]), reg,
                 lambda: {"ok": False, "reason": "x"}, max_turns=5)
    # ★ 剧本用不完也不再报错：判据不过就结束，不会去要第二轮。
    chk("判据不过也直接结束（不再向 provider 要第二轮）", r["status"] == "success", r["status"])
    chk("收尾理由里如实写了「判据未过」", "判据未过" in str(r.get("why") or ""),
        str(r.get("why"))[:60])

    group("=== d18 仓库里不许出现 API key ===")
    import re as _re

    pat = _re.compile(r"sk-[A-Za-z0-9]{20,}")
    leaks = []
    _SKIP_PARTS = {".git", "node_modules", ".cache", "__pycache__"}
    for f in ROOT.rglob("*"):
        if not f.is_file() or _SKIP_PARTS & set(f.parts):
            continue
        # ★ 第三方依赖和下载缓存不参与扫描：它们是二进制，按 utf-8 忽略错误地读进来
        #   会"匹配"到 key 的形状（实测：electron 的 nl.pak 报了个假的）。
        #   但**跳过不等于放过** —— 它们已经被 .gitignore 挡在仓库外，那一层才是真正的防线。
        if f.suffix in (".jsonl", ".pyc", ".pak", ".zip", ".exe", ".dll"):
            continue
        try:
            t = f.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        if pat.search(t):
            leaks.append(str(f.relative_to(ROOT)))
    chk("没有明文 key 入库", not leaks, "、".join(leaks))

    group("=== d19 凭据必须在仓库外 ===")
    cred = Path(OpenAICompatProvider.CRED_PATH).resolve()
    in_repo = ROOT.resolve() in cred.parents or cred == ROOT.resolve()
    chk("credentials.env 不在仓库内", not in_repo, str(cred))
    try:
        chk("读取凭据不崩", isinstance(OpenAICompatProvider._read_creds(), dict))
    except Exception as e:
        chk("读取凭据不崩", False, "%s: %s" % (type(e).__name__, e))

    # ── d20~d23 渲染层：把它做的事翻成人话的那一层 ──────────────────────
    # ★ 为什么要给"渲染"写验收：这一层最容易被当成"只是样式"，
    #   但它做的判断是**语义**的（比如把 ok=false 画成失败还是画成"没找到"），
    #   画错了就是教人看错东西，比逻辑错更难发现。
    group("=== d20 渲染：自我与本我必须分成两块 ===")
    rc, out, err = run(["bin/render.py", "--trace", "runs/loop-render.jsonl",
                        "--benni", "runs/render-round/benni.md",
                        "--out", "runs/_t_report.html"])
    html = (ROOT / "runs" / "_t_report.html").read_text(encoding="utf-8") if rc == 0 else ""
    chk("渲染成功", rc == 0, err[:120])
    chk("有自我区块", 'class="self"' in html, "找不到 class=self")
    chk("有本我区块", 'class="benni"' in html, "找不到 class=benni")
    chk("测试者区块写明'不是执行者'", "不是执行者" in html)
    # ★ ③ 不进底部区块了 —— 它被拆成一条条，贴在被批的那一步下面（见 d24）。
    #   所以这里查的是「①②④⑤ 在底部 + ③ 变成了内联批注」，不是"五个符号都在页面上"。
    chk("总评 ①②④⑤ 都在页面上", all(m in html for m in ("①", "②", "④", "⑤")))
    chk("③ 变成了 3 条内联批注（含 1 条撤回）",
        html.count('class="note') == 3, str(html.count('class="note')))
    chk("撤回那条单独一种样式", html.count('note retract') == 1,
        str(html.count('note retract')))
    chk("没把本我塞进自我区",
        html.find('class="self"') < html.find('class="benni"'),
        "本我排在自我前面了")

    group("=== d21 没有本我时也要能出页（不能崩、也不能编一段出来）===")
    rc, out, err = run(["bin/render.py", "--trace", "runs/loop-real.jsonl",
                        "--out", "runs/_t_nob.html"])
    chk("渲染成功", rc == 0, err[:120])
    h2 = (ROOT / "runs" / "_t_nob.html").read_text(encoding="utf-8") if rc == 0 else ""
    chk("没有本我区块", 'class="benni"' not in h2)
    chk("自我区块照常出", 'class="self"' in h2)

    group("=== d22 工具返回非 0 不许画成'失败' ===")
    sys.path.insert(0, str(ROOT / "bin"))
    import render as R                                            # noqa: E402
    mk, sent, _ = R.step_sentence({"act": "tool", "tool": "run_check", "ok": False,
                                   "out": "退出码 1｜"})
    chk("ok=false 用中性符号不用 ✗", mk != "✗", "实际是 %r" % mk)
    chk("措辞是'返回非 0'而不是'失败'", "非 0" in sent, sent[:60])
    mk2, sent2, _ = R.step_sentence({"act": "tool", "tool": "read_file", "ok": True,
                                     "out": "读到 10 字符"})
    chk("ok=true 用 ✓", mk2 == "✓", "实际是 %r" % mk2)

    group("=== d23 空轨迹要拒绝，不许出一页空白说'没事' ===")
    (ROOT / "runs" / "_t_empty.jsonl").write_text("", encoding="utf-8")
    rc, out, err = run(["bin/render.py", "--trace", "runs/_t_empty.jsonl",
                        "--out", "runs/_t_empty.html"])
    chk("退出码 2", rc == 2, str(rc))
    for f in ("_t_report.html", "_t_nob.html", "_t_empty.jsonl", "_t_empty.html"):
        p = ROOT / "runs" / f
        if p.exists():
            p.unlink()

    group("=== d24 锚点：批注要贴在它批的那一步下面 ===")
    # 造一份「一条锚定 + 一条没锚」的本我
    _tb = ROOT / "runs" / "_t_benni.md"
    _tb.write_text(
        "① 对得上吗\n   对上了\n"
        "② 我看到的\n   - 有 2 步\n"
        "③ 我怀疑的\n"
        "- 第一条批的是第二步，应该贴在第二步下面。\n"
        "  证据：`grep -c x runs/_t_benni.md` → 0，缺一条\n"
        "  复核：`grep -c x runs/_t_benni.md` → 应为 0\n"
        "  锚点：第 2 步\n"
        "- 第二条没写锚点，应该掉进「没锚上」那块。\n"
        "  证据：`ls runs/_t_benni.md` → 有，缺锚点\n"
        "  复核：`ls runs/_t_benni.md` → 应有\n"
        "④ 我没查的\n   没查别的东西\n"
        "⑤ 我提醒的\n   用了 10%\n", encoding="utf-8")
    rc, out, err = run(["bin/render.py", "--trace", "runs/loop-render.jsonl",
                        "--benni", "runs/_t_benni.md", "--out", "runs/_t_anchor.html"])
    h = (ROOT / "runs" / "_t_anchor.html").read_text(encoding="utf-8") if rc == 0 else ""
    chk("渲染成功", rc == 0, err[:120])
    i_step2 = h.find("第 2 步")
    i_step3 = h.find("第 3 步")
    i_note1 = h.find("第一条批的是第二步")
    i_note2 = h.find("第二条没写锚点")
    chk("锚点批注排在它那一步之后", i_step2 >= 0 and i_note1 > i_step2)
    chk("锚点批注排在下一条之前", i_step3 < 0 or (i_note1 < i_step3))
    chk("没锚的批注不贴在步骤里", i_note2 > i_step3 > 0)
    chk("没锚的进「没锚上」区块", "没锚上" in h)
    chk("没锚的没被静默丢掉", i_note2 > 0)

    group("=== d25 要求带锚点时，缺了必须能指出来 ===")
    # ★ 为什么不用 runs/round-01/benni.md 当样本：那份是 v1.5 之前写的，
    #   ③ 本身就不达标（缺证据行）⇒ 会被整条作废，根本进不到"有没有锚点"的统计。
    #   ⇒ 用一份**合规但没写锚点**的样本，才测得到这件事。
    _tn = ROOT / "runs" / "_t_noanchor.md"
    _tn.write_text(
        "① 对得上吗\n   对上了\n② 我看到的\n   - 有 2 步\n"
        "③ 我怀疑的\n- 这条批的是第二步，但忘了写锚点。\n"
        "  证据：`grep -c x runs/_t_noanchor.md` → 0，缺一条\n"
        "  复核：`grep -c x runs/_t_noanchor.md` → 应为 0\n"
        "④ 我没查的\n   没查别的\n⑤ 我提醒的\n   用了 10%\n", encoding="utf-8")
    rc, out, _ = run(["bin/benni.py", "check", "--require-anchor", "runs/_t_noanchor.md"])
    d = json.loads(out)
    chk("合规但无锚点 ⇒ 判红", d.get("ok") is False, d.get("verdict", "")[:40])
    chk("指出缺锚点的是哪一条", d.get("not_anchored") == 1, str(d.get("not_anchored")))
    rc, out, _ = run(["bin/benni.py", "check", "runs/render-round/benni.md"])
    d = json.loads(out)
    chk("新样本：2 条有效全锚定 + 1 条撤回",
        d.get("anchored") == 2 and d.get("not_anchored") == 0
        and d.get("retracted") == 1 and d.get("items_dropped") == 0,
        "anchored=%s retracted=%s dropped=%s" % (
            d.get("anchored"), d.get("retracted"), d.get("items_dropped")))
    chk("新样本：每条有效批注都可复核", d.get("rechecked") == 2 and d.get("not_rechecked") == 0,
        "rechecked=%s not=%s" % (d.get("rechecked"), d.get("not_rechecked")))

    group("=== d26 review：空轨迹必须拒绝，不许审出个'没问题' ===")
    (ROOT / "runs" / "_t_empty2.jsonl").write_text("", encoding="utf-8")
    rc, out, err = run(["bin/review.py", "--trace", "runs/_t_empty2.jsonl",
                        "--benni-out", "runs/_t_rv.md"])
    chk("退出码 2", rc == 2, str(rc))
    chk("说明是「没得审」", "没得审" in err, err[:80])

    group("=== d27 review：入口坏了退 3、调不通退 4 —— 两种失败不许混成一个码 ===")
    env_back = dict(os.environ)
    try:
        os.environ["HARNESS_REVIEW_BASE_URL"] = "http://127.0.0.1:9/v1"
        os.environ["HARNESS_REVIEW_API_KEY"] = "sk-invalid-for-test"
        os.environ["HARNESS_REVIEW_MODEL"] = "x"
        # ★ 必须带 --trace：review.py 现在的规则是"没轨迹就不跑"（返回 2），
        #   不先过轨迹这一关，测的就不是凭据/调用。
        # ★★ 这一段原来断言"退出码 3"，可它给了**假但齐全**的 key 和端点 ——
        #   那走的是"入口建好了、调用失败"，跟"没配凭据"是两件事。
        #   两者共用一个 3 的后果：网络一抖，界面上写着「去配凭据」，
        #   人照着去翻一个根本没问题的配置（2026-10-27 真发生过）。
        #   ⇒ 现在是 3 = 入口坏了，4 = 调不通，各测各的。
        r = subprocess.run([PY, "bin/review.py", "--provider", "review",
                            "--trace", "runs/loop-render.jsonl",
                            "--benni-out", "runs/_t_rv.md"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=str(ROOT))
        chk("★★ 凭据齐全但调不通 ⇒ 退出码 4（不是 3）", r.returncode == 4, str(r.returncode))
        chk("没写出本我文件（不能假装审过）", not (ROOT / "runs" / "_t_rv.md").exists())

        # 反例：**真的没有凭据** ⇒ 3。两个码必须能分开，否则等于没分。
        for _k in ("HARNESS_REVIEW_BASE_URL", "HARNESS_REVIEW_API_KEY", "HARNESS_REVIEW_MODEL"):
            os.environ.pop(_k, None)
        os.environ["HARNESS_CREDS"] = str(ROOT / "runs" / "_t_nocreds.env")
        (ROOT / "runs" / "_t_nocreds.env").write_text("", encoding="utf-8")
        # ★★ 还得把**模型档案**指到空的（2026-10-27 实测红了）：
        #   用户机器上 models.json 里有档案之后，就算环境变量和 credentials.env 都清空，
        #   provider 仍能从档案里拿到完整配置 ⇒ 它走的是"调不通"那条路，返回的不是 3。
        #   ⇒ 判据要控制**全部输入源**（环境 / 凭据文件 / 档案），
        #     否则它测的是"上一段留下的状态"，不是这一条想测的东西。
        os.environ["HARNESS_MODELS"] = str(ROOT / "runs" / "_t_nomodels.json")
        (ROOT / "runs" / "_t_nomodels.json").write_text("{}", encoding="utf-8")
        r2 = subprocess.run([PY, "bin/review.py", "--provider", "review",
                             "--trace", "runs/loop-render.jsonl",
                             "--benni-out", "runs/_t_rv.md"],
                            capture_output=True, text=True, encoding="utf-8",
                            errors="replace", cwd=str(ROOT))
        chk("★★ 真没凭据 ⇒ 退出码 3（和上面那条必须不同）", r2.returncode == 3, str(r2.returncode))
    finally:
        os.environ.clear()
        os.environ.update(env_back)
        for _f in ("_t_nocreds.env", "_t_nomodels.json"):
            _q = ROOT / "runs" / _f
            if _q.exists():
                _q.unlink()
    for f in ("_t_benni.md", "_t_anchor.html", "_t_empty2.jsonl", "_t_rv.md", "_t_noanchor.md"):
        p = ROOT / "runs" / f
        if p.exists():
            p.unlink()

    group("=== d34 模型产出不能覆盖人手写的那份 ===")
    # ★ 默认输出路径原来和手写留档同名（都是 benni.md）——
    #   额度一恢复，一条命令就会把历史留档悄悄覆盖，而且没人会发现。
    #   判据：「默认值只在错了也能一眼看出来时才允许存在」，这个默认值不满足。
    _src = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
    dflt = re.search(r'--benni-out",\s*\n?\s*default=str\(ROOT / "runs" / "render-round" / "([^"]+)"\)',
                     _src)
    chk("review.py 有明确的默认输出", dflt is not None, "没找到 default")
    chk("默认输出不叫 benni.md（否则会覆盖手写那份）",
        bool(dflt) and dflt.group(1) != "benni.md",
        dflt.group(1) if dflt else "?")
    chk("产出带来源头（手写/模型写能分）", "由 review.py 生成" in _src)
    chk("手写那份还在", (ROOT / "runs" / "render-round" / "benni.md").exists())

    group("=== d28 ⑤ 只给一个百分比 ⇒ 必须拒收 ===")
    # ★ 起因：出现过「约 97%（不是程序给的数，是我自己估的）」，检查器**放行了**。
    #   一个估出来的数写在报告里，是最坏的一种：它长得像测量结果，却没人能复核。
    _t5 = ROOT / "runs" / "_t_b5.md"
    HEAD = ("① 对得上吗\n   对上了\n② 我看到的\n   - 一条\n"
            "③ 我怀疑的\n- 这条批第一步，说得出缺什么。\n"
            "  证据：`grep -c x runs/_t_b5.md` → 0，缺一条\n"
            "  复核：`grep -c x runs/_t_b5.md` → 应为 0\n  锚点：第 1 步\n"
            "④ 我没查的\n   没查别的\n")
    cases = [
        ("⑤ 我提醒的\n   这一轮上下文已用约 97%\n", False, "光秃秃百分比"),
        ("⑤ 我提醒的\n   本轮上下文已用约 40%（按可见段落估）\n", False, "估的"),
        ("⑤ 我提醒的\n   测不到：这次没有接口用量\n", True, "测不到"),
        ("⑤ 我提醒的\n   实测：上下文 36 token，输出 59 token，上限 131072 ⇒ 0.03%\n", True, "实测"),
        ("⑤ 我提醒的\n   实测：用了 3%\n", False, "自称实测但没 token 数"),
    ]
    for _case, want_ok, why in cases:
        _t5.write_text(HEAD + _case, encoding="utf-8")
        rc, out, _ = run(["bin/benni.py", "check", "runs/_t_b5.md"])
        d = json.loads(out)
        chk("%s ⇒ %s" % (why, "放行" if want_ok else "拒收"),
            (d.get("ok") is True) == want_ok,
            (d.get("issues") or ["(无 issue)"])[0][:50])

    group("=== d29 ⑤ 必须由程序填，模型的版本整行覆盖掉 ===")
    sys.path.insert(0, str(ROOT / "bin"))
    import review as RV                                          # noqa: E402
    from types import SimpleNamespace                            # noqa: E402
    fake = SimpleNamespace(usage={"prompt_tokens": 1168, "completion_tokens": 42})
    line = RV.ctx_line(fake, "HARNESS")
    chk("有 usage ⇒ 写成实测并给 token", line.startswith("实测") and "1168 token" in line, line[:60])
    no_u = SimpleNamespace(usage={})
    line2 = RV.ctx_line(no_u, "HARNESS")
    chk("没 usage ⇒ 写测不到，不许编百分比", line2.startswith("测不到") and "%" not in line2, line2[:50])
    _tx = "① a\n② b\n③ c\n④ d\n⑤ 我提醒的\n   本轮上下文已用约 40%（估）\n"
    fixed = RV.put_mark(_tx, "⑤", "实测：x token")
    chk("模型自己编的那个数被整行换掉", "约 40%" not in fixed, fixed.splitlines()[-1][:40])
    chk("换完只剩一行 ⑤", fixed.count("⑤") == 1, str(fixed.count("⑤")))

    group("=== d30 provider 必须把 usage 带回来 ===")
    from loop.provider import Reply as _R                        # noqa: E402
    chk("默认 usage 是空字典不是 None", _R().usage == {})
    chk("能带 usage", _R(usage={"prompt_tokens": 5}).usage.get("prompt_tokens") == 5)
    for f in ("_t_b5.md",):
        p = ROOT / "runs" / f
        if p.exists():
            p.unlink()

    group("=== d31 复核执行器：把每条反驳真的跑一遍 ===")
    rc, out, err = run(["bin/audit.py", "runs/render-round/benni.md"])
    chk("能跑，退出 0", rc == 0, err[:120])
    chk("列出了撤回那条", "撤回" in out, "")
    chk("把命令的真实输出摆出来了", "rc=" in out and "│" in out, "")
    chk("自称不判对错", "不判断对错" in out, "")

    group("=== d32 rc≠0 不许当成'命令失败' ===")
    # ★ grep 没匹配就是 rc=1，那常常正是这条复核要的结果。
    #   把它报成"失败"就是又把"没找到"说成"出错了" —— 今天第三次栽在同一个坑。
    _t7 = ROOT / "runs" / "_t_audit.md"
    _t7.write_text(
        "③ 我怀疑的\n- 这条故意让 grep 一条都搜不到，验证不会因此报失败。\n"
        "  证据：`grep -c 绝对不存在的字符串xyz runs/_t_audit.md` → 0，缺一条\n"
        "  复核：`grep -c 绝对不存在的字符串xyz runs/_t_audit.md` → 应为 0\n"
        "  锚点：第 1 步\n", encoding="utf-8")
    rc, out, err = run(["bin/audit.py", "runs/_t_audit.md"])
    chk("grep 无匹配不算失败（退出码 0）", rc == 0, "rc=%s" % rc)
    chk("明确写了 rc≠0 不算失败", "不算失败" in out, "")

    group("=== d33 缺复核命令的批注要能指出来 ===")
    _t7.write_text(
        "① 对得上吗\n   对上了\n② 我看到的\n   - 一条\n"
        "③ 我怀疑的\n- 这条批第一步，但没有复核命令。\n"
        "  证据：`ls runs/_t_audit.md` → 有，缺一条\n"
        "  锚点：第 1 步\n"
        "④ 我没查的\n   没查别的\n⑤ 我提醒的\n   测不到：夹具不需要\n", encoding="utf-8")
    rc, out, _ = run(["bin/audit.py", "runs/_t_audit.md"])
    chk("退出码 1", rc == 1, str(rc))
    chk("指出这条无法验证", "无法验证" in out, "")
    rc, out, _ = run(["bin/benni.py", "check", "runs/_t_audit.md"])
    d = json.loads(out)
    chk("check 也判红（缺复核是阻塞项）",
        d.get("ok") is False and any("复核" in i for i in (d.get("issues") or [])),
        str(d.get("issues", [""])[0])[:60])
    for f in ("_t_audit.md",):
        p = ROOT / "runs" / f
        if p.exists():
            p.unlink()

    group("=== d35 ③ 不写「- 」也要能切成两条 ===")
    # ★ 实测踩过：模型输出两条内容完全正确，只因为没写 "-" 就被并成一条、整条吞掉。
    #   切条不能只认标点 —— 每条都以「锚点：」结尾，那是天然分隔符。
    _t8 = ROOT / "runs" / "_t_nobullet.md"
    _t8.write_text(
        "① 对得上吗\n   对上了\n② 我看到的\n   - 一条\n"
        "③ 我怀疑的\n"
        "第一条说缺全文。\n"
        "  证据：读文件只给了前 4000 字\n"
        "  复核：wc -c runs/_t_nobullet.md\n"
        "  锚点：第 1 步\n"
        "第二条说缺动态导入检查。\n"
        "  证据：只匹配行首 import\n"
        "  复核：grep -c import runs/_t_nobullet.md\n"
        "  锚点：第 2 步\n"
        "④ 我没查的\n   没查别的\n⑤ 我提醒的\n   测不到：夹具\n", encoding="utf-8")
    rc, out, _ = run(["bin/benni.py", "check", "runs/_t_nobullet.md"])
    d = json.loads(out)
    chk("切成 2 条", d.get("items_total") == 2, str(d.get("items_total")))
    chk("两条都算有效", d.get("items_valid") == 2, str(d.get("items_valid")))

    group("=== d36 证据/复核 不写反引号也算有结构 ===")
    # ★ 实测踩过：要求"必须出现反引号"是拿标点当结构的替身，正确内容会被误杀。
    chk("本条夹具就是不带反引号的，已通过", d.get("ok") is True, str(d.get("issues", [])[:1]))
    chk("两条都被认成可复核", d.get("rechecked") == 2, str(d.get("rechecked")))
    _t8.unlink()

    group("=== d37 探测脚本：拿新 key 时能当场判断 ===")
    rc, out, err = run(["bin/probe-model.py", "--help"])
    chk("--help 可用", rc == 0 and "--base" in out)
    rc, out, err = run(["bin/probe-model.py"])
    chk("缺参数退 2", rc == 2, str(rc))
    env_back2 = dict(os.environ)
    try:
        os.environ["HARNESS_REVIEW_BASE_URL"] = "http://127.0.0.1:9/v1"
        os.environ["HARNESS_REVIEW_API_KEY"] = "sk-x"
        os.environ["HARNESS_REVIEW_MODEL"] = "x"
        r = subprocess.run([PY, "bin/probe-model.py", "--profile", "HARNESS_REVIEW"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=str(ROOT))
        chk("连不上退 3", r.returncode == 3, str(r.returncode))
    finally:
        os.environ.clear(); os.environ.update(env_back2)
    _src = (ROOT / "bin" / "probe-model.py").read_text(encoding="utf-8")
    chk("探测项里含格式合规（最关键那一项）", "本我格式合规" in _src)
    chk("会算每次/每月花费", "一个月" in _src)

    group("=== d38 两份 prompt 不许漂移 ===")
    # ★ 实测踩过：benni.py 的 prompt 里早就要求「复核」，而 review.py 是另一份拷贝，
    #   漏了这条 ⇒ 独立本我产出的 4 条全部"缺复核"。
    #   **同一份规格写在两个地方，改一处不改另一处，就一定会漂。**
    _b = (ROOT / "bin" / "benni.py").read_text(encoding="utf-8")
    _r = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
    for _name, _s in (("benni.py", _b), ("review.py", _r)):
        chk("%s 的 prompt 要求「复核」" % _name, "复核：" in _s)
        chk("%s 的 prompt 要求「锚点」" % _name, "锚点：第 N 步" in _s)

    group("=== d39 子字段带 - 不许另起一条 ===")
    # ★ 实测踩过：模型把「证据/复核/锚点」也加了 "- " ⇒ 3 条批注被切成 17 条、全部作废。
    _t9 = ROOT / "runs" / "_t_subbullet.md"
    _t9.write_text(
        "① 对得上吗\n   对上了\n② 我看到的\n   - 一条\n"
        "③ 我怀疑的：\n"
        "- 第一条缺全量覆盖。\n- 证据：只读到前 4000 字\n"
        "- 复核：wc -c runs/_t_subbullet.md\n- 锚点：第 1 步\n"
        "④ 我没查的\n   没查别的\n⑤ 我提醒的\n   测不到：夹具\n", encoding="utf-8")
    rc, out, _ = run(["bin/benni.py", "check", "runs/_t_subbullet.md"])
    d = json.loads(out)
    chk("切成 1 条（不是 5 条）", d.get("items_total") == 1, str(d.get("items_total")))
    chk("这一条有效", d.get("items_valid") == 1, str(d.get("items_valid")))
    _t9.unlink()

    group("=== d40 audit 能用不带反引号的复核命令 ===")
    # ★ 实测踩过：只从反引号里取命令 ⇒ 模型写「复核：grep ...」（无反引号）被判"无法验证"。
    _t10 = ROOT / "runs" / "_t_nobt.md"
    _t10.write_text(
        "③ 我怀疑的\n- 这条缺一个文件。\n"
        "  证据：ls 看不到它\n"
        "  复核：ls runs/_t_nobt.md\n"
        "  锚点：第 1 步\n", encoding="utf-8")
    rc, out, _ = run(["bin/audit.py", "runs/_t_nobt.md"])
    chk("认出了这条复核命令", "ls runs/_t_nobt.md" in out, out[:80])
    chk("没有报'缺复核命令'", "缺复核命令 0 条" in out, out[:60])
    chk("全过时退出 0", rc == 0, str(rc))
    _t10.unlink()

    group("=== d41 预算真能配（不是代码里有没有那句话） ===")
    # ★ 这一组原来四句全是 grep 源码。体检时被标成"疑似弱断言"：
    #   改实现不改行为它会红，行为坏了但字符串还在它会绿。
    #   现在改成**真构造一个 provider** 看它读没读到 —— 不联网，构造不发请求。
    import os as _os
    _os.environ["T9TEST_MAXTOK"] = "123"
    _os.environ["T9TEST_TIMEOUT"] = "77"
    try:
        from loop.provider import OpenAICompatProvider as _OCP          # noqa: E402
        _p1 = _OCP(profile="T9TEST", base_url="http://x", api_key="k", model="m")
        chk("设 MAXTOK=123 ⇒ 真的读到 123", _p1.max_tokens == 123, str(_p1.max_tokens))
        chk("设 TIMEOUT=77 ⇒ 真的读到 77", _p1.timeout == 77, str(_p1.timeout))
        del _os.environ["T9TEST_MAXTOK"]
        del _os.environ["T9TEST_TIMEOUT"]
        _p2 = _OCP(profile="T9TEST", base_url="http://x", api_key="k", model="m")
        # ★★ 反过来了（2026-10-27，用户：「我说过不限制 LLM 的 token 使用，
        #   要不然长任务根本没法用」）。原来这里要求"不设 ⇒ 0（交给服务端默认）"，
        #   而**不传并不等于不限制**：服务端默认只有 4096，思考一吃就光 ——
        #   实测 `content=0 reasoning=2083 finish_reason=length`，界面上就是「它不说话」。
        #   ⇒ 真正的"不限制"是显式要满：默认 32768。成本由上下文和轮次控，不由这个参数控。
        chk("★★★ 不设 ⇒ 预算**足够大**（32768），不是 0 —— 不传时服务端默认小到会截空正文",
            _p2.max_tokens >= 32768, str(_p2.max_tokens))
        _os.environ["T9ZERO_MAXTOK"] = "0"
        _pz = _OCP(profile="T9ZERO", base_url="http://x", api_key="k", model="m")
        _os.environ.pop("T9ZERO_MAXTOK", None)
        chk("★★ 显式 `MAXTOK=0` ⇒ 0（交回服务端；这是唯一的出口，而且它更小）",
            _pz.max_tokens == 0, str(_pz.max_tokens))
        chk("不设 ⇒ 超时默认 300", _p2.timeout == 300, str(_p2.timeout))
    finally:
        _os.environ.pop("T9TEST_MAXTOK", None)
        _os.environ.pop("T9TEST_TIMEOUT", None)
    # 留一条文本检查做防回归：真被硬编了，上面四条不一定抓得到
    chk("没有硬编 timeout=120", "timeout = 120" not in txt("loop/provider.py"))

    group("=== d42 预算用完必须显形 ===")
    from loop.provider import Reply as _RP                              # noqa: E402
    chk("Reply 默认有 finish_reason 字段", _RP().finish_reason == "")
    chk("能带 finish_reason", _RP(finish_reason="length").finish_reason == "length")
    _rv = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
    chk("review 会检查 length", "finish_reason" in _rv and "被截断" in _rv)

    group("=== d43 词表判据只提示，不阻塞 ===")
    # ★ 实测连续误杀：「会被漏掉，它没查」「谁也无从看见」「那把尺子从没被使用」。
    #   能机械判的（人话/证据/复核/锚点）才拦；判不准的（缺没缺什么）只提示。
    _t11 = ROOT / "runs" / "_t_nogap.md"
    _t11.write_text(
        "① 对得上吗\n   对上了\n② 我看到的\n   - 一条\n"
        "③ 我怀疑的\n- 这个结论覆盖的范围比它实际看到的大得多。\n"
        "  证据：read_file 自报 14856 字，实际只交付前 4000 字\n"
        "  复核：wc -c runs/_t_nogap.md\n"
        "  锚点：第 2 步\n"
        "④ 我没查的\n   没查别的\n⑤ 我提醒的\n   测不到：夹具\n", encoding="utf-8")
    rc, out, _ = run(["bin/benni.py", "check", "runs/_t_nogap.md"])
    d = json.loads(out)
    chk("没有缺口词也放行", d.get("ok") is True, str((d.get("issues") or [""])[0])[:50])
    chk("但会提示一句", any("缺什么" in w for w in (d.get("warnings") or [])),
        str(d.get("warnings"))[:60])
    chk("这条仍算有效", d.get("items_valid") == 1, str(d.get("items_valid")))
    _t11.unlink()

    # ═══════════════ 契约器官（bin/contract.py） ═══════════════
    # ★ 这一组验的不是"功能有没有"，是**判据能不能被偷偷改掉**。
    #   Anthropic 观察到的失败模式是：快跑完时把"完成"的标准调低。
    #   ⇒ 所以这里刻意用"改文件"去攻击它，而不是客客气气地调 API。

    _TC = ROOT / "runs" / "_t_contract"
    if _TC.exists():
        shutil.rmtree(_TC)

    group("=== d44 没锁的契约不算契约 ===")
    rc, out, _ = run(["bin/contract.py", "new", "--dir", str(_TC),
                      "--task", "验收用", "--done", "永远成立::test 2 -gt 1::rc=0"])
    chk("new 能起草", rc == 0, out[:60])
    chk("写的是 done.json", (_TC / "done.json").exists())
    rc, out, _ = run(["bin/contract.py", "verify", "--dir", str(_TC)])
    chk("没锁 ⇒ 退出码 2", rc == 2, str(rc))
    chk("并说清为什么", "没锁过" in out, out[:60])

    group("=== d45 锁上之后才可信 ===")
    rc, out, _ = run(["bin/contract.py", "lock", "--dir", str(_TC)])
    chk("lock rc=0", rc == 0, out[:60])
    chk("落了 done.lock", (_TC / "done.lock").exists())
    rc, out, _ = run(["bin/contract.py", "verify", "--dir", str(_TC)])
    chk("verify 绿", rc == 0, out[:60])

    group("=== d46 悄悄放宽标准必须被抓到 ===")
    _cp = _TC / "done.json"
    _o = json.loads(_cp.read_text(encoding="utf-8"))
    _o["done"][0]["pass"] = "随便红绿都行"          # ← 这就是"把标准调低"
    _cp.write_text(json.dumps(_o, ensure_ascii=False, indent=2), encoding="utf-8")
    rc, out, _ = run(["bin/contract.py", "verify", "--dir", str(_TC)])
    chk("改了没 amend ⇒ 2", rc == 2, str(rc))
    chk("说清是「被改过」", "被改过" in out, out[:60])
    chk("给出两条出路（amend / 别用）", "amend" in out and "不可信" in out, out[:80])

    group("=== d47 重新 lock 蒙不过去 ===")
    rc, out, _ = run(["bin/contract.py", "lock", "--dir", str(_TC)])
    chk("重锁 ⇒ 2", rc == 2, str(rc))
    chk("点名「蒙过去」", "蒙过去" in out or "不许" in out, out[:60])

    group("=== d48 改契约只能走 amend，且要理由 ===")
    rc, out, _ = run(["bin/contract.py", "amend", "--dir", str(_TC)])
    chk("没理由 ⇒ 4", rc == 4, str(rc))
    chk("理由不是可选项这点说清", "必须给" in out, out[:60])
    rc, out, _ = run(["bin/contract.py", "amend", "--dir", str(_TC),
                      "--reason", "验收：把 pass 改成更宽的写法"])
    chk("有理由 ⇒ 0", rc == 0, str(rc))
    _log = (_TC / "done.log")
    chk("done.log 落了痕", _log.exists() and "验收：把 pass" in _log.read_text(encoding="utf-8"))
    chk("痕里记了 from/to 两个哈希",
        '"from"' in _log.read_text(encoding="utf-8") and '"to"' in _log.read_text(encoding="utf-8"))
    rc, out, _ = run(["bin/contract.py", "verify", "--dir", str(_TC)])
    chk("amend 之后又绿了", rc == 0, out[:60])

    group("=== d49 run 只报 rc，不假装判过 ===")
    rc, out, _ = run(["bin/contract.py", "run", "--dir", str(_TC)])
    chk("全绿 ⇒ 0", rc == 0, out[-100:])
    chk("报出 rc=0", "rc=0" in out, out[-100:])
    # ★ 这条是本组的核心：一旦它打印 PASS，就等于替人做了判断
    #   第一次写时用的是 `"PASS" not in out.upper()`，结果被提醒文案里的"pass"绊倒 ——
    #   又一次"拿词当结构"。现在两头都收紧：文案不说那个词，检查也不留空子。
    chk("不打印 PASS / FAIL", "PASS" not in out.upper() and "FAIL" not in out.upper(),
        out[-120:])
    chk("明确说「不替你判」", "不替你判" in out, out[-120:])

    group("=== d50 有红的必须报 3，且指出是哪条 ===")
    _o = json.loads(_cp.read_text(encoding="utf-8"))
    _o["done"].append({"id": "r9", "claim": "故意红", "check": "test 1 -eq 2", "pass": "不可能通过"})
    _cp.write_text(json.dumps(_o, ensure_ascii=False, indent=2), encoding="utf-8")
    run(["bin/contract.py", "amend", "--dir", str(_TC), "--reason", "验收：加一条必红的"])
    rc, out, _ = run(["bin/contract.py", "run", "--dir", str(_TC)])
    chk("有一条 rc≠0 ⇒ 3", rc == 3, str(rc))
    chk("指出是哪一条", "r9" in out and "故意红" in out, out[-160:])
    chk("把判据原话摆出来", "不可能通过" in out, out[-160:])

    group("=== d51 锁认内容，不认格式 ===")
    # ★ 语义哈希的意义：人用编辑器打开保存一次（LF→CRLF、缩进变化）不该报红，
    #   红几次人就不看了。但改一个字必须红 —— d46 已经验过。
    _o = json.loads(_cp.read_text(encoding="utf-8"))
    _cp.write_text(json.dumps(_o, ensure_ascii=False, indent=4), encoding="utf-8")
    rc, out, _ = run(["bin/contract.py", "verify", "--dir", str(_TC)])
    chk("只重排版 ⇒ 仍绿，不误报", rc == 0, out[:80])

    shutil.rmtree(_TC, ignore_errors=True)

    # ═══════════════ 手脚：镜像切换（bin/swap.py）+ 工具分档 ═══════════════

    ctx["reg"] = reg
