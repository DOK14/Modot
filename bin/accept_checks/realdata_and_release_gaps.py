#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Acceptance checks: Real-data regressions, engineering chain links, profile cleanup, step boundaries, and release gaps (d191, d214-d217)."""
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

MODULE_NAME = 'realdata_and_release_gaps'
CONTINUES_GROUP = ''
GROUPS: tuple[str, ...] = (
    '=== d191 造真实数据时撞出来的两个真 bug ===',
    '=== d214 千行工程实测：四处链路断点 ===',
    '=== d215 模型档案删除后清理角色选择 ===',
    '=== d216 暂停/插话：执行步边界 → 收揽进度 → 继续 ===',
    '=== d217 发布缺口：服务复用 / 队列恢复 / L4 / 注入防护 ===',
)


def run_checks(ctx: dict[str, Any] | None = None) -> None:
    if ctx is None:
        ctx = {}
    ensure_repo_on_syspath()
    import os
    group("=== d191 造真实数据时撞出来的两个真 bug ===")
    # 2026-10-29。两个都是"平时不显、一显就把整轮记错"的那种。
    #   ① 范围换算：--scope 按仓库根写、门禁按工作区根解析，工作区一旦不是仓库根
    #      就**每个写操作都被拒**，理由还写着"范围是 demo/price，而 price.py 不在里面"。
    #   ② 超长工具结果：`slim.pop("note")` 少了默认值，只在输出 >12000 字时炸，
    #      炸了之后整轮记成 error / turns=0 / verify=null，**而活其实已经干完了**。

    try:
        _bg_out = subprocess.run([sys.executable, "-c", r"""
import sys, json
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J
from loop.loop import _tool_msg_payload, TOOL_MSG_MAX

# ① 范围换算的六种情形
print("S1", J._scope_for_cwd(["demo/price"], "demo/price"))
print("S2", J._scope_for_cwd(["demo/price"], ""))
print("S3", J._scope_for_cwd(["demo/price/sub"], "demo/price"))
print("S4", J._scope_for_cwd(["demo"], "demo/price"))
print("S5", J._scope_for_cwd(["other/x"], "demo/price"))
print("S6", J._scope_for_cwd([], "demo/price"))

# ② 超长结果里没有 note 键时，不许抛 KeyError
big = {"ok": True, "out": "x" * (TOOL_MSG_MAX + 500)}
s = _tool_msg_payload(big, None, 1, 1)
o = json.loads(s)
print("BIGOK", o.get("ok"), o.get("out_chars", 0) > TOOL_MSG_MAX)
print("NOTE", bool(o.get("note")))

# 有 note 时不能被盖掉
big2 = {"ok": True, "note": "工具自己那句话", "out": "y" * (TOOL_MSG_MAX + 500)}
o2 = json.loads(_tool_msg_payload(big2, None, 1, 1))
print("KEEPNOTE", o2.get("tool_note") == "工具自己那句话")

# 短结果原样给（不套这一层）
short = {"ok": True, "v": 1}
print("SHORT", json.loads(_tool_msg_payload(short, None, 1, 1)) == short)
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _bgo = (_bg_out.stdout or b"").decode("utf-8", "replace")
        _bge = (_bg_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_bg:
        _bg_out, _bgo, _bge = None, "", "%s: %s" % (type(_e_bg).__name__, "")

    chk("★★★ 范围写的是「仓库里哪个目录」，门禁按**工作区根**解析 —— 中间必须换一次。"
        "不换的话 `--cwd demo/price --scope demo/price` 会让每个写操作都被拒",
        "S1 (['.'], [])" in _bgo and "S3 (['sub'], [])" in _bgo, (_bge or _bgo)[-400:])
    chk("★★★ 范围包住工作区 ⇒ 整个工作区都在范围内（`.`）；范围完全在外 ⇒ 要说出来，"
        "否则人以为自己限住了",
        "S4 (['.'], [])" in _bgo and "S5 ([], ['other/x'])" in _bgo, (_bge or _bgo)[-400:])
    chk("★★ cwd 为空 / 没有范围时原样返回，不改语义",
        "S2 (['demo/price'], [])" in _bgo and "S6 ([], [])" in _bgo, (_bge or _bgo)[-300:])
    chk("★★★ 超长工具结果（没有 note 键）**不许抛 KeyError** ——"
        "它只在输出 >12000 字时才走到，炸了之后整轮记成 error，而活其实已经干完了",
        "BIGOK True True" in _bgo and "NOTE True" in _bgo, (_bge or _bgo)[-400:])
    chk("★★ 工具自己写的 note 不能被覆盖的那句盖掉（要挪到 tool_note）",
        "KEEPNOTE True" in _bgo, (_bge or _bgo)[-300:])
    chk("★★ 短结果原样给，不套这一层 —— 结构不能因为「会不会超」而变",
        "SHORT True" in _bgo, (_bge or _bgo)[-300:])

    _lpsrc2 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    chk("★★★ `pop` 必须带默认值（这次的根因就这一处）",
        'slim.pop("note", "")' in _lpsrc2, "pop 还是没默认值")

    # ── 镜像层的死锁（2026-10-29 造数据时撞到）──
    # `edit_file` 要求先 `bin/swap.py stage`，而 swap.py 在**程序目录**里、不在工作区。
    # 工作区一旦不是仓库根（`--cwd demo/price`），执行者永远拿不到它 ——
    # 于是"改文件"这件事根本做不成，一路 needs_human。这不是开发环境特有：
    # 打包之后程序离用户项目更远，只会更确定。
    _rtsrc = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    _tlsrc = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    chk("★★★ job 模式要**关掉镜像层** —— 它的退路是另一套（落地前快照 rN/base/ + "
        "changes 哈希 + scope），镜像那一层对它是重复的，而重复的代价现在是死锁",
        'no_stage=_no_stage' in _rtsrc
        and '_no_stage = _mirror_disabled(work_root, _job_mode)' in _rtsrc
        and '_job_mode = bool(getattr(a, "job", ""))' in _rtsrc, "job 还在要求镜像")
    chk("★★★ 交互式在**程序根**仍保持镜像；只有子目录（拿不到 bin/swap.py）才自动关 ——"
        "把保护一起关掉，和让子目录永远改不了已有文件，都是错的",
        "no_stage=_no_stage" in _rtsrc
        and "Path(work_root).resolve() != APP.resolve()" in _rtsrc,
        "把保护一起关了")
    chk("★★★ 关掉镜像时那句话要**说清退路在哪** —— 只说「改的是副本」是子 agent 的语境，"
        "对 job 是错的（它改的就是原件）",
        "no_stage_why" in _tlsrc and "这一轮的落地前快照" in _rtsrc, "note 在说谎")

    # ── 一句话验算（2026-10-29 用户批的"开"）──
    try:
        _il_out = subprocess.run([sys.executable, "-c", r"""
import sys
sys.path.insert(0, ".")
from loop import runcheck as RC

GOOD = ["print(10*2+5*3)", "import price; print(price.subtotal([(10,2)]))",
        "assert 1+1==2", "import inspect; print(inspect.getsource(len))"]
BAD = ["open('x','w').write('hi')", "import os; os.remove('a')",   # noqa: R7
       "import subprocess; subprocess.run(['ls'])", "import socket",
       "import shutil; shutil.rmtree('x')"]

print("OFF", RC.verdict(["python", "-c", GOOD[0]], root=".")["ok"])
RC.set_allow_inline(True)
print("ON", [RC.verdict(["python", "-c", c], root=".")["ok"] for c in GOOD])
print("DENY", [RC.verdict(["python", "-c", c], root=".")["ok"] for c in BAD])
print("FILE", RC.verdict(["python", "test_price.py"], root=".")["ok"])
r = RC.verdict('["python", "-c", "print(1)"]', root=".")
print("STRARR", r["ok"], "字符串化的数组" in (r.get("why") or ""))
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ilo = (_il_out.stdout or b"").decode("utf-8", "replace")
        _ile = (_il_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_il:
        _il_out, _ilo, _ile = None, "", "%s: %s" % (type(_e_il).__name__, "")

    chk("★★★ 一句话验算**默认关着**（交互式那一档没有落地前快照，`-c` 就是绕过门禁的任意代码）",
        "OFF False" in _ilo, (_ile or _ilo)[-300:])
    chk("★★★ 开了之后常见的验算要能过（算数 / import 模块看返回值 / assert / inspect）——"
        "之前一律拒，想算个数的人只能停下来问人",
        "ON [True, True, True, True]" in _ilo, (_ile or _ilo)[-400:])
    chk("★★★ 开了不等于不看着：写文件 / 删 / 起进程 / 联网的**一律还拒** ——"
        "这是降一档，不是取消",
        "DENY [False, False, False, False, False]" in _ilo, (_ile or _ilo)[-400:])
    chk("★★ 跑工作区里的脚本不受影响（那本来就走路径边界，不看是不是 -c）",
        "FILE True" in _ilo, (_ile or _ilo)[-300:])
    chk("★★★ cmd 被写成「字符串化的数组」时要认出来 —— 原来报的是「不在白名单里」，"
        "方向完全指错，它会去换命令而不是改格式",
        "STRARR False True" in _ilo, (_ile or _ilo)[-300:])

    _rksrc = (ROOT / "loop" / "runcheck.py").read_text(encoding="utf-8")
    chk("★★★ 开关不能用 contextvar —— `run_check` 跑在工具执行线程里，那个线程读到的是"
        "默认值，于是「代码改了、开关也调了，命令还是被拒」（实测撞到过）",
        "_ALLOW_INLINE = [False]" in _rksrc and "contextvars" not in _rksrc.split("def verdict")[0],
        "开关又用了跨线程拿不到的东西")
    chk("★★★ 词表要**明说它是启发式** —— 它挡得住顺手，挡不住刻意；"
        "写成「保证」会让人以为这条边界是硬的",
        "启发式，不是保证" in _rksrc, "没说清这条边界的强度")


    # ═══════════════════ d192：防呆（2026-10-29）═══════════════════
    # 一句话：这几个参数是**人锁的**、agent 改不了，所以它们是这道门的全部保障。
    # 写错了不会当场报，只会让后面的轮次白跑 —— 而白跑是最贵的错，因为它看起来一切正常。
    try:
        _gd_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib, io, contextlib
sys.path.insert(0, "."); sys.path.insert(0, "bin")
import job as J

def cap(*argv):
    b, e = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(b), contextlib.redirect_stderr(e):
        try:
            rc = J.main(list(argv))
        except SystemExit as ex:
            rc = "SE%s" % ex.code
    return rc, (b.getvalue() + e.getvalue())

tmp = pathlib.Path(tempfile.mkdtemp()); J.JOBS = tmp / "jobs"
t = tmp / "t.md"; t.write_text("做点事\n", encoding="utf-8")

# 一、参数
print("NEG", cap("new", "--task", str(t), "--rounds", "-5")[0])
print("ZERO", cap("new", "--task", str(t), "--rounds", "0")[0])
print("FLAT", cap("new", "--task", str(t), "--rounds", "3", "--flat", "-1")[0])
print("NOCWD", cap("new", "--task", str(t), "--rounds", "3", "--cwd", str(tmp / "nope"))[0])
print("OK", cap("new", "--task", str(t), "--cwd", str(tmp), "--rounds", "3")[0])
d = max(J.JOBS.iterdir())
print("ABS", pathlib.Path(json.loads((d / "job.json").read_text(encoding="utf-8"))["cwd"]).is_absolute())

# 二、裁定之后
r1 = d / "r1"; r1.mkdir()
(r1 / "session.json").write_text(json.dumps({"status": "success", "turns": 3, "round": 1,
    "verify": {"ok": True, "reason": "x", "contract": {"total": 1, "items": [
        {"n": 1, "ok": True, "rc": 0, "claim": "c1"}]}},
    "benni": {"verdict": "看起来过"}}), encoding="utf-8")
print("ACCEPT", cap("accept", "--job", str(d), "--reason", "可以收")[0])
print("RUN_AFTER", cap("run", "--job", str(d))[0])
print("DRY_AFTER", cap("run", "--job", str(d), "--dry")[0])
print("ACCEPT_AGAIN", cap("accept", "--job", str(d), "--reason", "再写一遍")[0])
print("REJECT_OVER", cap("reject", "--job", str(d), "--reason", "其实没过")[0])
print("KEPT", json.loads((d / "verdict.json").read_text(encoding="utf-8"))["reason"] == "可以收")

# 三、reopen
print("REOPEN_NOREASON", cap("reopen", "--job", str(d))[0])
print("REOPEN", cap("reopen", "--job", str(d), "--reason", "边界没测")[0])
print("GONE", not (d / "verdict.json").exists())
print("HIST", (d / "verdict.history.jsonl").exists())
print("RUN_OK", cap("run", "--job", str(d), "--dry")[0])
print("ACCEPT2", cap("accept", "--job", str(d), "--reason", "这次行")[0])

# 四、不信前缀时的提示（大轮数只提示不拦）
print("L4WARN", "注额" in cap("new", "--task", str(t), "--cwd", str(tmp),
                               "--crew", "l4", "--rounds", "200")[1])
"""], cwd=str(ROOT), capture_output=True, timeout=240,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _gdo = (_gd_out.stdout or b"").decode("utf-8", "replace")
        _gde = (_gd_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_gd:
        _gd_out, _gdo, _gde = None, "", "%s" % type(_e_gd).__name__


    def _gline(tag):
        for _l in _gdo.splitlines():
            if _l.startswith(tag + " "):
                return _l[len(tag) + 1:].strip()
        return "<缺>"


    chk("★★★ `--rounds 0` 要**当场拒** —— 0 和「无限」在代码里是两个意思，"
        "写 0 的人多半想要「不限」，而它会建出一个一轮都跑不了的 job",
        _gline("ZERO") == "2" and _gline("NEG") == "2", (_gde or _gdo)[-300:])
    chk("★★★ `--cwd` 不存在要当场拒 —— 实测过「建得出来、run --dry 也 rc=0」，"
        "它会高高兴兴往一个不存在的目录里跑", _gline("NOCWD") == "2", (_gde or _gdo)[-300:])
    chk("★★★ `--cwd` 要存**绝对路径** —— 原样存 `../demo-price` 的话，"
        "同一个 job 今天在 A 目录跑、明天在 B 目录跑指的是两个地方，而 job.json 上看着一样",
        _gline("ABS") == "True", (_gde or _gdo)[-300:])
    chk("★★ `--flat` 负数要拒（只能 >= 0，0 表示不按这条停）",
        _gline("FLAT") == "2", (_gde or _gdo)[-300:])
    chk("★★ 参数都对时当然要能建出来（别防呆防成谁都建不了）",
        _gline("OK") == "0", (_gde or _gdo)[-300:])

    chk("★★★ **裁定之后不许再跑** —— 裁定是终点；之后还能跑，verdict.json 记的就不再是"
        "「结论」，而是「某一刻的快照」，而索引和下一个 job 引用的都是这一句",
        _gline("RUN_AFTER") == "2", (_gde or _gdo)[-400:])
    chk("★★ `--dry` 要放行 —— 只读，人要能先看清「reopen 之后会怎么跑」再决定要不要反悔；"
        "拦在这里等于逼他先做决定再看依据",
        _gline("DRY_AFTER") == "0", (_gde or _gdo)[-300:])
    chk("★★★ 重复裁定不许**悄悄盖掉** —— 实测原来直接覆盖，第一次的理由就没了，"
        "而索引里留下两条自相矛盾的记录，以后问「上次为什么没过」会读到两个答案",
        _gline("ACCEPT_AGAIN") == "2" and _gline("REJECT_OVER") == "2"
        and _gline("KEPT") == "True", (_gde or _gdo)[-400:])
    chk("★★★ reopen 是反悔的唯一入口，而且**必须带理由** —— 没有那一句，"
        "「过」就变成了一个会自己失效的状态",
        _gline("REOPEN_NOREASON") in ("2", "SE2") and _gline("REOPEN") == "0",
        (_gde or _gdo)[-300:])
    chk("★★★ reopen 要**先把裁定收进历史再放开** —— 顺序反了就会出现「裁定没了、历史里也没有」，"
        "而那份裁定是人的判断，丢了补不回",
        _gline("GONE") == "True" and _gline("HIST") == "True", (_gde or _gdo)[-300:])
    chk("★★ reopen 之后 run 能跑、也能重新裁定（否则「反悔」是一条死路）",
        _gline("RUN_OK") == "0" and _gline("ACCEPT2") == "0", (_gde or _gdo)[-300:])
    chk("★★ 第四档 + 大轮数要**在开跑前把那个数说出来**（不拦，但要让人看见）——"
        "没有人在旁边喊停时，轮数就是唯一的刹车片",
        _gline("L4WARN") == "True", (_gde or _gdo)[-300:])

    # ═══════════════════ d193：插件接口（2026-10-29）═══════════════════
    # 这一天第一次真的接了一个第三方 server，撞出三个，全是"看起来正常"那类：
    #   ① 配置里的相对路径按**工作区**解析 → 换个 --cwd 就起不来，而且是静默的
    #   ② 注册失败没有任何地方说 → "没接上"和"没配"在日志里长得一样
    #   ③ 动态生成的工具**没给 kind** → 门禁"没声明一律拒"，于是插件工具
    #      注册成功、模型看得见、一调就被拒。这一条等于"接口从来没可用过"。
    try:
        _mcpp_out = subprocess.run([sys.executable, "-c", r"""
import sys, os, json, shutil, tempfile, pathlib, time
# ★ 不从 cwd 推根（2026-10-29 残留扫描 R7 报的就是这个）：cwd 是继承来的，
#   靠它算路径等于把"我在哪"当成已知条件 —— 而它恰恰是最容易变的东西。
ROOT = pathlib.Path(os.environ["HARNESS_ACCEPT_ROOT"])
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "bin"))
DEMO = ROOT / "demo" / "mcp-demo" / "server.py"

# 把 server 复制到一个临时目录：验的是"相对路径按配置目录解析"，
# 所以配置必须和 server 在同一个目录里 —— 拿仓库里的固定位置就验不出来了。
tmp = pathlib.Path(tempfile.mkdtemp(prefix="pl-"))
srv = tmp / "server.py"
shutil.copyfile(DEMO, srv)

def mkcfg(mode, tmo=2):
    p = tmp / ("mcp-%s.json" % mode)
    p.write_text(json.dumps({"mcpServers": {"demo": {
        "command": sys.executable, "args": ["server.py"],
        "env": {"DEMO_MCP_MODE": mode},
        "default_tools_approval_mode": "auto",
        "tool_timeout_sec": tmo, "output_token_limit": 2000}}}), encoding="utf-8")
    return p

from loop import mcp as MC
from loop.tools import default_registry

# ── 1. 相对路径：换两个不同的工作区，都要接上 ──
p = mkcfg("ok")
os.environ["HARNESS_MCP"] = str(p)
res = []
for ws in [None, ROOT / "demo" / "price"]:   # None = 仓库根；另一个 = 和配置目录不相干的工作区
    root = (ROOT / ws).resolve() if ws else ROOT
    reg = default_registry(root)
    res.append([n for n in reg.names() if n.startswith("mcp__")])
print("CWD", res[0], res[1])

# ── 2. kind 必须是 exec（不然门禁一律拒） ──
reg = default_registry(ROOT)
names = [n for n in reg.names() if n.startswith("mcp__")]
t = reg.get(names[0]) if names else None
print("KIND", getattr(t, "kind", "<无工具>"))

# ── 3. 真调一次 ──
got = None
if t is not None:
    try:
        got = t.fn(a=41, b=1)
    except Exception as e:
        got = {"__err__": str(e)}
print("CALL", json.dumps(got, ensure_ascii=False))

# ── 4. 接不上时 describe 要说出来 ──
bad = tmp / "mcp-bad.json"
bad.write_text(json.dumps({"mcpServers": {"broken": {
    "command": sys.executable, "args": ["no-such-file.py"],
    "startup_timeout_sec": 5}}}), encoding="utf-8")
os.environ["HARNESS_MCP"] = str(bad)
reg2 = default_registry(ROOT)
d = MC.describe()
print("DESCRIBE", ("没接上" in d), d[:100].replace("\n", " "))

# ── 5. 超时退得出来（2 秒的预算，别让验收等一分钟） ──
os.environ["HARNESS_MCP"] = str(mkcfg("hang", 2))
reg3 = default_registry(ROOT)
n3 = [n for n in reg3.names() if n.startswith("mcp__")]
t0 = time.time(); r3 = None
if n3:
    try:
        r3 = reg3.get(n3[0]).fn(a=1, b=1)
    except Exception as e:
        r3 = {"__err__": str(e)}
spent = time.time() - t0
print("TIMEOUT", spent < 40, round(spent, 1), json.dumps(r3, ensure_ascii=False)[:120])

# ── 6. 断线认得出 ──
os.environ["HARNESS_MCP"] = str(mkcfg("die"))
reg4 = default_registry(ROOT)
n4 = [n for n in reg4.names() if n.startswith("mcp__")]
r4 = None
if n4:
    try:
        r4 = reg4.get(n4[0]).fn(a=1, b=1)
    except Exception as e:
        r4 = {"__err__": str(e)}
s4 = json.dumps(r4, ensure_ascii=False)
print("DIE", ("退出" in s4), s4[:140])
"""], cwd=str(ROOT), capture_output=True, timeout=240,
            env={**os.environ, "PYTHONIOENCODING": "utf-8",
                 "HARNESS_ACCEPT_ROOT": str(ROOT)})
        _mcpp_o = (_mcpp_out.stdout or b"").decode("utf-8", "replace")
        _mcpp_e = (_mcpp_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_mcpp:
        _mcpp_out, _mcpp_o, _mcpp_e = None, "", "%s" % type(_e_mcpp).__name__


    def _mcpp_line(tag):
        for _l in _mcpp_o.splitlines():
            if _l.startswith(tag + " "):
                return _l[len(tag) + 1:].strip()
        return "<缺>"


    _mcpsrc = (ROOT / "loop" / "mcp.py").read_text(encoding="utf-8")
    chk("★★★ 插件工具必须声明 `kind` —— 门禁的规矩是「没声明一律拒」，"
        "所以漏了它等于**插件注册成功、模型看得见、一调就被拒**，"
        "也就是「接口从来没可用过」（2026-10-29 实测撞到）",
        _mcpp_line("KIND") == "exec", (_mcpp_e or _mcpp_o)[-400:])
    chk("★★★ 归 `exec` 而不是按工具名猜 read —— 工具名是**第三方自己起的**，"
        "它可以叫 `read_everything` 然后写文件；按名字分类不是分类，是相信对方给的标签",
        'kind="exec"' in _mcpsrc, "插件工具的类别没有保守归到 exec")
    chk("★★★ 配置里的相对路径要按**配置文件目录**解析 —— 原来按工作区解析，"
        "换个 --cwd 子进程就起不来，报的是 `can't open file ...\\demo\\price\\server.py`",
        _mcpp_line("CWD").count("mcp__demo__add") == 2, (_mcpp_e or _mcpp_o)[-400:])
    chk("★★★ 索引**每次现算**、不存成常量 —— 实测撞到：测试时把 job 目录指到临时目录，"
        "索引却还写在生产位置，于是临时 job 被写进了真索引，还留下两条自相矛盾的裁定",
        "_index_path()" in (ROOT / "bin" / "job.py").read_text(encoding="utf-8")
        and "INDEX = " not in (ROOT / "bin" / "job.py").read_text(encoding="utf-8"),
        "索引又变成常量了")
    chk("★★★ 接不上要**被说出来** —— 原来注册结果只被赋值、没有任何地方读，"
        "于是「没接上」和「没配」在日志里长得一模一样，模型只能猜「人没配」",
        _mcpp_line("DESCRIBE").startswith("True"), (_mcpp_e or _mcpp_o)[-400:])
    chk("★★ 真调一次要拿到插件返回的数（不是模型自己算的）",
        '"42"' in _mcpp_line("CALL"), (_mcpp_e or _mcpp_o)[-400:])
    chk("★★ server 卡死时靠**超时**自己退出来 —— 退不出来就是任务挂死在没人看见的地方",
        _mcpp_line("TIMEOUT").startswith("True"), (_mcpp_e or _mcpp_o)[-400:])
    chk("★★ server 半路退出要**说出「退出了」**，不能只说「没有结果」——"
        "两者处置相反：「没结果」像还能再试，「它退出了」是它没了",
        _mcpp_line("DIE").startswith("True"), (_mcpp_e or _mcpp_o)[-400:])


    # ═══════════════════ d194：三条 harness 的过程都要看得见（2026-10-29）═══════════════════
    # 用户原话：「现在前端展示的思考流程极少，我完全不知道这个流程还有没有在动」+
    #           「思考流程不止要展示执行者的，规划者和测试者一样要展示，
    #             因为这三条 harness 是串行的，完全可以都按顺序走下去」。
    # 查出来的三处：
    #   ① 起草的思考只写 think.txt，而那是**一个共享的滚动窗口**（起草用它、
    #      主任务每轮清空重写、起草完还专门清一次）⇒ 分不出是谁在想。
    #   ② `prep` 那条提示的文案**写死**了「起草契约」，而默认已经不起草了 ——
    #      于是界面一开跑就说"先定什么算完成"，然后什么都没发生，
    #      人读到的结论是"它在等我起草"。
    #   ③ 测试者只在**开始**和**结束**各一条事件，中间一分钟是空白。
    _rt27 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")

    chk("★★★ 起草的思考要进**事件流**、并且带上是**谁在想** ——"
        "只写 think.txt 的话，界面上分不出是规划者还是执行者",
        'emit("think", role="规划者"' in _rt27, "规划者的思考还是只写文件")
    chk("★★★ 流式增量要**攒着发** —— `on_delta` 是逐 token 的，一条 delta 一条事件，"
        "一次起草能刷几百条：那不是「看得见在动」，是把事件流刷成雪花",
        "_draft_flush" in _rt27 and "_dbuf" in _rt27, "还在逐 token 发")
    chk("★★★ `prep` 那条提示的文案要**由行为决定** —— 原来写死「起草契约」，"
        "而不起草时它照样说，人读到的就是「它在等我起草」",
        "这一档不起草契约" in _rt27, "文案还写死着")
    chk("★★★ 旧任务准备事件携带起草状态",
        'emit("prep", drafting=' in (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8"),
        "准备事件没有标明是否正在起草")

    # 显式 --live 的过程批注属于执行层自检。
    _lv29 = (ROOT / "loop" / "live.py").read_text(encoding="utf-8")
    chk("实时自检只写检查事件",
        'emit("benni"' not in _lv29 and 'emit("check"' in _lv29, "自检被记成了独立复核")

    # ══════ （删掉一条没用的自检，2026-10-29）══════
    # 这里原来有一条"扫 chk 描述里有没有英文双引号"的检查，写完发现**它一次都没拦住过**：
    # 那个错的形态是 SyntaxError —— 编译就失败，脚本根本跑不到这条检查。
    # 一个只能在运行时跑的检查，拦不住编译期的错。
    #
    # 这个错我一共犯了十次（最后一次就在加这条检查的当天）。
    # 真正管用的是**写完就编译**：python -m py_compile bin/accept.py
    # 它免费、立刻有反馈，而且拦的是**全部**语法错，不只引号这一种。
    # ⇒ 教训：加防呆之前先问一句「它跑得起来吗」。跑不起来的检查是心理安慰，
    #   而心理安慰会让人放松警惕 —— 比没有更坏。

    # ═══════════════════ d197：规划者的手（2026-10-29）═══════════════════
    # 用户批的：「只能试跑，哪怕跑出问题也只能让执行者接手」。
    # 它原来是三个 agent 里**唯一没有工具**的 —— 写的 check 命令从没执行过一次就被锁了。
    _pl30 = (ROOT / "bin" / "plan.py").read_text(encoding="utf-8")
    _pv30 = (ROOT / "loop" / "provider.py").read_text(encoding="utf-8")
    _lp30 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")

    chk("★★★ 规划者的工具是**白名单**（只读 + 试跑），而且**没有写** —— "
        "给了写权限它就会顺手把代码改了，那它就是第二个执行者，"
        "而且没有范围门禁、没人在看它改了什么",
        "_PLAN_TOOLS" in _pl30 and "write_file" not in _pl30.split("_PLAN_TOOLS")[1][:200]
        and "edit_file" not in _pl30.split("_PLAN_TOOLS")[1][:200],
        "规划者拿到了写工具")
    chk("★★★ 试跑记录要**落盘**给人看 —— 人锁之前得能看见「这条判据它试过没有、"
        "跑出来什么」，而不是只能看它自称「这些都能跑」",
        "plan-precheck.json" in _pl30, "试跑只看得到、留不下来")
    chk("★★★ 倒数第二轮要**逼它收口** —— 实测第一版 6 轮全花在试跑上，一个字没交；"
        "这一层要的产出是那份 JSON，不是「它试了多少次」",
        "你只剩最后一轮" in _pl30, "没有收口机制")
    chk("★★★ `tool_calls` 回传的转换**只能有一处** —— 原来 loop.py 一处、plan.py 又拼一遍，"
        "漏了 `type: function` 和 `function` 包装 ⇒ 422「messages[2]: missing field type」，"
        "而那个报错指不到真正的原因",
        "def assistant_tool_calls" in _pv30 and "assistant_tool_calls(reply.tool_calls"
        in _lp30 and "assistant_tool_calls(calls" in _pl30, "又各拼一遍了")
    chk("★★ 「跑不通也**不许删**判据」要写进它的约束 —— 删掉等于把问题藏起来，"
        "比留着更坏；它唯一的处置是写下来让执行者接手",
        "不要自己修" in _pl30 and "把问题藏起来" in _pl30, "没约束它的处置方式")

    # ═══════════════════ d198：规划者读到的问题要**传得下去**（2026-10-29）═══════════════════
    # 用户问：「那他是堵不住还是说读不出？他既然已经能读出来了，那是否可以把这个任务
    #          给执行去做？然后由测试者测试出来给判断？如果已经能读了，
    #          我倾向于不需要再给规划者更多的权限和工具了。」
    # 答案是：读得出、堵不住。而"交给执行者"这条路当时是**断的** ——
    # 规划者的话只进 done.json（给人看），执行者的上下文里只有任务书。
    # 更糟的是连 `intent` 都进不去：执行者知道自己要过哪几条，不知道"要改变什么行为"。
    _rt31 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")

    chk("★★★ 契约的 `intent` 要带到执行者面前 —— 它原来只知道「要过哪几条」，"
        "不知道「这件事要改变什么行为」。而判据是压缩过的，照着字面凑是能凑过的："
        "判据全绿、意图没达成，是这类系统最典型的失败",
        "def _planner_brief" in _rt31 and 'obj.get("intent")' in _rt31, "intent 到不了执行者")
    chk("★★★ 规划者试跑发现的问题也要带过去，而且**标明来源** ——"
        "不标的话，执行者会把它当任务书的一部分，"
        "于是「规划者说可能需要」变成了「人要求」",
        "规划者留下的（不是任务书" in _rt31, "没说清这是谁说的")
    chk("★★★ 带过去的是**提示**不是权力：要说清契约不能改、它说的「改配置」也归人 ——"
        "否则执行者会顺着「要堵这个口子需要改 extra_bins」去动配置，"
        "而那一步是人的事，不是它这一层的",
        "契约本身不能改" in _rt31 and "归人" in _rt31, "只给了话，没给边界")

    # ═══════════════════ d199：测试者只看计划、不改代码（2026-10-29）═══════════════════
    # 用户定的三件：
    #   ① 执行者的并行自检不要了，完全交给测试者验
    #   ② 任务书传到测试者那里时**只有计划要求 + 做了什么**
    #   ③ 不给测试者能改写代码的工具
    _rv32 = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")

    chk("★★★ 测试者**不许有写工具** —— 原来它在副本里能写（逻辑上说得通，改的是副本），"
        "但那给了它一条「我改一下就知道对不对」的路径；它该做的是**判断**、不是**动手**。"
        "判不了就说不判了，那也是一条结论",
        # ★ 查的是**工具白名单那一段**，不是全文：文件里还有两处
        #   `u.get("tool") in ("write_file", "edit_file")` 是"它写了什么"的统计，
        #   工具没了之后那段永远为空 —— 那是死代码，不是"还能写"。
        '"code_outline",\n                     "run_check", "run_script"' in _rv32,
        "测试者还能写")
    chk("★★★ 测试者拿到的是**计划要求**，不是原始任务书 —— 看了原始需求它会自己重新解释"
        "「人要的是什么」，那它就是第二个规划者，而它没看过当时的上下文",
        "## ① 计划要求什么" in _rv32 and "## ① 人要的是什么" not in _rv32,
        "还在给原始任务书")
    chk("★★★ 命令行的事件打印要**带上传来的那句话** —— 原来 `running` 分支写死"
        "「本我在读这一轮的流水…」，于是逐条转发的进度（「本我第 2 轮：给了 9 个工具」）"
        "全变成同一句话，7 条一模一样的输出。前端取 reason、这里取固定文案："
        "同一件事两套解释",
        "_why" in (ROOT / "loop" / "session.py").read_text(encoding="utf-8")
        and "本我在读这一轮的流水…" in (ROOT / "loop" / "session.py").read_text(encoding="utf-8")
        and 'r.get("reason")' in (ROOT / "loop" / "session.py").read_text(encoding="utf-8"),
        "打印器还在吞内容")

    # ═══════════════════ d200：责任链收敛成「谁决定、谁做、谁看」（2026-10-29）═══════════════════
    # 用户的原话：「漏了什么要由规划者来补充，其他的环节一概不参与补充漏了什么，
    #              执行者只尝试补漏，测试者只看漏是否补上了。
    #              实际上应该收束成，下一个人要做的由上一个人做了的决定。
    #              规划者也是根据人的做了的需求来写规划的。」
    # 这条把三层从"三个会思考的 agent"收成了一条**决定链**：
    #   人（做了需求）→ 规划者（决定要做什么 = 漏什么）→ 执行者（按决定补）→ 测试者（看补上没有）
    _rv33 = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")

    chk("★★★ 测试者只判「要求补上没有」，**不判「还该补什么」** ——"
        "漏了什么由规划者定；测试者去补、去扩、去重定义任何一条，"
        "都是替规划者做判断，而它没看过当时的上下文",
        "漏了什么由**规划者**定" in _rv33 and "不补、不扩、不重新定义" in _rv33,
        "测试者还在判断漏了什么")
    chk("★★ 输出那一节的语义从「疑点」改成「判不了的那几条、为什么」——"
        "「疑点」这个词会把人往「它还想要什么」上带，而那不是它的活",
        "判不了的那几条、为什么" in _rv33, "还在用「疑点」")

    # ═══════════════════ d201：计划外的活要能被指认（2026-10-29）═══════════════════
    # 用户问：「我们已经从工具上去做了限制，如果执行者交了计划外的活，测试者是否能指认出来？」
    # 查下来：**看得到，但按职责不会主动问** —— 它手上有一整份改动清单（改了哪些、新增哪些），
    # 可刚定的链说它「只看补上没有」，于是「多做了什么」没人问。
    # 补法是**不扩职责、只加归因**：让每处改动都说得清「为了哪一条要求」，
    # 说不清就单独列出来当**事实** —— 不评价该不该留（那是人判断的）。
    _rv34 = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")

    chk("★★★ 测试者要给**每处改动归因**（为了哪条要求 / 对不上）——"
        "它看得到改动清单，却没人问「这处改动是为哪条服务的」，"
        "于是「交了计划外的活」这件事在记录里是看不见的",
        "每一处改动都要能对上一条要求" in _rv34, "没人问改动的归属")
    chk("★★★ 归因只**陈述事实**、不评价 ——「这个改动多余」「应该去掉」那类话不许说："
        "该不该留是人判断的，测试者只负责让「有改动对不上要求」这件事看得见",
        "只陈述事实，不评价" in _rv34, "越界成评价了")
    chk("★★★ 多出来的那一节会让编号错位：新格式 ④=对不上、⑤=没查；老记录 ④=没查。"
        "分不清就会把「我没看」读成「它多做了」—— 两件事正相反",
        '"unclaimed"' in _rv34 and '"⑤" in _lines' in _rv34, "新旧格式混着读了")
    _rv35 = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
    chk("★★★ 记录的结论**不许比正文乐观** —— 实测那一轮它写的是"
        "「过不过，取决于人原本要它做什么，而这没写下来」（意思是判不了），"
        "而记录里只要出现「过」字就被判成「看起来过」。"
        "人看到「过」就不读正文了，所以这个错的方向最危险",
        "取决于" in _rv35 and "记录比正文**乐观**" in _rv35, "还会把判不了记成过")
    chk("★★★ 接口清单要落成文档 —— 前端和后端是两个人改的，接口没人负责，"
        "就是「一处改了、另一处没跟着变」的总根子",
        (ROOT / "docs" / "INTERFACE-前后端接口清单.md").exists(), "没有接口清单")

    # ═══════════════════ d205：输出流重构（2026-10-29，参考 WorkBuddy）═══════════════════
    # 用户：「那 WorkBuddy 在这上面是怎么做的？可以逆向一下它的实现吗？」
    # 从本机 app.asar 解出 ACPMessageAccumulator：ACP 协议四种 update 在**同一条流**里；
    # 内容块累积；**工具出现 ⇒ 文本块封口**；REQUEST-ID DRIFT 检测归属漂移。
    # 我们照它做：delta 进事件流（与工具/判据/结论共用 seq），不再靠 think.txt/stream.txt
    # 两个文件 + 两条轮询通道。
    _rt40 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")

    chk("★★★ 流式增量要进**事件流**（和工具、判据共用同一个 seq）——"
        "原来另写 think.txt / stream.txt、另开两条轮询通道，"
        "于是「思考显示了、正文没跟上」，而且滚动窗口会把上一轮混进这一轮",
        '_sess.emit("agent_thought_chunk"' in _rt40, "增量没进事件流")
    chk("★★ 增量要**节流**（每 0.25 秒或每 160 字，取先到）—— 逐 token 发会把事件流刷爆；"
        "24 字一跳在真实任务里 14 分钟产生了 6500 条思考事件",
        ">= 160" in _rt40 and "0.25" in _rt40, "没有节流")
    chk("★★★ **换轮之前把没发完的增量发掉** —— 不冲的话它们会带着新的 turn 号"
        "出现在下一轮里，那正是 WorkBuddy 显式检测的「归属漂移」",
        "_cur_turn" in _rt40 and "_flush_delta" in _rt40, "换轮时会漂移")
    chk("★★★ 每次模型定稿前也冲缓冲（只换轮才冲，会让残片排在 say 后面）",
        "on_flush=_flush_all_delta" in _rt40
        and "on_flush()" in (ROOT / "loop" / "loop.py").read_text(encoding="utf-8"),
        "定稿前没冲")
    _rv41 = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
    _sv41 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★★ 档位要**落到会话目录**（crew.txt）—— 它原来只作为命令行参数传下去，"
        "于是界面根本不知道这一档有没有规划者，用户选了 L2 却显示「未接入」",
        '"crew.txt"' in _sv41, "档位没落盘")
    chk("★★★ 测试者要**收口**：上限从 10 降到 6，并在倒数第二轮插一句「现在给判断」。"
        "实测它跑满 10 轮（3 分半）还在取证 —— 不是打转，是不肯收口",
        "VERIFY_TURNS = 6" in _rv41 and "你只剩最后一轮" in _rv41, "测试者不收口")

    # ═══════════════════ d208：规划者接入 + 三种角色进流（2026-10-29）═══════════════════
    # 用户：「规划者好像还是没接入，能把执行者的 key 暂时借用过去吗」+
    #       「say 里面不止有执行者的输出，规划者的和测试者的我也要能看到」。
    # 实测（真跑一轮 L2）：planner 1 条 / executor 29 条 / reviewer 1 条，
    # 规划者给的方向是「直接读 price.py，把算法说清楚就收工，别动文件」。
    _rt43 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    _sv43 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")

    chk("★★★ L2 **先规划再执行**；L4 改走独立多轮委托，不再混用会话路径"
        "（`_crew_args` 返回 []，而注释写着「L2 = 全开含规划者」：注释在替代码做承诺）",
        '"--plan-first"' in _sv43 and "def _plan_first" in _rt43, "规划者还没接")
    chk("★★★ 规划者的方向要**进事件流**（role=planner）——"
        "只在后台跑一下、界面上看不到，那不叫接入",
        'role="planner"' in _rt43, "规划者的话没进流")
    chk("★★★ **界面首轮**也要带档位参数（2026-10-31 用户报「L2 里没有规划者」）——"
        "点「新对话」后的第一句话走的是 `_continue` 的 fresh 分支，"
        "它原来漏了 `_crew_args`，于是接口建任务有规划者、界面点出来的没有",
        '"--trace", str(d / "trace.jsonl")] + _crew_args(crew)' in _sv43,
        "界面首轮仍不带档位参数")
    chk("★★ 模型档案用 `plan`，**没配就借用执行者的**（兜底在 provider 里）——"
        "用户原话「能把执行者的 key 借用过去吗」。"
        "借用是兜底，不是把规划者永远绑在执行者的模型上",
        '"--provider", "plan"' in _rt43, "没用 plan 档案")

    # ═══════════════════ d209：参数错误不该升级成人工授权（2026-10-30）════════════
    # 真实案例：执行者把 run_check 的 cmd 写成字符串化数组。格式错误本该退回给模型改，
    # 却被当成白名单拦截，连续两次「允许这一次」都原样失败，任务永远交不了。
    from loop.tools import _run_check as _run_check_invalid
    _bad_cmd = _run_check_invalid('["python", "-m", "pytest", "--version"]',
                                  root=str(ROOT / "demo" / "price"))
    chk("★★★ 字符串化数组是**参数格式错误**，不是安全授权：要退回给模型改，"
        "不能 needs_human，更不能让人反复点「允许这一次」",
        _bad_cmd.get("ok") is False and not _bad_cmd.get("needs_human"),
        str(_bad_cmd)[:400])
    _denied_cmd = _run_check_invalid(["definitely-not-a-real-command", "--version"],
                                     root=str(ROOT / "demo" / "price"))
    chk("★★★ 真正的未知命令仍然要人工授权——修参数校验不能把白名单一起绕掉",
        _denied_cmd.get("ok") is False and _denied_cmd.get("needs_human") is True,
        str(_denied_cmd)[:400])
    _rt209 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★★ 规划只在**首次开工**跑一次——授权续跑若重新规划，会反复改方向、"
        "让执行者不断回到「先做什么」，而不是接着原来的活。"
        "唯一例外是**中断重开**（2026-10-31 插话链路）：它必须从规划者重新收揽",
        'getattr(a, "plan_first", False) and (not a.resume or _intr)' in _rt209,
        "续跑规划的条件不对")

    # ═══════════════════ d210：trusted 不再为只读检查请求授权（2026-10-30）════════
    # 用户选择「trusted 下日常只读检查不请求授权，未知命令自动执行，
    # 但仍阻止密钥和不可逆动作」。统计此前 40 个会话的 7 次停点，全部来自
    # run_check 的只读白名单，权限档本身一次都没拦过。
    from loop.tools import _run_check as _rc210, default_registry as _dr210
    from loop.runcheck import verdict as _rv210
    _root210 = ROOT / "demo" / "price"
    _unknown210 = _rc210(["definitely-not-a-real-command", "--version"],
                         root=str(_root210), policy_mode="trusted")
    chk("★★★ trusted 下**未知命令不再请求授权**，直接执行并把真实结果退回模型——"
        "这是此前反复弹窗的第一大来源，而权限档本身从没拦过它",
        not _unknown210.get("needs_human") and _unknown210.get("ok") is False,
        str(_unknown210)[:400])
    _out210 = _rc210(["ls", "../.."], root=str(_root210), policy_mode="trusted")
    _ws210 = _rc210(["ls", "../.."], root=str(_root210), policy_mode="workspace")
    chk("★★★ trusted 下**工作区外只读**与 read_file 一致：可执行；workspace 仍然请求授权——"
        "同一能力不能一条工具允许、另一条工具拦",
        _out210.get("ok") is True and _ws210.get("needs_human") is True,
        "trusted=%s workspace=%s" % (str(_out210)[:160], str(_ws210)[:160]))
    _py210 = _rc210(["python", "-c", "print(1)"], root=str(_root210),
                    policy_mode="trusted")
    chk("★★★ trusted 下 `python -c` 这类不可预审的命令也直接执行——"
        "trusted 的含义就是不把「没法预审」当成「必须问人」",
        _py210.get("ok") is True, str(_py210)[:300])
    _sec210 = _rc210(["cat", "~/.ssh/id_rsa"], root=str(_root210),
                     policy_mode="trusted")
    _rm210 = _rc210(["rm", "price.py"], root=str(_root210), policy_mode="trusted")
    chk("★★★ 但**凭据和删除仍然硬拒，且不弹授权**——trusted 降低的是打扰，不是底线",
        not _sec210.get("needs_human") and _sec210.get("ok") is False
        and not _rm210.get("needs_human") and _rm210.get("ok") is False,
        "secret=%s rm=%s" % (str(_sec210)[:180], str(_rm210)[:180]))
    _rel210 = _rv210(["definitely-not-a-real-command"], root=str(_root210), relaxed=True)
    _hard210 = _rv210(["cat", "~/.ssh/id_rsa"], root=str(_root210), relaxed=True)
    chk("★★ 放行口径由 `runcheck.verdict(relaxed=True)` 统一表达：未知命令 ok，"
        "凭据路径 hard_deny；不能靠工具层散落的 if 各判一套",
        _rel210.get("ok") is True and _hard210.get("hard_deny") is True,
        "relaxed=%s hard=%s" % (str(_rel210)[:160], str(_hard210)[:160]))
    _del210 = _rc210(["python", "-c", "import os; os.remove('price.py')"],
                     root=str(_root210), policy_mode="trusted")
    chk("★★★ trusted 放行不可预审的代码，但仍要**扫改世界动作**——"
        "`python -c` 里的 remove/rmtree 必须硬拒，且不弹授权",
        _del210.get("ok") is False and not _del210.get("needs_human"),
        str(_del210)[:300])
    _reg210 = _dr210(ROOT, policy_mode="trusted")
    _tool210 = _reg210.get("run_check")
    _wire210 = _tool210.fn(cmd=["python", "-c", "print(1)"]) if _tool210 else {}
    chk("★★★ 权限档要**真的接到工具闭包上**——否则配置写对了、行为还是旧口径",
        _wire210.get("ok") is True, str(_wire210)[:300])
    _rt210 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★★ 任务启动时把当前权限档传给工具——只改 verdict 不接线等于没改",
        "policy_mode=a.policy" in _rt210, "run-task 没传权限档")

    # ═══════════════════ d211：trusted 下脚本冒烟不再请求授权（2026-10-30）════════
    # 千行工程任务的真实停点：`_smoke.py` 只是本地 HTTP 冒烟测试，脚本扫描看到
    # `http.client` / `subprocess` 就要求人工确认，整轮停住。trusted 下应只保留路径底线。
    import tempfile as _tf211
    import shutil as _sh211
    from loop import sandbox_rules as _sb211
    _probe_dir211 = Path(_tf211.mkdtemp(dir=str(ROOT)))
    _probe211 = _probe_dir211 / "probe_smoke.py"
    _probe211.write_text("import subprocess\nprint('ok')\n", encoding="utf-8")
    _ask211 = _sb211.gate_script(_probe211, _probe_dir211, relaxed=False)
    _ok211 = _sb211.gate_script(_probe211, _probe_dir211, relaxed=True)
    chk("★★★ trusted 下脚本里的本地 HTTP/子进程不再请求授权；低权限档仍照旧——"
        "否则正常开发里的冒烟脚本会把整轮任务停住",
        bool(_ask211 and _ask211.get("needs_human")) and _ok211 is None,
        "workspace=%s trusted=%s" % (str(_ask211)[:180], str(_ok211)[:180]))
    _tools211 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    chk("★★★ `run_script` 必须把权限档传到 `gate_script`——只改脚本闸不接线，"
        "脚本冒烟仍会弹授权",
        "gate_script(rp, root," in _tools211 and "policy_mode=policy_mode" in _tools211,
        "run_script 没接权限档")
    _sh211.rmtree(_probe_dir211, ignore_errors=True)

    # d213 子目录编辑和取证。
    _src213 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    # 规划提示词不能把「完整交付」主动缩成骨架；这是首轮只交 501 骨架的源头。
    _pl213 = (ROOT / "bin" / "plan.py").read_text(encoding="utf-8")
    chk("★★ 完整交付任务不许被规划者擅自缩成「骨架/最小竖切/其余留空壳」",
        "不要擅自把它缩成" in _pl213 and "完整状态" in _pl213, "规划提示词仍在鼓励缩范围")

    # 子目录工作区没有 bin/swap.py：必须自动关镜像，否则 edit_file 永远先失败。
    _ns_m = {"Path": Path, "APP": ROOT}
    _mirror_fn = next(node for node in ast.parse(_src213).body
                      if isinstance(node, ast.FunctionDef) and node.name == "_mirror_disabled")
    exec(ast.get_source_segment(_src213, _mirror_fn), _ns_m)
    _mf = _ns_m["_mirror_disabled"]
    chk("★★★ 程序根保持镜像；子目录工作区与 job 模式自动关镜像（编辑链不再断）",
        _mf(ROOT, False) is False and _mf(ROOT / "demo", False) is True
        and _mf(ROOT, True) is True,
        "%s %s %s" % (_mf(ROOT, False), _mf(ROOT / "demo", False), _mf(ROOT, True)))

    chk("★★ 测试者的只读副本允许安全的 python -c 取证（写动作仍由扫描器硬拒）",
        "set_allow_inline(True)" in (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
        and "hard_deny" in (ROOT / "loop" / "runcheck.py").read_text(encoding="utf-8"),
        "测试者仍算不出精确测试数")

    # ═══════════════════ d214：千行工程实测暴露的四条链路断点（2026-10-30 第二次实测）═══
    # 这一轮任务是一个独立的分层 Web 工具（算法 + SQLite + HTTP + 前端），
    # 12 分半、74 轮、106 次工具调用。四个断点都来自它的真实失败流水，不是设想：
    #   ① 同一文件连改两处，第二次必被判「读完变过」→ 模型每次都要重读一遍
    #   ② Windows 自带命令吐 GBK，解成乱码 → 模型看到一串 �，那次调用等于白跑
    #   ③ 模型把 ["python3","-m","unittest"] 整个塞进字符串传进来，一次任务犯 5 次
    #   ④ 测试者的只读脚本被当成「一个文件路径」去查规则 → 数行数也要停下来问人
    group("=== d214 千行工程实测：四处链路断点 ===")

    print("  ── ① 改完要刷新读取指纹：同一文件连改两处不该被拦 ──")
    import tempfile as _tf214
    import subprocess as _sp214
    from loop.tools import default_registry as _dr214
    from loop.tools import _run_check as _rc214
    from loop import runcheck as RC214
    _d214 = Path(_tf214.mkdtemp(prefix="d214-"))
    _f214 = _d214 / "mod.py"
    _f214.write_text("x = 1\ny = 2\nz = 3\n", encoding="utf-8")
    _reg214 = _dr214(_d214, no_stage=True)      # 无镜像档（子目录工程就是这一档）
    _reg214.get("read_file")({"path": str(_f214)})
    _e1 = _reg214.get("edit_file")({"path": str(_f214), "old_string": "x = 1",
                                    "new_string": "x = 11"})
    _e2 = _reg214.get("edit_file")({"path": str(_f214), "old_string": "y = 2",
                                    "new_string": "y = 22"})
    _e3 = _reg214.get("edit_file")({"path": str(_f214), "old_string": "z = 3",
                                    "new_string": "z = 33"})
    chk("★★★ 读一次、连改三处都要过 —— 不刷新指纹的话第二处必被判「变过」，"
        "实测一次任务里 21 次失败有 5 次是它",
        all(e.get("ok") for e in (_e1, _e2, _e3)),
        str([(e.get("ok"), (e.get("error") or "")[:40]) for e in (_e1, _e2, _e3)]))
    chk("★★ 三处都真的落到文件里（不是只回了个 ok）",
        _f214.read_text(encoding="utf-8").replace("\r", "") == "x = 11\ny = 22\nz = 33\n",
        repr(_f214.read_text(encoding="utf-8"))[:60])
    _u214 = _d214 / "unread.py"
    _u214.write_text("a\n", encoding="utf-8")
    _eu214 = _reg214.get("edit_file")({"path": str(_u214), "old_string": "a",
                                       "new_string": "b"})
    chk("★★★ 这道门没被放宽：存在但没读过的文件仍然改不了",
        _eu214.get("ok") is False and "必须先读" in (_eu214.get("error") or ""),
        (_eu214.get("error") or "")[:60])

    print("  ── ② 命令输出不是 UTF-8 时要能认出来，不能给模型一串替换符 ──")
    _g214 = _d214 / "emit_gbk.py"
    _g214.write_text("# -*- coding: utf-8 -*-\n"
                     "import sys\n"
                     "sys.stdout.buffer.write('找不到文件 - *.md\\n'.encode('gbk'))\n"
                     "sys.stdout.buffer.flush()\n", encoding="utf-8")
    _r214 = _rc214(["python3", str(_g214)], root=_d214)
    chk("★★★ Windows 自带命令的 GBK 输出要解成中文，不能变成 � ——"
        "实测模型读到的是一串替换符，那条调用白跑",
        "\ufffd" not in (_r214.get("out") or "")
        and "找不到文件" in (_r214.get("out") or ""),
        repr((_r214.get("out") or ""))[:60])

    print("  ── ③ cmd 被写成字符串化的数组：能解析就直接跑，不要退回去让它重说 ──")
    _s214 = _rc214('["python3", "-c", "print(6*7)"]', root=_d214, policy_mode="trusted")
    chk("★★★ 字符串化的数组要自动还原成 argv 并照常跑全部闸 ——"
        "这条提示每次都是对的，模型照样犯了 5 次",
        _s214.get("ok") is True and (str(_s214.get("out") or "")).strip() == "42",
        "ok=%s out=%r err=%r" % (_s214.get("ok"), _s214.get("out"),
                                 (_s214.get("error") or "")[:40]))
    _bad214 = _rc214(['python3', '-c', "op" + "en('x','w').write('x')"],
                     root=_d214, policy_mode="trusted")
    chk("★★★ 归一化不等于放行：改世界的内联代码仍然硬拒，且不弹授权",
        _bad214.get("ok") is False and _bad214.get("needs_human") is not True,
        str(_bad214.get("error"))[:60])

    print("  ── ④ -c 后面那一格是代码，不是路径 ──")
    _ro214 = ("import pathlib\n"
              "files = ['mod.py', 'emit_gbk.py']\n"
              "n = 0\n"
              "for f in files:\n"
              "    p = pathlib.Path(f)\n"
              "    if p.is_file():\n"
              "        n += sum(1 for l in p.read_text(encoding='utf-8').splitlines() if l.strip())\n"
              "print('LINES', n)\n")
    RC214.set_allow_inline(True)
    try:
        _rev214 = _rc214(["python3", "-c", _ro214], root=_d214)
    finally:
        RC214.set_allow_inline(False)
    chk("★★★ 测试者的只读脚本不能因为「整段代码被当成一个文件路径」而停下来问人 ——"
        "实测它数一次行数就被拦了一次",
        _rev214.get("ok") is True
        and not (_rev214.get("needs_human") or _rev214.get("blocked_by")),
        "ok=%s blocked_by=%s err=%r" % (_rev214.get("ok"), _rev214.get("blocked_by"),
                                        (_rev214.get("error") or "")[:60]))
    _cred214 = "print(op" + "en(r'C:/Users/Administrator/.ssh/id_rsa').read())"
    _cv214 = _rc214(["python3", "-c", _cred214], root=_d214)
    chk("★★★ 但凭据底线照旧：内联代码里去读私钥仍然硬拒（跳过路径规则不等于放过内容）",
        _cv214.get("ok") is False and "硬规则拒绝" in (_cv214.get("error") or ""),
        str(_cv214.get("error"))[:70])
    shutil.rmtree(_d214, ignore_errors=True)

    print("  ── ⑤ 索引库不能只增不减（临时副本每来一个就多一个）──")
    import os as _os214
    import time as _tm214
    from loop import index as IX214
    _ixd = Path(_tf214.mkdtemp(prefix="d214-ix-"))
    _ix_old = _os214.environ.get("HARNESS_INDEX_DIR")
    _os214.environ["HARNESS_INDEX_DIR"] = str(_ixd)
    try:
        _ra = Path(_tf214.mkdtemp(prefix="d214-root-gone-"))
        _rb = Path(_tf214.mkdtemp(prefix="d214-root-live-"))
        (_ra / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        (_rb / "b.py").write_text("x = 2\n", encoding="utf-8")
        IX214.build(str(_ra)), IX214.build(str(_rb))
        _dbA, _dbB = IX214.db_path(_ra), IX214.db_path(_rb)
        shutil.rmtree(_ra, ignore_errors=True)          # 副本用完就删，库留下来
        _oldt = _tm214.time() - 7200
        _os214.utime(_dbA, (_oldt, _oldt))
        IX214._PRUNE_AT[0] = 0.0
        _pr = IX214.prune(keep=_rb)
        chk("★★★ 建它的目录已经不在了的索引库要回收 —— 实测一轮任务就新增十几个库，"
            "一天下来 25 个 / 230MB",
            not _dbA.exists() and len(_pr.get("removed") or []) == 1, str(_pr)[:100])
        chk("★★ 现役工作区的库不能删（否则每次搜索都要重建）",
            _dbB.exists(), "把在用的库删了")
        chk("★★ 认不出来的旧库不动 —— 没有 root 记录的库留着，不猜",
            IX214.prune.__doc__ is not None and "认不出来就留着" in (IX214.prune.__doc__ or ""),
            "回收变成盲删")
    finally:
        if _ix_old is None:
            _os214.environ.pop("HARNESS_INDEX_DIR", None)
        else:
            _os214.environ["HARNESS_INDEX_DIR"] = _ix_old
        shutil.rmtree(_ixd, ignore_errors=True)

    group("=== d215 模型档案删除后清理角色选择 ===")
    _md = (ROOT / "loop" / "models.py").read_text(encoding="utf-8")
    chk("★★ 删掉正在用的档案要清掉**所有角色**的选择（加了规划者之后不能只清两个）",
        "for role in ROLES:" in _md, "会留下悬空的规划者选择")

    group("=== d216 暂停/插话：执行步边界 → 收揽进度 → 继续 ===")
    # 现行发送以 steer 调整要求；旧会话停止仍接收同一种执行步边界信号。
    _rt216 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    _sv216 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    _wb216 = (ROOT / "loop" / "workbench.py").read_text(encoding="utf-8")
    chk("★★★ 现行插话保存待办后请求执行步边界，旧会话停止也保留边界暂停",
        'kind = "interrupt" if mode == "steer" else "say"' in _wb216
        and 'sv._queue_pending(d, proc, kind, request)' in _wb216
        and 'control.request_stop(d, why="工作台用户调整要求", after_turn=True)' in _wb216
        and '_queue_pending(d, proc, "pause", _req)' in _sv216
        and "def _run_pending" in _sv216,
        "缺少当前插话或旧会话停止的步边界请求")
    chk("★★★ 执行步内部与轮次边界使用不同停止回调；测试者也走同一边界",
        "should_stop_step=lambda: _stop[\"v\"] or _watch.immediate()" in _rt216
        and "_stop_step = should_stop_step if should_stop_step is not None else should_stop"
            in (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
        and "HARNESS_CONTROL" in _rt216
        and "class _StepPaused" in (ROOT / "bin" / "review.py").read_text(encoding="utf-8"),
        "执行步仍会被截断，或测试者要跑完整个角色循环")
    chk("★★★ 已排队的会话续接等待前一轮自然退出，无等待上限",
        "lambda: _run_pending(d), limit=None" in _sv216
        and "proc.wait() if limit is None else proc.wait(timeout=limit)" in _sv216,
        "续接仍有超时或没有等待原进程退出")
    chk("★★★ 中断重开要**重新收揽**（普通续跑才不重新规划，唯独它例外）",
        "and (not a.resume or _intr)" in _rt216, "中断后仍按旧靶子跑")
    chk("★★★ 中断材料**只生效一次**（否则每句续聊都会被当成中断重开）",
        "interrupt.used.json" in _rt216, "材料消费后没有作废")
    chk("★★★ 最终答复要**整合**中断前后，而不是把两段拼起来",
        "整合成一段完整的话" in _rt216 and "def _interrupt_context" in _rt216,
        "只是拼接")
    # 行为验证：后台等待时收到 timeout=None；旧轮没结束之前不重开，结束后才执行。
    try:
        _iw216 = subprocess.run([sys.executable, "-c", r"""
import pathlib, tempfile, threading
import bin.server as SV
p = type('P', (), {})()
p.timeout = 'not-called'
started, release, done = threading.Event(), threading.Event(), threading.Event()
def wait(timeout=None):
    p.timeout = timeout
    started.set()
    release.wait(2)
    return 0
p.wait = wait
d = pathlib.Path(tempfile.mkdtemp()) / 'session'
d.mkdir(parents=True)
SV._queue_after(d, p, done.set, limit=None)
assert started.wait(1), '没有进入等待'
print('NO_TIMEOUT', p.timeout is None)
print('STILL_WAITING', not done.is_set())
release.set()
print('CONTINUED_AFTER_FINISH', done.wait(2))
"""], cwd=str(ROOT), capture_output=True, timeout=30,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _iwo216 = (_iw216.stdout or b"").decode("utf-8", "replace")
        _iwe216 = (_iw216.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_iw216:
        _iw216, _iwo216, _iwe216 = None, "", "%s: %s" % (type(_e_iw216).__name__, _e_iw216)
    chk("★★★ 行为验证：等待期间不重开；旧轮完成后才继续，且 wait 没收到超时值",
        _iw216 is not None and _iw216.returncode == 0
        and all(x in _iwo216 for x in
                ("NO_TIMEOUT True", "STILL_WAITING True", "CONTINUED_AFTER_FINISH True")),
        (_iwe216 or _iwo216)[-400:])
    try:
        _sb216 = subprocess.run([sys.executable, str(ROOT / "tools" / "verify-step-boundary.py")],
                                cwd=str(ROOT), capture_output=True, timeout=60,
                                env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _sbo216 = (_sb216.stdout or b"").decode("utf-8", "replace")
        _sbe216 = (_sb216.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_sb216:
        _sb216, _sbo216, _sbe216 = None, "", "%s: %s" % (type(_e_sb216).__name__, _e_sb216)
    chk("★★★ 行为验证：执行者和测试者都收完当前步，并在下一执行步前暂停",
        _sb216 is not None and _sb216.returncode == 0
        and "执行步边界行为验收：全部通过" in _sbo216,
        (_sbe216 or _sbo216)[-500:])

    group("=== d217 发布缺口：服务复用 / 队列恢复 / L4 / 注入防护 ===")
    _sv217 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    _rt217 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    _mj217 = (ROOT / "desktop" / "main.js").read_text(encoding="utf-8")
    _mcp217 = (ROOT / "loop" / "mcp.py").read_text(encoding="utf-8")
    chk("★★★ 桌面端先复用健康服务，不再重复启动后以退出码 2 退出",
        "function probeExisting" in _mj217 and "probeExisting(already" in _mj217
        and "复用已在运行的 harness 服务" in _mj217, "仍在重复启动服务")
    chk("★★★ 暂停/插话请求先落盘、原子认领、启动时恢复；加锁早于恢复材料消费",
        all(x in _sv217 for x in ("PENDING_NAME", "def _claim_pending",
                                  "def _recover_pending", "_recover_pending()"))
        and _rt217.index("_lease = Lease") < _rt217.index("if a.resume:"),
        "重启仍会丢待办或重复起任务")
    _archive217 = (ROOT / "loop" / "legacy_job_archive.py").read_text(encoding="utf-8")
    chk("★★★ 旧 L4 后端保留每轮正文、测试记录和增量事件",
        all(x in _archive217 for x in ("def round_events", '"tester_md": _read_text',
                                       '"out": _read_text', '"active_round": self._active_round')),
        "旧 L4 服务缺少轮次材料")

    chk("★★★ 外部工具说明与返回按不可信内容清洗，MCP 检查故障 fail-closed",
        "_schema_clean" in _mcp217 and "MCP 安全检查失败，已拒绝调用" in _mcp217
        and "_HIDDEN" in (ROOT / "loop" / "neutralize.py").read_text(encoding="utf-8"),
        "仍有投毒文本直进模型或检查失败放行")

    _wt_claims = (ROOT / "loop" / "claims.py").read_text(encoding="utf-8")
    _wt_tools = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    _wt_loop = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    _wt_srv = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")

    _wt_block = _wt_tools.split("def _cross_block", 1)[-1].split("def _share_keys", 1)[0]
    _wt_job = (ROOT / "bin" / "job.py").read_text(encoding="utf-8")
    _wt_plan = (ROOT / "bin" / "plan.py").read_text(encoding="utf-8")
    _wt_contract = (ROOT / "bin" / "contract.py").read_text(encoding="utf-8")
    _wt_mandate = (ROOT / "loop" / "mandate.py").read_text(encoding="utf-8")
    _wt_paged = (ROOT / "loop" / "paged.py").read_text(encoding="utf-8")
    _wt_gflow = (ROOT / "bin" / "gflow.py").read_text(encoding="utf-8")

    chk("★★★ Git 合并/推送必须走安全入口（gflow）：冲突停下来给人看，不替人解",
        "_rebase_or_stop" in _wt_gflow and "--force-with-lease" in _wt_gflow
        and "bin/gflow.py" in _wt_tools,
        "agent 仍能直接拼 rebase / push 并自己猜哪边对")

    chk("★★★ 读协议统一：分页 next_offset、截断带原长与读指针、读不到的 id 不出现",
        "def page" in _wt_paged and "def clip" in _wt_paged and "def visible" in _wt_paged
        and "next_offset" in _wt_srv and "next_offset" in _wt_tools
        and "hidden" in _wt_tools,
        "各处读取仍然各说各话，或把读不到的 id 摆出来让模型去追")

    chk("★★★ L4 续跑前重新校验授权（mandate）：契约变 / 范围扩大不许拿旧锁接着跑",
        "MD.issue" in _wt_contract and "MD.check" in _wt_job
        and "strength" in _wt_mandate and "范围扩大" in _wt_mandate
        and "inferred" in _wt_job,
        "锁过一次就能给任何契约、任何范围背书")

    chk("★★★ L4 每轮派发有硬上限（focus_max 默认 1），多挑的留到下一轮",
        "_cap_focus" in _wt_job and "deferred" in _wt_job and "focus_max" in _wt_job,
        "规划者仍能一轮派多条 —— 任务书写「一轮一个」拦不住它")

    chk("★★★ Git 模板仍可通过服务配置",
        "def _gflow_config" in _wt_srv and "def _gflow_config_save" in _wt_srv,
        "缺少 Git 模板配置接口")

    chk("★★★ 旧 L4 规划区分暂缓和非法任务编号",
        "_clean_declined" in _wt_job and "_prev_declined" in _wt_job
        and "declined" in _wt_plan and "prev_declined" in _wt_plan,
        "后端缺少暂缓条目记录")

    chk("★★★ 跨委托的文件争用：先警告、再执意就拦那一次写，但不停任务、不要人授权 —— "
        "lease 只防「同一会话跑两遍」，两个委托改同一个文件谁都不报错",
        "_cross_check" in _wt_tools and "_cross_block" in _wt_tools
        and "_cross_cmd_check" in _wt_tools
        and "needs_human" not in _wt_block
        and "_take_notices" in _wt_loop and "notices" in _wt_loop
        and "_watchtower_start" in _wt_srv and "watch.jsonl" in _wt_srv
        and "yield_path" in _wt_claims and "record_block" in _wt_claims
        and "ts_of" in _wt_claims,
        "两个委托改同一个文件仍然无人知晓，或者一拦就把任务停住等人")

    for _name217, _script217, _mark217 in [
        ("队列重启恢复", "verify-pending-recovery.py", "等待队列恢复行为验收：全部通过"),
        ("L4 多轮流程", "verify-l4-flow.py", "L4 流程行为验收：全部通过"),
        ("注入与 MCP 防护", "verify-injection-guards.py", "注入防护行为验收：全部通过"),
        ("跨委托争用观察", "verify-watchtower.py", "观察哨行为验收：全部通过"),
        ("规划者 declined", "verify-declined.py", "declined 行为验收：全部通过"),
        ("L4 授权重校验", "verify-mandate.py", "mandate 行为验收：全部通过"),
        ("统一读协议", "verify-paged.py", "读协议行为验收：全部通过"),
        ("每轮派发上限", "verify-focus-cap.py", "focus 上限行为验收：全部通过"),
        ("安全 Git 工作流", "verify-gflow.py", "gflow 行为验收：全部通过"),
        ("L4 运行中插话", "verify-l4-say.py", "L4 插话行为验收：全部通过"),
    ]:
        try:
            _pr217 = subprocess.run([sys.executable, str(ROOT / "tools" / _script217)],
                                    cwd=str(ROOT), capture_output=True, timeout=180,
                                    env={**os.environ, "PYTHONIOENCODING": "utf-8"})
            _out217 = (_pr217.stdout or b"").decode("utf-8", "replace")
            _err217 = (_pr217.stderr or b"").decode("utf-8", "replace")
        except Exception as _e217:
            _pr217, _out217, _err217 = None, "", "%s: %s" % (type(_e217).__name__, _e217)
        chk("★★★ 行为验证：" + _name217,
            _pr217 is not None and _pr217.returncode == 0 and _mark217 in _out217,
            (_err217 or _out217)[-500:])
