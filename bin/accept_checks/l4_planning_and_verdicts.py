#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Acceptance checks: Planner priority ordering, autonomous pause, L4 execution, L2 direction, criteria checkup, and verdicts (d186-d190)."""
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

MODULE_NAME = 'l4_planning_and_verdicts'
CONTINUES_GROUP = ''
GROUPS: tuple[str, ...] = (
    '=== d186 纪要里「这一轮先做哪几条」——规划者只说先后，不加活 ===',
    '=== d187 自主暂停换真判据 + 第四档跑到底 ===',
    '=== d188 L2 不给契约：一句话方向，人当场判断 ===',
    '=== d189 判据体检 + 三问：让人锁的那一眼有东西可看 ===',
    '=== d190 人的裁定落盘 + 跨 job 的教训 + 委托记录不再只增不减 ===',
)


def run_checks(ctx: dict[str, Any] | None = None) -> None:
    if ctx is None:
        ctx = {}
    ensure_repo_on_syspath()
    import os
    group("=== d186 纪要里「这一轮先做哪几条」——规划者只说先后，不加活 ===")
    # 2026-10-28。上一轮定的分工是：拟路线的、落地的、按备份差异判断落地的。
    # 纪要原来只回答"这一轮该谁干"，而**"先做哪几条"没人回答** ——
    # 于是执行者面对 5 条没过的判据，只能自己挑顺序：挑宽的（好过的先过）
    # 还是挑窄的（难过的往后拖），全靠它当天心情。
    # 这件事规则推不出来（谁是谁的前提、谁的报错最具体，得看内容），
    # 所以要问规划者。但它一旦能开口，就多了一个"给自己派活"的入口 ——
    # 这一组验的就是那个入口被钉住了。

    # ── ① 契约要能给出一份**逐条**结果（不给就回到「从人看的输出里抠」）──
    try:
        _res_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib, subprocess
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
from loop import verify as V

T = pathlib.Path(tempfile.mkdtemp())
c = T / "c"; c.mkdir()
(c / "done.json").write_text(json.dumps({"done": [
    {"claim": "a", "check": "true", "pass": "0"},
    {"claim": "b", "check": "false", "pass": "0"}]}, ensure_ascii=False), encoding="utf-8")
subprocess.run([sys.executable, "bin/contract.py", "lock", "--dir", str(c)],
               capture_output=True)
r = V.verify_by_contract(c, T)
it = (r.get("contract") or {}).get("items")
print("FAILOK", r["ok"], "N", len(it or []))
print("RCS", [x["rc"] for x in (it or [])])
print("OKS", [x["ok"] for x in (it or [])])
print("CLAIMS", [x["claim"] for x in (it or [])])
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ro = (_res_out.stdout or b"").decode("utf-8", "replace")
        _re = (_res_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_res:
        _res_out, _ro, _re = None, "", "%s: %s" % (type(_e_res).__name__, "")

    chk("★★★ 契约没过时，也要带回**逐条**结果（哪条 rc 几、哪条过了）——"
        "纪要靠它才知道「还剩哪几条没过」；只给一段 reason 文本，"
        "上游只能去抠人看的输出，改一次措辞就静默失效",
        "FAILOK False N 2" in _ro and "RCS [0, 1]" in _ro
        and "OKS [True, False]" in _ro, (_re or _ro)[-300:])

    _py_src = (ROOT / "loop" / "verify.py").read_text(encoding="utf-8")
    _c_src = (ROOT / "bin" / "contract.py").read_text(encoding="utf-8")
    chk("★★★ 机读结果要**单独一个开关**（`--result`）：不给就一字不变 ——"
        "改人看的 stdout 格式，等于把「人读的」和「机器读的」绑在一起，"
        "下次谁调一下措辞就把解析打碎了",
        '"--result", default=""' in _c_src and 'getattr(a, "result", "")' in _c_src
        and '"--result", _tmp' in _py_src, "机读出口没做成开关")
    chk("★★ 写机读结果**失败也不能改结论** —— 这是附带产物，"
        "磁盘只读不该把「判据全过」变成一次失败",
        "不影响上面的结论" in _c_src, "写失败会带崩结论")
    chk("★★★ 「没拿到逐条」和「契约 0 条」必须分得开：前者是 None，后者才是空列表 ——"
        "混成一样，上游会把「没拿到」读成「全过了」",
        '"items": (per or None)' in _py_src, "两种情形还是长得一样")

    # ── ② 编号过滤：这条是防加活的边界，不是"宽容地清理输入" ──
    try:
        _pk_out = subprocess.run([sys.executable, "-c", r"""
import sys
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J
P = J._pick_focus
print("P1", P({"focus": [3, 2]}, [2, 3, 4])[0])
print("P2", P({"focus": [1, 3, 9, "x", 3]}, [2, 3]))
print("P3", P({"focus": 3}, [2, 3])[0])
print("P4", P({"focus": ["4"]}, [2, 3, 4])[0])
print("P5", P({"focus": [1, 9]}, [2, 3])[0])
print("P6", P(None, [2, 3])[0])
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _po = (_pk_out.stdout or b"").decode("utf-8", "replace")
        _pe = (_pk_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_pk:
        _pk_out, _po, _pe = None, "", "%s: %s" % (type(_e_pk).__name__, "")

    chk("★★★ 规划者挑到**已经过了的**、**不存在的**编号，一律丢掉并记下来 ——"
        "挑一条已经过的意思是「我想再干一遍」，挑一条不存在的是「我想加个新目标」，"
        "两种都超出了「说先后」这件事",
        "P1 [2, 3]" in _po and "P4 [4]" in _po, (_pe or _po)[-300:])
    chk("★★★ 混进来的非法编号要被记下（不能悄悄丢掉）——"
        "悄悄丢掉，人就永远看不见「它想加活」这个信号",
        "([3], [1, 9, 'x'])" in _po, (_pe or _po)[-300:])
    chk("★★★ 一条都挑不出时返回空，由上游兜底 —— 而不是硬塞一个默认值",
        "P5 []" in _po and "P6 []" in _po, (_pe or _po)[-300:])

    # ── ③ 什么时候可以问、什么时候不许问 ──
    try:
        _fc_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J

def mk(ok_list, total=4):
    tmp = pathlib.Path(tempfile.mkdtemp())
    J.JOBS = tmp / "jobs"
    t = tmp / "t.md"; t.write_text("做点事\n", encoding="utf-8")
    J.main(["new", "--task", str(t), "--cwd", str(tmp), "--rounds", "4"])
    d = max(J.JOBS.iterdir())
    cd = d / "contract"; cd.mkdir(parents=True, exist_ok=True)
    (cd / "done.json").write_text(json.dumps({"intent": "i", "done": [
        {"claim": "c%d" % i, "check": "true", "pass": "0"}
        for i in range(1, total + 1)]}, ensure_ascii=False), encoding="utf-8")
    if ok_list is None:
        return d
    r1 = d / "r1"; r1.mkdir()
    (r1 / "session.json").write_text(json.dumps({
        "status": "success", "turns": 3, "round": 1,
        "verify": {"ok": all(ok_list), "reason": "x", "contract": {
            "total": total,
            "items": [{"n": i + 1, "id": "r%d" % (i + 1),
                       "rc": 0 if v else 3, "ok": v, "claim": "c%d" % (i + 1)}
                      for i, v in enumerate(ok_list)]}}}), encoding="utf-8")
    return d

# 拿不到逐条 -> 保守当「全都没过」，不能当「没有没过的」
d = mk(None)
r1 = d / "r1"; r1.mkdir()
(r1 / "session.json").write_text(json.dumps({
    "status": "success", "turns": 3, "round": 1,
    "verify": {"ok": False, "reason": "没过"}}), encoding="utf-8")
m, _ = J._memo(d, 2)
print("NOITEMS", J._open_ids(d, m["before"]))

# 只剩 1 条 -> 不问规划者（用 l4：只有这一档会真的去问）
d = mk([True, True, True, False])
m, _ = J._memo(d, 2)
f = J._focus(d, 2, {"crew": "l4"}, m)
print("ONE", f["by"], f["ids"], "没得挑" in f["note"])

# l1 档 -> 兜底，并且**明说是程序给的**
d = mk([True, True, False, False])
m, _ = J._memo(d, 2)
f = J._focus(d, 2, {"crew": "l1"}, m)
print("L1", f["by"], f["ids"], "不靠契约排顺序" in f["note"])

# 该人看的时候 -> 一条都不派（越界还接着干是最坏的）
d = mk([True, True, True, True])
m, _ = J._memo(d, 2)
print("HUMANROLE", m["next_role"])
f = J._focus(d, 2, {"crew": "l2"}, m)
print("HUMAN", f["by"], f["ids"], "挑活" in f["note"])

d = mk([True, False, False, False])
m, _ = J._memo(d, 2)
m["next_role"], m["next_why"] = "human", "它改了范围外的 1 个文件（x.py）"
f = J._focus(d, 2, {"crew": "l2"}, m)
print("OOB", f["by"], f["ids"], "范围外" in f["note"])
"""], cwd=str(ROOT), capture_output=True, timeout=300,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _fo = (_fc_out.stdout or b"").decode("utf-8", "replace")
        _fe = (_fc_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_fc:
        _fc_out, _fo, _fe = None, "", "%s: %s" % (type(_e_fc).__name__, "")

    chk("★★★ 拿不到逐条结果时，要**保守当成「全都没过」** —— 返回空会被读成"
        "「没有没过的」，于是一轮真正的活被变成「看起来做完了」",
        "NOITEMS [1, 2, 3, 4]" in _fo, (_fe or _fo)[-400:])
    chk("★★ 只剩一条没过时**不问规划者**（没得挑）+ 如实写明「没得挑」",
        "ONE fallback [4] True" in _fo, (_fe or _fo)[-300:])
    # ★ 2026-10-28 改口径：l2 不再走 _focus（人在场、不给契约），所以这条改用 l4 验
    chk("★★★ l1 档没规划者就**明说是程序给的顺序** ——"
        "假装它说过话，人以后翻纪要会以为顺序是有人想过的",
        "L1 fallback [3, 4] True" in _fo, (_fe or _fo)[-300:])
    # ★ 2026-10-28：提示语从「这一档没有规划者」改成「这一档不靠契约排顺序」——
    #   因为 l2 现在也不算"没有规划者"（它有，只是不给判据），旧说法会误伤 l2
    chk("★★★ 该人看的时候**一条都不派**（越界了还接着挑活是最坏的一种）",
        "HUMANROLE human" in _fo and "HUMAN none [] True" in _fo
        and "OOB none [] True" in _fo, (_fe or _fo)[-400:])

    # ── ④ 写进任务书的那一节：别说成"其余判据可以不看" ──
    try:
        _rf_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J
tmp = pathlib.Path(tempfile.mkdtemp())
J.JOBS = tmp / "jobs"
t = tmp / "t.md"; t.write_text("做点事\n", encoding="utf-8")
J.main(["new", "--task", str(t), "--cwd", str(tmp)])
d = max(J.JOBS.iterdir())
cd = d / "contract"; cd.mkdir(parents=True, exist_ok=True)
(cd / "done.json").write_text(json.dumps({"intent": "i", "done": [
    {"claim": "能 import add", "check": "true", "pass": "0"},
    {"claim": "add(2,3)==5", "check": "true", "pass": "0"},
    {"claim": "负数也算对", "check": "true", "pass": "0"}]},
    ensure_ascii=False), encoding="utf-8")
s = J._render_focus({"by": "planner", "ids": [2], "why": "第 3 条依赖第 2 条"}, d)
print("HASNUM", "第 2 条" in s and "[2]" in s)
print("HASWHY", "第 3 条依赖第 2 条" in s)
print("HASGUARD", "不是「其余判据可以不看」" in s)
print("HASTOTAL", "契约 3 条全过才算过" in s)
print("EMPTYNONE", repr(J._render_focus({"by": "none", "ids": []}, d)))
print("FALLBACK", "程序兜底给的" in J._render_focus(
    {"by": "fallback", "ids": [1], "note": "这一档没有规划者"}, d))
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _rfo = (_rf_out.stdout or b"").decode("utf-8", "replace")
        _rfe = (_rf_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_rf:
        _rf_out, _rfo, _rfe = None, "", "%s: %s" % (type(_e_rf).__name__, "")

    chk("★★ 写进任务书的那一节要有编号、要能对回契约里的原话",
        "HASNUM True" in _rfo and "HASWHY True" in _rfo, (_rfe or _rfo)[-300:])
    chk("★★★ 末尾必须写明**「这是先后，不是其余判据可以不看」** ——"
        "少了这句，执行者会把「聚焦两条」读成「这一轮只看两条」，"
        "而「看起来做完了」最常见就是从这儿来的",
        "HASGUARD True" in _rfo and "HASTOTAL True" in _rfo, (_rfe or _rfo)[-300:])
    chk("★★★ 没派活时**一个字都不写**（不写「本轮无聚焦」这种占位）——"
        "占位会让人以为这一节本该有内容",
        "EMPTYNONE ''" in _rfo, (_rfe or _rfo)[-300:])
    chk("★★ 程序兜底时要标出「是程序给的」，别让读者以为是规划者的判断",
        "FALLBACK True" in _rfo, (_rfe or _rfo)[-300:])

    # ── ⑤ 给规划者的那句话：三条硬约束必须在提示词里 ──
    _plsrc = (ROOT / "bin" / "plan.py").read_text(encoding="utf-8")
    chk("★★★ 提示词里要**逐条列出它不能做什么**（不能新增目标 / 不能说怎么做 / "
        "不能因为挑不出就说推倒重来）—— 只写「请只给顺序」是请求，不是边界",
        "不能新增目标" in _plsrc and "不能说怎么做" in _plsrc
        and "推倒重来" in _plsrc, "约束没写进提示词")
    chk("★★★ 「挑不出来就一起吃」要**明确允许** —— 不许它说「那就一起做」，"
        "它会为了凑出一个顺序而编一个依赖关系",
        "一起做" in _plsrc and "也是诚实的回答" in _plsrc, "没给它退路")
    chk("★★ 它只能看见「还能动的」编号，看不见全契约的挑选空间 ——"
        "给了全量，它就有理由去讨论已经过了的那几条",
        '"还能动的" in _plsrc' or "还能动的" in _plsrc, "提示词没锁挑选范围")
    chk("★★★ `--focus` 是**同一个入口的第二种活**，不是第二个脚本 ——"
        "角色多了以后，一个角色一个入口，才不会出现「哪个才是真规划者」",
        'add_argument("--focus"' in _plsrc and "cmd_focus" in _plsrc
        and "bin" in _plsrc, "又多了一个入口")
    chk("★★ --dry 不许调模型（只打印提示词）—— 「只读」说了就要做到",
        "if a.dry:" in _plsrc and "print(SYS_FOCUS)" in _plsrc, "dry 会真调模型")


    group("=== d187 自主暂停换真判据 + 第四档跑到底 ===")
    # 2026-10-28。两件事一起做，因为它们互相依赖：
    #   自主暂停是"什么时候停"的判断，第四档是"谁来判断停"——人不在的时候，
    #   只剩程序自己。而程序如果还在看"动作量变没变"，那第四档就是**无人看着跑错方向**：
    #   它完全可以每轮改三个文件、动作量天天变，而判据一条都没过。

    # ── ① 通过数：三态，不能压成两态 ──
    try:
        _pn_out = subprocess.run([sys.executable, "-c", r"""
import sys
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J

def r(items):
    return {"contract": {} if items is None else
            {"contract": {"total": len(items),
                          "items": [{"n": i + 1, "ok": v} for i, v in enumerate(items)]}}}

print("NONE", J._passed_n(r(None)))
print("ZERO", J._passed_n(r([False, False, False])))
print("SOME", J._passed_n(r([True, False, True])))
print("EMPTY", J._passed_n({"contract": {"contract": {"total": 0, "items": []}}}))
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _pno = (_pn_out.stdout or b"").decode("utf-8", "replace")
        _pne = (_pn_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_pn:
        _pn_out, _pno, _pne = None, "", "%s: %s" % (type(_e_pn).__name__, "")

    chk("★★★ 没拿到逐条结果时返回 **None**，不是 0 ——"
        "返回 0 会把「没验出来」变成「一条都没过」，两者的处置完全相反："
        "前者去查判据为什么没跑，后者接着改代码。搞反了就是朝错的方向再跑十轮",
        "NONE None" in _pno and "ZERO (0, 3)" in _pno, (_pne or _pno)[-300:])
    chk("★★★ 空契约（0 条）要能跟「有 3 条但全没过」分开 ——"
        "空契约也是「0 条全过」，那正是「一个空契约冒充满分」",
        "EMPTY (0, 0)" in _pno and "SOME (2, 3)" in _pno, (_pne or _pno)[-300:])

    # ── ② 自主暂停：真判据 ──
    try:
        _sr_out = subprocess.run([sys.executable, "-c", r"""
import sys
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J

def row(n, items, verdict="", oob=None):
    return {"n": n, "turns": 3 + n, "actions": 5 + n,
            "contract": {} if items is None else
            {"ok": all(items), "reason": "x",
             "contract": {"total": len(items),
                          "items": [{"n": i + 1, "ok": v} for i, v in enumerate(items)]}},
            "verdict": verdict, "scope_violation": oob or []}

JOB = {"max_rounds": 200, "flat_rounds": 2, "crew": "l4"}
print("STUCK", bool(J._stop_reason(JOB, [row(1, [0, 0, 0]), row(2, [0, 0, 0])])))
print("MOVE", repr(J._stop_reason(JOB, [row(1, [0, 0, 0]), row(2, [1, 0, 0])])))
print("UP", repr(J._stop_reason(JOB, [row(1, [1, 0, 0]), row(2, [1, 1, 0])])))
print("BACK", bool(J._stop_reason(JOB, [row(1, [1, 1, 0]), row(2, [1, 0, 0]),
                                        row(3, [1, 0, 0])])))
# 动作量每轮都在变，但判据一条没过 —— 占位判据会漏掉这种
print("BUSY", bool(J._stop_reason(JOB, [row(1, [0, 0, 0]), row(2, [0, 0, 0])])))
print("TOP", "这不是再跑一轮能解决" in
      J._stop_reason(JOB, [row(1, [1, 1]), row(2, [1, 1], "看起来没过")]))
print("AMEND", repr(J._stop_reason(JOB, [row(1, [1, 0, 0]), row(2, [1, 0])])))
print("OFF", repr(J._stop_reason({"max_rounds": 200, "flat_rounds": 0},
                                 [row(1, [0, 0, 0]), row(2, [0, 0, 0])])))
# 不知道就不能说"卡住"
print("UNKNOWN", repr(J._stop_reason(JOB, [row(1, None), row(2, None)])))
print("NOTICE", bool(J._stall_notice(JOB, [row(1, None), row(2, None)])))
print("NONOTICE", repr(J._stall_notice(JOB, [row(1, [0, 0, 0]), row(2, [0, 0, 0])])))
print("OOBFIRST", J._stop_reason(JOB, [row(1, [0, 0, 0]), row(2, [0, 0, 0], oob=["x.py"])])[:6])
# L4 实测回归：局部工作被测试者认可，不等于总契约完成。
print("L4_EARLY", repr(J._stop_reason(JOB, [row(1, [1, 0, 0], "看起来过")])))
print("L4_DONE", repr(J._stop_reason(JOB, [row(1, [1, 1, 1], "看起来过")])))
print("L1_REVIEW", repr(J._stop_reason({"max_rounds": 200, "flat_rounds": 2, "crew": "l1"},
                                      [row(1, [1, 0], "看起来过")])))
print("L4_CANT_DONE", repr(J._stop_reason(JOB, [row(1, [1, 1, 1], "判不了（它没给机器可读的判断）")])))
print("L4_NONE_DONE", repr(J._stop_reason(JOB, [row(1, [1, 1, 1], "")])))
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _sro = (_sr_out.stdout or b"").decode("utf-8", "replace")
        _sre = (_sr_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_sr:
        _sr_out, _sro, _sre = None, "", "%s: %s" % (type(_e_sr).__name__, "")

    chk("★★★ 判据从「动作量没变」换成**契约通过数没超过历史最好** ——"
        "动作量根本不是进展：它完全可以每轮改三个文件、动作量天天变，而判据一条没过",
        "STUCK True" in _sro and "MOVE ''" in _sro and "UP ''" in _sro, (_sre or _sro)[-400:])
    chk("★★★ 判定用**历史最好**，不是「跟上轮比」 ——"
        "从 2/3 掉到 1/3、再连着两轮 1/3，那是真卡住了，不是「有变化所以还好」",
        "BACK True" in _sro, (_sre or _sro)[-400:])
    chk("★★★ 已经全过却还在跑，要说成**「这不是再跑一轮能解决的」**，"
        "不能说成「没超过历史最好」—— 后者会把人送去查「为什么过不了」，而它早就全过了",
        "TOP True" in _sro, (_sre or _sro)[-400:])
    chk("★★★ 契约被人 amend 过（条数变了）就**不比**通过数 ——"
        "拿 3/5 去比 4/6，得出的「没进展」是假的",
        "AMEND ''" in _sro, (_sre or _sro)[-400:])
    chk("★★ `flat_rounds = 0` 时不做自主暂停（人可以选择一直跑到轮数用尽）",
        "OFF ''" in _sro, (_sre or _sro)[-300:])
    chk("★★★ 「不知道」不能当成「卡住」：拿不到逐条结果时**不停** ——"
        "停错了比不停更贵，人会以为该查代码，其实该查判据为什么没跑",
        "UNKNOWN ''" in _sro and "NOTICE True" in _sro, (_sre or _sro)[-400:])
    chk("★★★ 但「不知道」也不能就这么看不见：要单独报一条**提醒**（进 notice，不进 stop）——"
        "连续两轮没验出结果，是最需要人知道的状态之一",
        "NOTICE True" in _sro and "NONOTICE ''" in _sro, (_sre or _sro)[-400:])
    chk("★★ 越界仍然排在最前（不能被「没进展」之类的理由盖掉）",
        "OOBFIRST **越界" in _sro, (_sre or _sro)[-300:])
    chk("★★★ L4 只有「总契约全过 + 测试者认可」才能因成功停止 —— "
        "2026-11-01 实测契约 3/12 时测试者说「看起来过」就停，把本轮局部评价误当整体完成",
        "L4_EARLY ''" in _sro and "L4_DONE '测试者说" in _sro
        and "L1_REVIEW '测试者说" in _sro, (_sre or _sro)[-500:])
    chk("★★★ L4 契约已全过、测试者却说「判不了」或没给判断时，必须停下来交给人 —— "
        "2026-11-01 实测：12/12 全过后又白开一轮，因为「该人看」只影响派活、没有触发停止",
        "L4_CANT_DONE '契约全过，但测试者说" in _sro and "L4_NONE_DONE '契约全过，但测试者没给判断" in _sro,
        (_sre or _sro)[-500:])

    _jsrc6 = (ROOT / "bin" / "job.py").read_text(encoding="utf-8")
    chk("★★★ 老的占位判据要**真的删掉**，不能只是加了新的在旁边 ——"
        "两套判据同时存在，以后谁都说不清是按哪条停的",
        "动作量没变" not in _jsrc6 and '"flat_rounds") and len(rows) >= flat' not in _jsrc6,
        "占位判据还在")

    # ── ③ 第四档：跑到底 ──
    try:
        _lp_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib, argparse
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J

def mkjob(crew="l4", rounds=10, flat=2):
    tmp = pathlib.Path(tempfile.mkdtemp())
    J.JOBS = tmp / "jobs"
    t = tmp / "t.md"; t.write_text("做点事\n", encoding="utf-8")
    J.main(["new", "--task", str(t), "--cwd", str(tmp), "--crew", crew,
            "--rounds", str(rounds), "--flat", str(flat)])
    d = max(J.JOBS.iterdir())
    cd = d / "contract"; cd.mkdir(parents=True, exist_ok=True)
    (cd / "done.json").write_text(json.dumps({"intent": "i", "done": [
        {"claim": "c%d" % i, "check": "true", "pass": "0"} for i in range(1, 4)]},
        ensure_ascii=False), encoding="utf-8")
    return d

def put(d, items, verdict=""):
    n = J._next_n(d)
    r = d / ("r%d" % n); r.mkdir()
    (r / "session.json").write_text(json.dumps({
        "status": "success", "turns": 2, "round": n,
        "verify": {"ok": all(items), "reason": "x", "contract": {
            "total": len(items),
            "items": [{"n": i + 1, "ok": v, "rc": 0 if v else 3, "claim": "c%d" % (i + 1)}
                      for i, v in enumerate(items)]}},
        "benni": {"verdict": verdict}}), encoding="utf-8")

# 一直没推进 -> 应当跑 2 轮就停（第 3 轮之前）
d = mkjob()
calls = []
def fr(a):
    calls.append(1); put(d, [False, False, False]); return 0
J.cmd_run = fr
rc = J.cmd_loop(argparse.Namespace(job=str(d), dry=False, once=False, _single=False))
print("STOPCALLS", len(calls), "rc", rc)

# 单轮 rc!=0 -> 立刻停
d = mkjob()
c2 = []
def fr2(a):
    c2.append(1); put(d, [False, False, False]); return 4
J.cmd_run = fr2
J.cmd_loop(argparse.Namespace(job=str(d), dry=False, once=False, _single=False))
print("RCCALLS", len(c2))

# 有推进就该接着跑（跑到轮数用尽）
d = mkjob(rounds=3)
c3 = []
seq = [[False, False, False], [True, False, False], [True, True, False], [True, True, True]]
def fr3(a):
    c3.append(1)
    if seq: put(d, seq.pop(0))
    return 0
J.cmd_run = fr3
J.cmd_loop(argparse.Namespace(job=str(d), dry=False, once=False, _single=False))
print("PROGCALLS", len(c3))
"""], cwd=str(ROOT), capture_output=True, timeout=300,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _lpo = (_lp_out.stdout or b"").decode("utf-8", "replace")
        _lpe = (_lp_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_lp:
        _lp_out, _lpo, _lpe = None, "", "%s: %s" % (type(_e_lp).__name__, "")

    chk("★★★ 第四档跑到底：一直没推进就**在第 N 轮之前停**（不是跑满上限才回头算账）——"
        "跑满 200 轮才明白它卡住了，那是几百块和几小时",
        "STOPCALLS 2" in _lpo, (_lpe or _lpo)[-400:])
    chk("★★★ 单轮 rc≠0 **立刻停**，不许重试 ——"
        "失败原因通常是额度/凭据，重试解决不了，只烧钱；200 轮会变成 400 次调用",
        "RCCALLS 1" in _lpo, (_lpe or _lpo)[-300:])
    chk("★★★ 有推进就接着跑，跑到上限为止 —— 停了但不能停早了",
        "PROGCALLS 3" in _lpo, (_lpe or _lpo)[-400:])

    # ── ④ 档位决定行为：l4 的 run 自动转 loop，--once 是单步的口子 ──
    try:
        _dv_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J
tmp = pathlib.Path(tempfile.mkdtemp()); J.JOBS = tmp / "jobs"
t = tmp / "t.md"; t.write_text("做点事\n", encoding="utf-8")
J.main(["new", "--task", str(t), "--cwd", str(tmp), "--crew", "l4"])
d = max(J.JOBS.iterdir())
# ★ 2026-10-28：l4 在**转发给 loop 之前**先查契约（没锁就拦），
#   所以这里要给它一份锁定的契约，否则测不到"转发"这件事本身。
cd = d / "contract"; cd.mkdir(parents=True, exist_ok=True)
(cd / "done.json").write_text(json.dumps({"intent": "i", "done": [
    {"claim": "c1", "check": "true", "pass": "0"}]}, ensure_ascii=False), encoding="utf-8")
import subprocess as _sp
_sp.run([sys.executable, "bin/contract.py", "lock", "--dir", str(cd)],
        capture_output=True)
import io, contextlib
def cap(*argv):
    b = io.StringIO()
    with contextlib.redirect_stdout(b):
        J.main(list(argv))
    return b.getvalue()
o1 = cap("run", "--job", str(d), "--dry")
print("L4DRY", "第四档" in o1)
o2 = cap("run", "--job", str(d), "--once", "--dry")
print("ONCEDRY", "第四档" not in o2)
o3 = cap("loop", "--job", str(d), "--dry")
print("LOOPDRY", "第四档" in o3)
print("NODIR", not (d / "r1").exists())
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _dvo = (_dv_out.stdout or b"").decode("utf-8", "replace")
        _dve = (_dv_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_dv:
        _dv_out, _dvo, _dve = None, "", "%s: %s" % (type(_e_dv).__name__, "")

    chk("★★★ 第四档是**档位决定行为**：l4 时 `run` 自动转成「跑到底」——"
        "否则 l4 要用另一个脚本，人就得记住「这一档的入口不一样」",
        "L4DRY True" in _dvo, (_dve or _dvo)[-300:])
    chk("★★★ `--once` 是单步的口子（l4 也只跑一轮）——"
        "没有它，出问题时就只能靠改 job.json 降档来调试",
        "ONCEDRY True" in _dvo, (_dve or _dvo)[-300:])
    chk("★★ `job loop` 单独也能用（不依赖档位）",
        "LOOPDRY True" in _dvo, (_dve or _dvo)[-300:])
    chk("★★★ dry 时**不许循环**：只打一轮就退 ——"
        "dry 跑 200 遍打印 200 次既没意义，还会让人以为「它跑过了」",
        "NODIR True" in _dvo, (_dve or _dvo)[-300:])
    chk("★★ `--dry` 全程不落目录（只读就是只读）", "NODIR True" in _dvo, (_dve or _dvo)[-200:])

    # ── ⑤ 人看的那张表要看得出"通过数" ──
    chk("★★★ 自主暂停的判据是**通过数**，那这个数就必须在人看的那张表上 ——"
        "判据藏在代码里、人看不见，等于没有",
        '"契约", "测试者判断"' in _jsrc6 and 'ct = ("%d/%d" % pn) if pn else "没验"' in _jsrc6,
        "status 表里没有契约列")
    chk("★★★ 「没跑到」和「跑了 0/3」在表上要长得不一样（`没验` vs `0/3`）",
        'if pn else "没验"' in _jsrc6, "两种情形还是同一个字")
    chk("★★ 不停但要说的事要有位置（notice）——"
        "「连续两轮没验出结果」既不该当成卡住停下，也不能就这么看不见",
        '"notice": _stall_notice' in _jsrc6, "notice 没进汇总")
    chk("★★★ 第四档刻意不做重试、不问模型「要不要继续」——"
        "把停止权交给一个天然倾向「再试试」的东西，就是无人值守变无人看管",
        "不重试失败的一轮" in _jsrc6 and "不问模型" in _jsrc6, "第四档加了多余的判断")


    group("=== d188 L2 不给契约：一句话方向，人当场判断 ===")
    # 2026-10-28 用户定的口径，改过一次：
    #   **契约是「打断」的替代品。** 人在场时你能在第三轮说"不对，先写测试"，
    #   那就是即时纠偏；人不在场时这句话没人说，才只能提前写死。
    #   所以 L2 给一句话方向（人随时改），L4 给锁死的契约（没人改）。
    # 改之前的状态更坏：L0/L1/L2 不传 --contract 时，run-task 会**每轮自己起草一份**，
    # 于是"每轮换一套标准" —— 3/5 和 3/5 可能根本不是同一组题。

    try:
        _l2_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib, subprocess
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J

def mkjob(crew):
    tmp = pathlib.Path(tempfile.mkdtemp())
    J.JOBS = tmp / "jobs"
    t = tmp / "t.md"; t.write_text("做点事\n", encoding="utf-8")
    J.main(["new", "--task", str(t), "--cwd", str(tmp), "--crew", crew])
    return max(J.JOBS.iterdir())

import io, contextlib
def cap(*argv):
    b = io.StringIO()
    with contextlib.redirect_stdout(b):
        rc = J.main(list(argv))
    return rc, b.getvalue()

for crew in ("l0", "l1", "l2"):
    d = mkjob(crew)
    rc, o = cap("run", "--job", str(d), "--dry")
    print("NC-%s" % crew, "--no-contract" in o, "--contract" in o.replace("--no-contract", ""))

# L2 走的是 plan，不是 focus
d = mkjob("l2")
rc, o = cap("run", "--job", str(d), "--dry")
print("L2PLAN", "会问规划者一句" in o, "先做哪几条" in o)

# L4 没契约 / 没锁 -> 拦
d = mkjob("l4")
rc, o = cap("run", "--job", str(d), "--once")
print("L4NO", rc, not (d / "r1").exists())
cd = d / "contract"; cd.mkdir(parents=True, exist_ok=True)
(cd / "done.json").write_text(json.dumps({"intent": "i", "done": [
    {"claim": "c1", "check": "true", "pass": "0"}]}, ensure_ascii=False), encoding="utf-8")
rc, o = cap("run", "--job", str(d), "--once")
print("L4UNLOCKED", rc)
subprocess.run([sys.executable, "bin/contract.py", "lock", "--dir", str(cd)],
               capture_output=True)
rc, o = cap("run", "--job", str(d), "--once", "--dry")
print("L4LOCKED", rc, "--no-contract" not in o)

# contract 子命令：L2 说"不需要"，L4 说"要"
d = mkjob("l2")
rc, o = cap("contract", "--job", str(d))
print("HELPL2", "不需要" in o)
d = mkjob("l4")
rc, o = cap("contract", "--job", str(d))
print("HELPL4", "要**一份锁死的" in o or "要一份锁死的" in o.replace("**", ""))
"""], cwd=str(ROOT), capture_output=True, timeout=300,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _l2o = (_l2_out.stdout or b"").decode("utf-8", "replace")
        _l2e = (_l2_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_l2:
        _l2_out, _l2o, _l2e = None, "", "%s: %s" % (type(_e_l2).__name__, "")

    chk("★★★ 人在场的三档（L0/L1/L2）一律传 `--no-contract` ——"
        "不传的话 run-task 会**每轮自己起草一份**，于是每轮换一套标准，"
        "而 3/5 和 3/5 可能根本不是同一组题",
        "NC-l0 True False" in _l2o and "NC-l1 True False" in _l2o
        and "NC-l2 True False" in _l2o, (_l2e or _l2o)[-400:])
    chk("★★★ L2 问的是「这一轮干什么」，不是「先做哪几条判据」——"
        "后者要先有一份契约，而 L2 按设计不该有",
        "L2PLAN True False" in _l2o, (_l2e or _l2o)[-400:])
    chk("★★★ 第四档没有锁死的契约就**拦在开跑之前**（rc=2，不留半截轮次）——"
        "无人值守 + 没有能跑的判据 + 只靠轮数刹车，跑起来会很像正常",
        "L4NO 2 True" in _l2o, (_l2e or _l2o)[-400:])
    chk("★★★ 有 done.json 但**没锁**也要拦 ——哈希锁对不上时 contract.py 会直接拒跑，"
        "于是每轮判据都跑不了，那不是「半个保障」，是零个",
        "L4UNLOCKED 2" in _l2o, (_l2e or _l2o)[-400:])
    chk("★★ 锁上之后就能跑，且**不**再加 --no-contract（有契约就用契约）",
        "L4LOCKED 0 True" in _l2o, (_l2e or _l2o)[-400:])
    chk("★★★ `contract` 子命令要按档位说话：L2 明说「不需要」——"
        "对 L2 说「起草一份」会把人推去做多余的事，做完他以为自己得到了保证",
        "HELPL2 True" in _l2o and "HELPL4 True" in _l2o, (_l2e or _l2o)[-400:])

    # ── 一句话方向的三种兜底 + 渲染 ──
    try:
        _pl2_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J
tmp = pathlib.Path(tempfile.mkdtemp())
J.JOBS = tmp / "jobs"
t = tmp / "t.md"; t.write_text("做点事\n", encoding="utf-8")
J.main(["new", "--task", str(t), "--cwd", str(tmp), "--crew", "l2"])
d = max(J.JOBS.iterdir())
m, _ = J._memo(d, 1)

# 该人看的时候不许派活
m2 = dict(m); m2["next_role"] = "human"; m2["next_why"] = "它改了范围外的 1 个文件"
p = J._plan(d, 1, {"crew": "l2", "task": "task.md"}, m2)
print("HUMAN", p["by"], repr(p["plan"]))

# 非 l2 不派活
p = J._plan(d, 1, {"crew": "l1", "task": "task.md"}, m)
print("NOTL2", p["by"])

# 渲染：空的不写
print("EMPTY", repr(J._render_plan({"by": "none", "plan": ""})))

# 渲染：有方向时要带那两句
s = J._render_plan({"by": "planner", "plan": "先把实现写出来", "why": "上一轮一个文件都没变"})
print("HASPLAN", "先把实现写出来" in s)
print("HASWHY", "上一轮一个文件都没变" in s)
print("GUARD", "不是验收标准" in s)
print("KEEPDO", "方向之外该做的事照样要做" in s)

# 兜底：调不通时要说"没说话"，而不是假装有方向
p = J._render_plan({"by": "fallback", "plan": "", "note": "规划者这次没说话"})
print("FALLBACK", "没说话" in p)
"""], cwd=str(ROOT), capture_output=True, timeout=300,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _p2o = (_pl2_out.stdout or b"").decode("utf-8", "replace")
        _p2e = (_pl2_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_p2:
        _pl2_out, _p2o, _p2e = None, "", "%s: %s" % (type(_e_p2).__name__, "")

    chk("★★★ 该人看的时候，L2 的规划者也不许派活（越界了还接着指方向是最坏的）",
        "HUMAN none ''" in _p2o and "NOTL2 none" in _p2o, (_p2e or _p2o)[-300:])
    chk("★★★ 方向之外必须补一句「该做的事照样要做」——少了它，"
        "执行者会把「这一轮先写实现」读成「测试可以不做」",
        "HASPLAN True" in _p2o and "HASWHY True" in _p2o
        and "GUARD True" in _p2o and "KEEPDO True" in _p2o, (_p2e or _p2o)[-400:])
    chk("★★★ 规划者没说话时**明写「没说话」**，不空着 ——"
        "空着会让人以为「这一轮不需要方向」，而实际是它没答上来",
        "FALLBACK True" in _p2o, (_p2e or _p2o)[-300:])
    chk("★★ 没有方向时一个字都不写（不写占位行）", "EMPTY ''" in _p2o, (_p2e or _p2o)[-200:])

    # ── 提示词：不许写判据、不许写步骤清单 ──
    _plsrc2 = (ROOT / "bin" / "plan.py").read_text(encoding="utf-8")
    chk("★★★ 计划的提示词要**明说不许写判据** —— 一旦它开始写验收命令，"
        "就又成了一份契约，只是没锁；而「没锁的契约」比两种都坏",
        "不要写判据、不要写验收命令" in _plsrc2, "没锁住这条")
    chk("★★★ 也不许写步骤清单 —— 清单会变成它自己给自己派的活，"
        "而这一轮该干什么应该是**人**看着改的",
        "不要写步骤清单" in _plsrc2, "没锁住这条")
    chk("★★ 「上一轮成果已经够了就直说不用再动」要明确允许 ——"
        "不给这条退路，它会为了有个交代而编一件事出来做",
        "这一轮不用再动" in _plsrc2, "没给它退路")
    chk("★★★ 同一次调用里既没有 done 数组可以填、也没有编号可选 ——"
        "输出结构上就没有放判据的地方，这比在提示词里求它别写判据可靠",
        '"plan": "一句话：这一轮干什么"' in _plsrc2
        and '{{"focus": [' not in _plsrc2.split("TPL_PLAN")[-1], "结构上还留了口子")

    # ── notice 只对 l4 报（人不在场才知道"没验出来"是故障）──
    chk("★★★ 「最近 N 轮没拿到判据结果」这句只对**第四档**说 ——"
        "L0/L1/L2 人都在场、契约本就可选，在那些档位报这句等于把人送去查一个不存在的东西",
        'if (job.get("crew") or "l1") != "l4":\n        return ""' in _jsrc6, "还在所有档位都报")


    group("=== d189 判据体检 + 三问：让人锁的那一眼有东西可看 ===")
    # 2026-10-28。用户指出：**人的能力差距比人和 AI 的差距都大**，
    # 所以"人锁那一眼是否有效"不可验证 —— 不能把全部重量压在那一眼上。
    # 这两件事都不是"提高人的判断力"，是**把页面上的空白填上**：
    #   体检：哪几条判据清空世界也绿（= 判不了什么）
    #   三问：三个角色各提一句最尖的质疑（各自怕的东西不一样）
    # 注意两者都**不改契约**，只产出给人看的材料 —— 它们一能改，
    # 就等于"出题的人同时宣布题目没问题"。

    try:
        _pj_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib, subprocess
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import contract as C

T = pathlib.Path(tempfile.mkdtemp())
cd = T / "c"; cd.mkdir()
(cd / "done.json").write_text(json.dumps({"intent": "i", "done": [
    {"claim": "恒真的那条", "check": "true", "pass": "0"},
    {"claim": "有依赖的那条", "check": "test -f zzz_nope.py", "pass": "0"}]},
    ensure_ascii=False), encoding="utf-8")

# 没体检过 -> 不假装
print("NOWEAK", C._weak_judges(cd) == [])

r = subprocess.run([sys.executable, "bin/probe_judge.py", "--dir", str(cd), "--json"],
                   capture_output=True, text=True, encoding="utf-8")
(cd / "probe.json").write_text(r.stdout, encoding="utf-8")
data = json.loads(r.stdout)
print("PROBE", data["total"], data["bad"], r.returncode)
print("WEAK", len(C._weak_judges(cd)))

def lock(*extra):
    return subprocess.run([sys.executable, "bin/contract.py", "lock",
                           "--dir", str(cd)] + list(extra),
                          capture_output=True, text=True, encoding="utf-8")
a = lock()
print("LOCK", a.returncode, "判不了什么" in a.stdout)
b = lock("--allow-weak")
print("ALLOW", b.returncode, "弱判据" in b.stdout)
lk = json.loads((cd / "done.lock").read_text(encoding="utf-8"))
print("WEAKN", lk.get("weak"))
"""], cwd=str(ROOT), capture_output=True, timeout=300,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _pjo = (_pj_out.stdout or b"").decode("utf-8", "replace")
        _pje = (_pj_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_pj:
        _pj_out, _pjo, _pje = None, "", "%s: %s" % (type(_e_pj).__name__, "")

    chk("★★★ 没有体检结果时 `_weak_judges` 返回空，**不假装验过** ——"
        "手工写的契约本来就不经过体检这一步，硬说「没问题」比不说更坏",
        "NOWEAK True" in _pjo, (_pje or _pjo)[-300:])
    chk("★★★ 体检要能揪出恒真判据：清空世界还绿的，就是判不了什么的",
        "PROBE 2 1 1" in _pjo and "WEAK 1" in _pjo, (_pje or _pjo)[-400:])
    chk("★★★ 有弱判据时 `lock` **默认拒绝** ——锁 = 批准，批准前该知道哪几条根本判不了；"
        "而 L4 靠它自转几十轮，恒真的判据等于没有靶子、钱照烧",
        "LOCK 2 True" in _pjo, (_pje or _pjo)[-400:])
    chk("★★★ 但可以**知情地接受**（`--allow-weak`），而且这件事要记进锁里 ——"
        "以后有人问「当初为什么锁这份」，能看出他是知情还是不知道",
        "ALLOW 0 True" in _pjo and "WEAKN 1" in _pjo, (_pje or _pjo)[-400:])

    # ── 三问：三个视角、各问一件事、都不许整体重写 ──
    _ccsrc = (ROOT / "bin" / "crosscheck.py").read_text(encoding="utf-8")
    _plsrc3 = (ROOT / "bin" / "plan.py").read_text(encoding="utf-8")
    try:
        _cc_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib, subprocess
sys.path.insert(0, ".")
T = pathlib.Path(tempfile.mkdtemp())
cd = T / "c"; cd.mkdir()
(cd / "done.json").write_text(json.dumps({"intent": "i", "done": [
    {"claim": "c1", "check": "true", "pass": "0"}]}, ensure_ascii=False), encoding="utf-8")
r = subprocess.run([sys.executable, "bin/crosscheck.py",
                    "--contract", str(cd), "--dry"],
                   capture_output=True, text=True, encoding="utf-8")
o = r.stdout
print("RC", r.returncode)
for k in ("[路线]", "[做歪]", "[证明]"):
    print("HAS" + k, k in o)
print("SEP", o.count("=" * 20))
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _cco = (_cc_out.stdout or b"").decode("utf-8", "replace")
        _cce = (_cc_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_cc:
        _cc_out, _cco, _cce = None, "", "%s: %s" % (type(_e_cc).__name__, "")

    chk("★★★ 三问是**三个独立视角**，不是「一次调用演三个角色」 ——"
        "一个模型连演三个人，会把它第一个想法沿用到第二第三个上，"
        "得到的是「一个人的三种口气」",
        "RC 0" in _cco and "HAS[路线] True" in _cco
        and "HAS[做歪] True" in _cco and "HAS[证明] True" in _cco, (_cce or _cco)[-400:])
    chk("★★★ 三个视角怕的东西必须**不一样**（路线怕假设错 / 做歪怕糊过去 / 证明怕作弊拦不住）——"
        "三个问题要是同一个问题换说法，交叉检查就退化成复读",
        '"who": "路线"' in _ccsrc and '"who": "做歪"' in _ccsrc
        and '"who": "证明"' in _ccsrc
        and "假设了什么" in _ccsrc and "做了但不对" in _ccsrc and "拦不住" in _ccsrc,
        "三个视角还不够分")
    chk("★★★ 三问**不改契约**：只产出给人看的材料 ——"
        "它一旦能改，就等于「出题的人同时宣布题目没问题」，那正是要防的",
        '"done.json").write_text' not in _ccsrc.split("def ask_one")[0]
        and "done.lock" not in _ccsrc, "三问在写契约")
    chk("★★★ 每个视角都要被明确禁止**整体重写** / **给实现** ——"
        "「这方案不行，重写吧」指不到具体哪一条，人就改不了；"
        "而给实现等于既出题又判卷",
        "不要说「整体方向不对，重写吧」" in _ccsrc
        and "不要提「应该怎么实现」" in _ccsrc
        and "不要给「应该加一条什么判据」" in _ccsrc, "没锁住越界的话")
    chk("★★★ 三问只在**第四档**跑（三次串行调用）—— 前三档人在场，"
        "三问是替他把同一件事多想一遍，不值那几分钟",
        'cfg.get("crew") or "l1") == "l4"' in _plsrc3
        and "crosscheck.py" in _plsrc3, "三问没按档位开关")
    chk("★★ 有视角没问到时，文件里要留着 **ok=false + reason**，不能留个空串 ——"
        "空串读起来像「这一路没问题」，而实际是没问到",
        '{"who": view["who"], "ok": False' in _ccsrc
        and "别当成「没问题」" in _ccsrc, "失败那一路会被读成没事")

    # ── 锁的时候把三问摆出来，过期的就不摆 ──
    try:
        _lk_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib, subprocess, time
sys.path.insert(0, ".")
T = pathlib.Path(tempfile.mkdtemp()); cd = T / "c"; cd.mkdir()
(cd / "done.json").write_text(json.dumps({"intent": "i", "done": [
    {"claim": "c1", "check": "true", "pass": "0"}]}, ensure_ascii=False), encoding="utf-8")
(cd / "crosscheck.json").write_text(json.dumps({"ok": True, "items": [
    {"who": "路线", "ok": True, "ask": "A 的假设成立吗"},
    {"who": "证明", "ok": False, "reason": "额度用完"}]}, ensure_ascii=False), encoding="utf-8")

def lock():
    return subprocess.run([sys.executable, "bin/contract.py", "lock", "--dir", str(cd)],
                          capture_output=True, text=True, encoding="utf-8")
a = lock()
print("SHOWN", "三问" in a.stdout and "A 的假设成立吗" in a.stdout)
print("MISSED", "这次没问到" in a.stdout)

# 契约改过之后 -> 过期，且**不列内容**
time.sleep(1.1)
p = cd / "done.json"
o = json.loads(p.read_text(encoding="utf-8")); o["note"] = "改过了"
p.write_text(json.dumps(o, ensure_ascii=False), encoding="utf-8")
(p.parent / "done.lock").unlink(missing_ok=True)
b = lock()
print("STALE", "已过期" in b.stdout)
print("HIDDEN", "A 的假设成立吗" not in b.stdout)
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _lko = (_lk_out.stdout or b"").decode("utf-8", "replace")
        _lke = (_lk_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_lk:
        _lk_out, _lko, _lke = None, "", "%s: %s" % (type(_e_lk).__name__, "")

    chk("★★★ 锁的时候要把三问**摆在面前**（这是决策时刻）——"
        "三条质疑收在 json 里等人去翻，等于没做",
        "SHOWN True" in _lko, (_lke or _lko)[-300:])
    chk("★★ 某一路没问到时，锁的时候要**明说没问到**，不能留空 ——"
        "留空读起来像「这一路没问题」",
        "MISSED True" in _lko, (_lke or _lko)[-300:])
    chk("★★★ 契约在体检/三问之后改过，就标**已过期**，而且**不列内容** ——"
        "列出来人一定会读，读了就会拿它判断，而它说的是旧题目",
        "STALE True" in _lko and "HIDDEN True" in _lko, (_lke or _lko)[-400:])

    # ── 「这一轮被指到哪」要能看见（自检时发现的洞）──
    # 纪要里明明写着"这一轮干什么"，但**没有任何地方读它** ——
    # 人想知道"它为什么这么干"，得自己去翻 rN/memo.json。而那正是前端的核心一屏。
    try:
        _ph_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib, io, contextlib
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J
tmp = pathlib.Path(tempfile.mkdtemp()); J.JOBS = tmp / "jobs"
t = tmp / "t.md"; t.write_text("做点事\n", encoding="utf-8")
J.main(["new", "--task", str(t), "--cwd", str(tmp), "--crew", "l2"])
d = max(J.JOBS.iterdir())
r1 = d / "r1"; r1.mkdir()
(r1 / "session.json").write_text(json.dumps({"status": "success", "turns": 6, "round": 1}),
                                encoding="utf-8")
(r1 / "memo.json").write_text(json.dumps({"plan": {"by": "planner",
    "plan": "先把最小可运行的东西落地"}}), encoding="utf-8")
r2 = d / "r2"; r2.mkdir()
(r2 / "session.json").write_text(json.dumps({"status": "success", "turns": 4, "round": 2}),
                                encoding="utf-8")
(r2 / "memo.json").write_text(json.dumps({"focus": {"by": "fallback", "ids": [2, 3]}}),
                              encoding="utf-8")
b = io.StringIO()
with contextlib.redirect_stdout(b):
    J.main(["status", "--job", str(d)])
o = b.getvalue()
print("SHOWPLAN", "先把最小可运行的东西落地" in o)
print("SHOWFOCUS", "先做第 2、3 条" in o and "程序兜底" in o)
s = json.loads((d / "summary.json").read_text(encoding="utf-8"))
print("INJSON", all(r.get("plan_hint") for r in s["rounds"]))
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _pho = (_ph_out.stdout or b"").decode("utf-8", "replace")
        _phe = (_ph_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_ph:
        _ph_out, _pho, _phe = None, "", "%s: %s" % (type(_e_ph).__name__, "")

    chk("★★★ 「这一轮被指到哪」要在 status 上看得到 ——"
        "纪要里写着、但没人读它，人想知道「它为什么这么干」就得自己去翻 memo.json",
        "SHOWPLAN True" in _pho and "SHOWFOCUS True" in _pho, (_phe or _pho)[-400:])
    chk("★★★ 这句也要进 summary.json（前端的核心一屏靠它，不能让人去解析 memo 文件）",
        "INJSON True" in _pho, (_phe or _pho)[-300:])

    # ── 自检抓到的两处：并发与退出码 ──
    _jsrc7 = (ROOT / "bin" / "job.py").read_text(encoding="utf-8")
    chk("★★★ 两个人同时点「跑下一轮」时，第二个不能抛 traceback ——"
        "人看到的会是一大段 Python 报错，看不出「是你点了两次」",
        "except FileExistsError" in _jsrc7 and "是不是同时跑了两次" in _jsrc7,
        "撞目录会 traceback")
    chk("★★★ 也不能改成 exist_ok=True —— 那会让两个进程同时往同一轮里写，"
        "产出一份谁也说不清是谁写的记录",
        "exist_ok=False" in _jsrc7, "护栏被拆了")
    chk("★★★ 有一轮残着没跑完时，退出码要是 **2（用法不对）**，不是 1（跑坏了）——"
        "前端按退出码分流，1 会被画成红色故障，而实际只是「先处理掉那一轮」",
        "except SystemExit as e:" in _jsrc7, "残缺轮次会回 rc=1")


    group("=== d190 人的裁定落盘 + 跨 job 的教训 + 委托记录不再只增不减 ===")
    # 2026-10-29。这是"判定交给人"这句话唯一能被机器看见的地方。
    # 在此之前，人的判定只活在当时的对话里：job 目录里没有任何地方写着
    # "我看过了，过了"或者"我没过，因为 X"。于是两件事同时坏掉：
    #   ① 一个 job 永远停在"等人裁定"，过两天翻 status 看不出结局；
    #   ② **下一个 job 学不到任何东西** —— 而设计稿里写明规划者该看历史失败。

    try:
        _jd_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J
import plan as PL

tmp = pathlib.Path(tempfile.mkdtemp())
J.JOBS = tmp / "jobs"; PL.JOBS = J.JOBS
# ★ 索引不再是常量（见 job.py 的 `_index_path`）：它从 JOBS 现算，
#   所以这里设了 JOBS 就够了 —— 顺手验一下"测试数据不会写进生产索引"这件事。
t = tmp / "t.md"; t.write_text("给 add 加 add(a,b)，让 test_add.py 跑过\n", encoding="utf-8")

def mk(cid=3):
    J.main(["new", "--task", str(t), "--cwd", str(tmp), "--crew", "l2"])
    d = sorted(J.JOBS.iterdir())[-1]
    r1 = d / "r1"; r1.mkdir()
    (r1 / "session.json").write_text(json.dumps({
        "status": "success", "turns": 5, "round": 1,
        "verify": {"ok": False, "reason": "x", "contract": {"total": cid, "items": [
            {"n": i + 1, "ok": i == 0, "rc": 0 if i == 0 else 3, "claim": "c%d" % (i + 1)}
            for i in range(cid)]}}}), encoding="utf-8")
    return d

d1 = mk()
rc = J.main(["reject", "--job", str(d1), "--reason", ""])
print("NOREASON", rc)
J.main(["reject", "--job", str(d1), "--reason", "判据只验了 add(2,3)，换个输入就崩"])
v = json.loads((d1 / "verdict.json").read_text(encoding="utf-8"))
print("FIELDS", v["verdict"], v["passed"], v["total"], bool(v["reason"]), bool(v["task"]))
print("BYHUMAN", v["by"] == "人")

d2 = mk()
J.main(["accept", "--job", str(d2), "--reason", "测试者提的两条我看过，可以收"])
print("INDEXAT", J._index_path().name, J._index_path().parent != J.JOBS,
      J._index_path().parent == J.JOBS.parent)
J.main(["index"])
lines = [json.loads(x) for x in J._index_path().read_text(encoding="utf-8").splitlines() if x.strip()]
print("IDXLINES", len(lines))
print("IDXVERDICTS", sorted(r["verdict"] for r in lines))

lessons = PL._lessons()
print("LESSON", "判据只验了" in lessons)
print("NOTFIRST", lessons.find("没过") < lessons.find("过 ｜") if "过 ｜" in lessons else True)
print("HUMANSAID", "人说的理由" in lessons)
"""], cwd=str(ROOT), capture_output=True, timeout=300,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _jdo = (_jd_out.stdout or b"").decode("utf-8", "replace")
        _jde = (_jd_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_jd:
        _jd_out, _jdo, _jde = None, "", "%s: %s" % (type(_e_jd).__name__, "")

    chk("★★★ 没有理由的裁定**拒绝写入** —— 因为下一件事读到的就只有这一句；"
        "空的理由会让它以为「上次没问题」，而实际是「上次没说清」",
        "NOREASON 2" in _jdo, (_jde or _jdo)[-300:])
    chk("★★★ 裁定要落成「结论 + 一句话理由」，不是一段过程 ——"
        "过程给执行者，它就会开始规划；而这里只存 verdict 和 reason 两个字段",
        "FIELDS 没过 1 3 True True" in _jdo and "BYHUMAN True" in _jdo, (_jde or _jdo)[-400:])
    chk("★★★ 索引**故意不在 jobs 目录里** —— housekeep 会清 jobs 的直接子项，"
        "索引混在里面会被当成要删的项，还白占一个 keep 名额",
        "INDEXAT jobs-index.jsonl True True" in _jdo, (_jde or _jdo)[-300:])
    chk("★★★ 索引能重建，而且**没裁定的 job 也进索引** ——"
        "否则「哪些还等着人看」这件事就得去翻每个目录才知道",
        "IDXLINES 2" in _jdo and "IDXVERDICTS ['没过', '过']" in _jdo, (_jde or _jdo)[-400:])
    chk("★★★ 规划者真的要读这些裁定（不是写了没人读）——"
        "理由是人写的，不是模型总结的：模型的总结会把「人不满意」润色成「还能再优化」，"
        "而前者能改行为，后者不能",
        "LESSON True" in _jdo and "HUMANSAID True" in _jdo, (_jde or _jdo)[-400:])

    _jsrc8 = (ROOT / "bin" / "job.py").read_text(encoding="utf-8")
    _hksrc = (ROOT / "loop" / "housekeep.py").read_text(encoding="utf-8")
    chk("★★★ 裁定是**人的动作**：run / loop 的路径上不许出现它 ——"
        "agent 能自己裁定，整套「判定交给人」就没了",
        "cmd_judge" in _jsrc8 and _jsrc8.count("fn=cmd_judge") == 1
        and "cmd_judge(" not in _jsrc8.split("def cmd_judge")[1].split("def ")[0]
        and "cmd_judge" not in _jsrc8.split("def cmd_run")[1].split("def _fingerprint")[0],
        "run 路径上能写裁定")
    chk("★★★ `runs/jobs` 要进 housekeep 的目标表 ——"
        "一次委托每轮一个 rN（session/trace/changes/副本），200 轮的 L4 是几百 MB 到几 GB，"
        "而它之前不在表里，等于 harness 自己开了个不受管的口子",
        '"id": "jobs", "rel": "runs/jobs"' in _hksrc, "委托记录还是只增不减")
