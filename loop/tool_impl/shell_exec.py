#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""命令检查与脚本执行层：只读校验、进程树安全终止、静默超时看门狗与 Windows 同名命令提示。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

from .. import leaks as _LKS
from .. import settings as SET
from ..core_runtime import tool_python
from .core import STOP, _BUSY, _DANGEROUS, _bytes_in
from .describe import describe
from .fs_ops import _cross_cmd_check

def _tools_mod():
    mod = sys.modules.get("loop.tools")
    return mod if mod is not None else sys.modules[__name__]

# 脚本后缀 → 用什么解释器。（None = 用当前这个 python 进程的解释器）
# ★ 一份映射，三处用：run_script 执行、run_script 报摘要、本我复跑。
#   两处各写一份的后果不是报错，是"跑的是 .sh、复跑却用 python"——白跑一次，
#   而本我会据此说"复跑失败"（它准确描述了自己看到的东西，错的是我们给的命令）。
_EXEC_PRE = {
    ".py": None,
    ".sh": ["bash"], ".bash": ["bash"],
    ".bat": ["cmd", "/c"], ".cmd": ["cmd", "/c"],
    ".js": ["node"], ".cjs": ["node"], ".mjs": ["node"],
}


def _exec_prefix(suf: str, py: str = "") -> list | None:
    """这个后缀该用什么前缀去跑；不认识的返回 None。"""
    if suf not in _EXEC_PRE:
        return None
    pre = _EXEC_PRE[suf]
    return [py or tool_python()] if pre is None else list(pre)


def recheck_argv(ev: dict, repo_root: Path, py: str = "") -> list | None:
    """把一条**执行类动作**还原成"能原样重跑的那条命令"。

    给本我的并行观察者用（`live.py` 的 `_last_check`）：它要"自己跑一遍核实"，
    而这件事的前提是**跑的是同一条命令** —— 不同一条，两次结果不可比。

    ★★ 为什么不只认 run_check（2026-10-26 修的缺口）：
      原来 `live.py` 里写死 `if r.get("tool") == "run_check"`，于是加了 run_script 之后，
      用它跑的检查一条都进不了复跑队列 —— **两种执行工具，只有一种能被复跑**。
      补的时候不能只补一个工具名，否则下一个工具又要来补一次。
      ⇒ 判断标准改成"它有没有一条能重跑的命令"，而不是"它叫什么名字"。

    ★ 还原不出来就返回 None（调用方会退化成"只记 dirty"），**不硬凑**：
      凑一条错的命令去跑，比不复跑更糟 —— 那会给本我一条假的失败证据。
    """
    name = ev.get("tool")
    a = ev.get("args") or {}
    if name == "run_check":
        c = a.get("cmd")
        if not c:
            return None
        return [str(x) for x in c] if isinstance(c, (list, tuple)) else [str(c)]
    if name == "run_script":
        s = str(a.get("script") or "").strip()
        if not s:
            return None
        p = Path(s)
        if not p.is_absolute():
            p = Path(repo_root) / p
        try:
            rp = p.resolve()
        except OSError:
            return None
        pre = _exec_prefix(rp.suffix.lower(), py)
        if not pre:
            return None
        return pre + [str(rp)] + [str(x) for x in (a.get("args") or [])]
    if name == "run_acceptance":
        p = Path(repo_root) / "bin" / "accept.py"
        if p.exists():
            return [_exec_prefix(".py", py)[0], str(p)]
    return None


def _skills_list(repo_root: Path) -> dict:
    from .. import skills as SK
    items = [i for i in SK.scan(repo_root) if i.get('modelInvocable',True) and not i.get('unsupported')]
    if not items:
        return {"ok": True, "skills": [],
                "note": "本机还没装技能。技能包的压缩包可以直接拖进输入区安装。"}
    return {"ok": True,
            "skills": [{"name": i["name"], "desc": i["desc"], "level": i["level"]}
                       for i in items]}


def _skills_load(name: str, repo_root: Path, offset=0, source_token=None) -> dict:
    from .. import skills as SK
    r = SK.load(name, repo_root, offset, expected_source=source_token)
    if r.get("ok"):
        r["summary"] = "读技能 " + r["name"]
    return r


def _mk_run_script(repo_root: Path, py: str, policy_mode: str = ""):
    """造一个**结构化的"跑脚本"工具**。

    ★★ 为什么要它（2026-10-26，用户问「能否往结构化工具参数靠齐」）：
      `run_check` 收的是一条任意 shell 命令，语义全在字符串里 ——
      界面想写"运行校验：accept.py"只能靠正则猜，猜不出就写"python 脚本"。
      而"跑仓库里的某个脚本"这件事**本来就有结构**：脚本路径 + 参数数组。
      给它一个自己的入口，模型就不必把 `[python, bin/accept.py, --slow]`
      拼成一条字符串 —— 摘要因此从"猜的"变成"读的"。
    ★ 它不取代 run_check：有些检查就是一条复杂 shell（管道、找文件、拼参数），
      那种情况仍然用 run_check。这里给的是**常用那条路的直路**。
    """
    root = repo_root.resolve()

    def _run_script(script: str = "", args=None,
                    timeout: float | None = None, **_kw) -> dict:
        s = str(script or "").strip()
        if not s:
            return {"ok": False, "error": "要说清跑哪个脚本（相对仓库根，如 bin/accept.py）"}
        p = Path(s)
        if not p.is_absolute():
            p = root / p
        try:
            rp = p.resolve()
        except OSError:
            return {"ok": False, "error": "路径解析失败：%s" % s}
        # ★ 只跑仓库里的脚本。这一条不是洁癖：`run_check` 至少还有命令黑名单兜着，
        #   而"跑一个任意路径的 .py"等于执行任意代码 —— 那是另一类权限。
        try:
            rp.relative_to(root)
        except ValueError:
            return {"ok": False,
                    "error": "只跑仓库内的脚本：%s 不在 %s 下" % (rp, root),
                    # ★ 说清"仓库根在哪、该传什么"（2026-10-30 实测：agent 连试三次
                    #   错误的相对路径 —— 报错只说了"不在 X 下"，它不知道 X 是什么）。
                    "hint": "仓库根是 %s。script 要写**相对仓库根**的路径（例：bin/swap.py），"
                            "不是相对你当前目录。确实需要在外面跑，请人来做。" % root}
        if not rp.exists():
            return {"ok": False, "error": "没有这个文件：%s" % rp,
                    "hint": "先确认路径（相对仓库根，比如 bin/accept.py）。"}
        extra = [str(x) for x in (args or [])]
        pre = _exec_prefix(rp.suffix.lower(), py)
        if not pre:
            return {"ok": False,
                    "error": "不认识这种脚本：%s" % (rp.suffix or "(无后缀)"),
                    "hint": "支持 .py / .sh / .bat / .js；其它用 run_check。"}
        # ★ 沙箱决策层（2026-10-26）：**跑之前**看这个脚本要干什么。
        #   顺序：路径规则 → 脚本内容扫描 → 放行/问人。
        #   命中就返回 `needs_human`，主循环整轮停下等人 —— 不是悄悄拒掉。
        from .. import sandbox_rules as SBR
        # trusted：脚本里的联网/子进程不再请求人工许可；路径底线仍然硬拒。
        _g = SBR.gate_script(rp, root,
                             relaxed=str(policy_mode or "").lower() == "trusted")
        if _g is not None:
            _g.setdefault("script", str(rp))
            return _g
        # ★ Python 脚本加 `-u`（2026-10-28）：管道里默认是**块缓冲**，可能几十秒一个字节都不吐。
        #   而现在的判据是"多久没有输出"—— 缓冲会把"它活着"伪装成"它卡死了"，
        #   然后我们就把一个正常跑着的验收杀掉。这条是静默判据能用的前提之一。
        if rp.suffix.lower() == ".py" and "-u" not in extra:
            pre = pre + ["-u"]
        cmd = pre + [str(rp)] + extra
        out = _run_check(cmd, timeout, root=root)
        if isinstance(out, dict):
            # 摘要由工具自己写：它知道自己是"用什么解释器跑哪个脚本"
            out["summary"] = describe("run_script", {"path": str(rp),
                                                     "args": extra})
            out["script"] = str(rp)
            out.setdefault("cmd", " ".join(cmd))
        return out

    return _run_script


def exec_readonly(cmd, timeout: float | None = None, skip_if_busy: bool = False,
                  root=None, stop=None) -> dict:
    """给**本我**用的受限执行器。

    ★ 为什么不另写一个：护栏要是两套，迟早不一致 —— 自我的 run_check 挡掉的命令，
      本我这边能跑，那"监督"就变成了一条绕过门禁的路。
      所以它就是 `_run_check` 本身：同样的动词黑名单、同样的 Popen 可中断、同样的超时。
    ★ 边界照抄那句话（2026-10-23 自我自己挑出来的）：**减少了，没消除**。
      ★ 2026-10-26 更正：那时说的"真正的解法是命令级审批，还没做"**已经做了** ——
      现在是三层：只读白名单（`runcheck.verdict`，`python -c` / `rm -rf` / `git push`
      实测全拒）→ 沙箱闸（参数里的路径）→ 一次性许可（人看过命令原文再点）。
      剩下没消除的是"白名单里的程序自己会干坏事"（比如 `pytest` 跑一个会写文件的用例）——
      那要靠执行层隔离，不靠这一层。
    """
    if skip_if_busy and _BUSY.is_set():
        # 自我正在跑命令 —— 本我退让。不排队（排队等于拖住自我），
        # 也不当成错误（这不是它的问题）。
        return {"ok": None, "rc": None, "skipped": True,
                "error": "自我正在跑命令，本我这次退让（不抢、不排队）"}
    return _run_check(cmd, timeout=timeout, root=root, stop=stop)


def _unbuffered(cmd):
    """给 `python <脚本>` 补一个 `-u`（2026-10-28）。

    ★ 为什么：命令输出走管道时 Python 默认**块缓冲** —— 一个正常跑着的脚本
      可能 30 秒一个字节都不吐，而现在的判据是"多久没有输出"。
      不补这一下，会把"活着"判成"卡死"然后杀掉。`run_script` 早就补了，
      但 `run_check` 是模型自己拼的命令（`["python","bin/x.py"]`），漏在外面。
    ★ 只认"解释器 + 脚本"这种形状：`-c` / `-m` 不动（它们本来就不该被当成脚本跑）。
    """
    try:
        if isinstance(cmd, (list, tuple)) and len(cmd) >= 2:
            base = str(cmd[0]).replace("\\", "/").rsplit("/", 1)[-1].lower()
            if base in ("python", "python.exe", "python3", "python3.exe") \
                    and not str(cmd[1]).startswith("-"):
                return [cmd[0], "-u"] + list(cmd[1:])
    except Exception:
        pass
    return cmd


def _run_check(cmd: list[str], timeout: float | None = None, root=None,
               stop=None, policy_mode: str = "") -> dict:
    """跑一条**只读**检查命令并回传退出码与输出。

    ★ 一个必须说清的边界（2026-10-23，自我在自述里自己挑出来的）：
      这个函数原来就是裸的 `subprocess.run`，命令想干什么就干什么 ——
      "只能跑检查类命令"只写在 description 里，**不是护栏**。
      ★ 2026-10-26 更正（原文写"命令级审批还没做"）：现在有了 ——
      可执行名白名单 → 参数白名单（`-c` 一律拒）→ 路径禁读 → 沙箱闸 → 一次性许可。
      实测：`python -c "import os;os.remove(1)"`、`rm -rf x`、`git push`、
      `cat C:/Windows/win.ini` 全部被 `runcheck.verdict` 拒。
      ⇒ 正确的说法变成：**命令的形状已经管住了，程序的行为还没管住**
      （`pytest` 里一个会写文件的用例照样跑）—— 那是执行层隔离的事，不是这一层。
      ★ trusted 档（2026-10-30）：未知命令、工作区外路径、`python -c` 不再请求
      人工授权；凭据、危险参数和改世界的内联代码仍硬拒，且没有「允许这一次」。

    ★★ 2026-10-24 改成 Popen 轮询 —— 理由是"暂停按下去要等很久"。
      原来用 `subprocess.run(timeout=120)`：整条命令阻塞在一个线程里，
      最长 120 秒（验收那种跑 130 秒的更长）。这段时间 **control.json 没人看**，
      于是界面上按了暂停，实际要等这条命令跑完才动 —— 实测就是这样。
      现在每 0.1 秒看一眼 STOP，收到就连子进程一起杀掉。
      ⇒ 能不能停，不再取决于工具跑多久。
    """
    # ★ 「数组被写成字符串」在这里直接吃掉（2026-10-30 千行工程实测）。
    #   模型把 `["python3","-m","unittest"]` 整个塞进一个字符串里传进来，
    #   一次任务里犯了 **5 次** —— 而权限层每次都给了一条**完全正确**的提示
    #   （"cmd 本身就要是数组"），它照样犯。说明能明确判定的意图不该退回去让人重说：
    #   这里解析成功后照常走后面全部门禁，安全性一点没变（仍是同一条 argv）。
    #   权限层那道「认出来并报错」保留着 —— 别的调用点绕过这里时仍会被明确告知。
    if isinstance(cmd, str):
        _s = cmd.strip()
        if _s.startswith("[") and _s.endswith("]"):
            try:
                _arr = json.loads(_s)
            except Exception:
                _arr = None
            if isinstance(_arr, list) and _arr and all(
                    isinstance(x, str) for x in _arr):
                cmd = _arr
    cmd = _unbuffered(cmd)
    flat = " ".join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
    # ⓪ **底线清单**（2026-10-26）：凭据/私钥这类，**连「批一次」都不给**。
    #   ★ 为什么必须在最前面（这是走查逮到的第二个洞）：
    #     白名单拒绝是"可以批一次"的（那是设计），而 `.ssh` 也在白名单的禁读名单里 ——
    #     于是"批一次"就能把 `cat ~/.ssh/id_ed25519` 放过去，底线形同虚设。
    #   ★ 只按 `read` 判：凭据类的 actions 含 read；系统目录只禁写（read 不命中），
    #     所以 `cat C:/Windows/win.ini` 不会被误伤。
    try:
        from .. import baseline as _BL0
        _parts0 = ([str(x) for x in cmd] if isinstance(cmd, (list, tuple))
                   else [str(cmd or "")])
        for _a0 in _parts0[1:]:
            _h0 = _BL0.hit("read", _a0, root)
            if _h0:
                _BL0.record(_h0, src="cmd")
                return {"ok": False, "rc": 126, "cmd": flat[:200],
                        "blocked_by": "baseline", "needs_human": False,
                        "error": _BL0.text(_h0),
                        "why": "底线清单里的东西，任何权限档都不放，"
                               "也没有「允许这一次」这个选项。",
                        "hint": "真要读，请人自己看；这条路径不经过我。"}
    except Exception:
        # 底线自己出错时**不能**因此放行 —— 落到下面的白名单（更严格那一侧）
        pass
    # ① **白名单**（2026-10-26）：可执行名 → 参数 → 路径，三层。不认识的默认不放。
    #    ★ 换成白名单的理由写在 `loop/runcheck.py` 顶上：黑名单只挡"想到的坏命令"。
    from .. import runcheck as RC
    try:
        _rc_cfg = SET.run_check()
    except Exception:
        _rc_cfg = {}
    # ★ trusted = 日常只读检查不再请求授权（2026-10-30 用户拍板）：
    #   未知命令、工作区外路径、`python -c` 这类「没核过」的东西放它跑；
    #   但凭据、项目禁令、不可逆动作仍在下面硬拦，且**不弹授权卡**。
    _trusted = str(policy_mode or "").strip().lower() == "trusted"
    _v = RC.verdict(cmd, root=root, cfg=_rc_cfg, relaxed=_trusted)
    # ★ 参数写错不是安全拦截（2026-10-30 真实案例）：模型把 cmd 写成了字符串化数组，
    #   原来这里照样发 needs_human，人点「允许这一次」后又原样执行、原样失败。
    #   这类结果要直接还给模型改格式；必须在核许可**之前**返回，否则还会白消耗一次许可。
    if not _v.get("ok") and _v.get("invalid_args"):
        return {"ok": False, "rc": 2, "cmd": flat[:200], "needs_human": False,
                "error": "run_check 参数格式错误：%s" % _v.get("why", ""),
                "hint": _v.get("hint") or "请修正 cmd 的格式后重试。"}
    # 硬拒绝没有「允许这一次」：提示模型换做法，不打断人。
    if not _v.get("ok") and _v.get("hard_deny"):
        return {"ok": False, "rc": 126, "cmd": flat[:200], "needs_human": False,
                "blocked_by": _v.get("blocked_by") or "baseline",
                "error": "这条命令被硬规则拒绝：%s" % _v.get("why", ""),
                "hint": _v.get("hint") or "这条没有一次性许可，换一个做法。"}
    # trusted：能放的已经在 verdict 里放过了；到这里还不行的，直接退回模型，
    # 不再生成 grant_sig，也不把整轮停下来等人。
    if not _v.get("ok") and _trusted:
        return {"ok": False, "rc": 126, "cmd": flat[:200], "needs_human": False,
                "error": "trusted 档仍不能跑：%s" % _v.get("why", ""),
                "hint": _v.get("hint") or "换一个做法；这一条没有一次性许可。"}
    # ★★ 白名单也认一次性许可（2026-10-26）：人批过的**这一条**可以跑一次。
    #   为什么值得开这个口：白名单再长也有不认识的东西（`npm run build`、
    #   某个厂商的只读 CLI）。没有这个口子，人只能去改 `extra_bins` ——
    #   而那是"永久允许"，代价比"就这一次"大得多。
    #   ★ 顺序：先算白名单结论，被拒了才去核许可 —— 反过来会把许可白白用掉。
    _g_ok = None
    if not _v.get("ok"):
        from .. import grants as _G0
        _sig0 = _G0.sig_cmd(cmd)
        if _G0.take(_sig0) is not None:
            _g_ok = _sig0
    if not _v.get("ok") and _g_ok is None:
        from .. import grants as _G0
        return {"ok": False, "rc": 126, "cmd": flat[:200],
                # 带上 needs_human：主循环会整轮停下问人，而不是让它换个写法硬试。
                "needs_human": True, "blocked_by": "whitelist",
                "grant_sig": _sig0, "grant_kind": "cmd",
                "label": _G0.label_for("cmd", cmd),
                "error": "这条命令不在只读白名单里：%s" % _v.get("why", ""),
                "why": "run_check 的定位是「只读核验」。白名单是默认拒绝的 ——"
                       "不是这条命令一定危险，而是它没被核过。",
                "hint": (_v.get("hint") or "换一条只读命令，或请人来做。")
                        + " 界面上的「允许这一次」可以只放行这一条；"
                          "命令行用 `python bin/grant.py allow`。",
                "cfg": _v.get("cfg", ""),
                "bin": _v.get("bin", "")}
    # ② 老的黑名单留着当**第二张网**：白名单管"命令是不是认识"，这张网管
    #    "认识的东西被拼出了怪写法"（`>` 重定向、`| tee`）。两张网都过才跑。
    #    ★ 但它只该在"用户自己拼字符串"时兜底；`run_check` 收的是数组，
    #      正常情况下不会触发。留着是因为删掉它没有收益，而留着没有成本。
    # ★★ 只看**命令位**，不扫整串参数（2026-10-30 千行工程实测）：
    #   `run_check` 收的是 argv，没有 shell。`grep -E 'GET|...|shutdown'`
    #   里的 `| shutdown` 只是正则文本，却被整串扫描当成「要关机」拦掉了。
    #   参数里的词不会变成命令；真正会执行的只有第一个 token。
    _head = (str(cmd[0]) if isinstance(cmd, (list, tuple)) and cmd else
             (str(cmd or "").strip().split() or [""])[0])
    _head = _head.replace("\\", "/").split("/")[-1].lower()
    for _suf in (".exe", ".cmd", ".bat", ".com"):
        if _head.endswith(_suf):
            _head = _head[:-len(_suf)]
    if _DANGEROUS.search(_head):
        return {"ok": False, "rc": 126,
                "error": "这条命令看着会改世界，run_check 只跑检查类命令。",
                "cmd": flat[:200],
                "why": "run_check 的定位是「只读核验」，不是「借它绕过权限」。",
                "hint": "真要改文件请走 write_file / edit_file（它们有镜像和四道门）。"
                        "真要跑它，请人来做。"}
    # ★ Git 的合并/推送必须走安全入口（2026-11-03）：直接拼 rebase / merge / push，
    #   agent 会在冲突时自己猜哪边对。安全入口（bin/gflow.py）遇到冲突会停下来给人看。
    if _head == "git":
        _parts = [str(x) for x in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
        _sub = _parts[1] if len(_parts) > 1 else ""
        if _sub in ("rebase", "merge", "push", "cherry-pick", "reset"):
            return {"ok": False, "rc": 126, "cmd": flat[:200],
                    "error": "Git 的合并/推送必须走安全入口，不许直接拼命令。",
                    "hint": "用 run_script 调 `bin/gflow.py`：start / sync / finish。"
                            "冲突会停下来给你看，不会替你猜哪边对。"}
    # ③ 沙箱决策层：命令名过了白名单，**参数里的路径**还要过一遍规则。
    #    `cat` 在白名单里，但 `cat ~/.ssh/id_rsa` 的参数才是问题所在。
    from .. import sandbox_rules as SBR
    _g = SBR.gate_cmd(cmd, root, relaxed=_trusted)
    if _g is not None:
        return _g
    # ④ 跨委托争用：命令里点名了"我已被提醒过、对方也没让路"的路径 ⇒ 拦这一条。
    #   位置和沙箱闸并列：它是**写保护**，不是权限判断，所以不打断人、不发授权卡。
    _xcmd = _cross_cmd_check(flat, root=root)
    if _xcmd is not None:
        return _xcmd
    _BUSY.set()
    try:
        return _win_shadow_hint(cmd, _run_check_inner(cmd, timeout, stop=stop, cwd=root))
    finally:
        # ★ 无论成功、失败、超时、被叫停，都要清掉 ——
        #   漏一条路径就是"旗子永远亮着，本我从此再也不复跑"。
        _BUSY.clear()


# ★ Windows 上有一批「同名不同物」的命令（2026-10-30 千行工程实测）：
#   `find` 在 Git Bash 里是 Unix 的 find（-name / -maxdepth），
#   但在系统 PATH 里先命中的是 C:\Windows\System32\find.exe —— 那是"按字符串找行"的另一个程序，
#   于是 `find .. -maxdepth 2 -name *.md` 只回一句「找不到文件 - *.md」。
#   模型读得懂每个字，却读不出"我用错程序了"，只能换个写法再试 —— 一次白跑。
#   ★ 只在**确实失败**且**确实解析到 Windows 目录**时才加这句，
#     正常命令一个字都不动（加一句没用的提示，等于每轮都在交税）。
_WIN_SHADOW = {"find", "sort", "more", "where", "fc", "comp", "tree", "echo", "dir", "time"}
# 探一次就在这个进程里记住（2026-10-30）：光看 `shutil.which` 会指错 ——
# 实测这台机器上 which 指向 Git 目录里的 find，跑出来的却是 Windows 那个（报错是 GBK 字节）。
# 唯一可靠的办法是问它自己：GNU 版认 `--version` 且退出码 0。
_UNIX_TOOL_CACHE: dict[str, bool] = {}


def _is_unix_tool(name: str) -> bool:
    if name in _UNIX_TOOL_CACHE:
        return _UNIX_TOOL_CACHE[name]
    ok = False
    try:
        from .. import safe_executor
        _p = safe_executor.run([name,"--version"],timeout=5)
        _txt = (_p.stdout or b"")[:400].decode("utf-8", "replace")
        ok = _p.returncode == 0 and "GNU" in _txt
    except Exception:
        ok = False
    _UNIX_TOOL_CACHE[name] = ok
    return ok


def _win_shadow_hint(cmd, out):
    if (not sys.platform.startswith("win") or not isinstance(out, dict)
            or out.get("ok") is True or out.get("rc") == 0):
        return out
    try:
        head = str(cmd[0]) if isinstance(cmd, (list, tuple)) and cmd else ""
        name = head.replace("\\", "/").rsplit("/", 1)[-1].lower()
        for _suf in (".exe", ".com", ".bat", ".cmd"):
            if name.endswith(_suf):
                name = name[:-len(_suf)]
        if name not in _WIN_SHADOW or _is_unix_tool(name):
            return out
        _o = dict(out)
        _o["hint"] = ((str(out.get("hint") or "") + " " if out.get("hint") else "")
                      + "`%s` 这次跑的是 Windows 自带的同名程序 —— 它和 Unix 的同名命令"
                        "**语法完全不同**，不是这个命令不让用。找文件用 list_dir，"
                        "找内容用 code_search。" % name)
        return _o
    except Exception:
        return out


# ★ 「无输出多久算卡死」——**这是唯一会自动杀命令的理由**（2026-10-28）。
#
# 为什么改掉总时长上限（用户原话：「我倾向于无输出才杀，时间上和预算上全都先不设限制」）：
#   总时长超时惩罚的是"慢但活着"的命令。真实教训就在本轮：本仓库全量验收要 160 秒，
#   而 `run_acceptance` 写死 120 秒 ⇒ **每一次都失败**，模型只能反复重试或绕路，
#   人看到的是"跑着跑着就失败了"。
#   而真正该杀的是"卡住不动"：等输入、死锁、连不上的网络请求 —— 它们一个字都不吐。
# ⇒ 判据换成**静默时长**：只要还在输出（包括 `\r` 刷的进度条），就一直跑；
#   连续 idle 秒没有任何输出，才认定卡死并杀掉。
#
# ★ 为什么还留一个总时长参数：默认不开（None = 不限），但调用方**可以**明确要一个上限
#   （比如某个探针必须 30 秒内出结果）。有需求就传，不传就是不限。
IDLE_TIMEOUT = float(os.environ.get("HARNESS_IDLE_SEC") or 180)


def _run_check_inner(cmd, timeout: float | None = None, stop=None,
                     idle_timeout: float | None = None, cwd=None) -> dict:
    # ★ 这一次命令归谁管：显式传进来的 > 当前线程挂的 > 模块级（旧调用）。
    #   在**跑之前**定一次就够 —— 半路换主人是不可能的，也没意义。
    _stop = stop if stop is not None else _tools_mod().current_stop()
    _idle = IDLE_TIMEOUT if idle_timeout is None else float(idle_timeout)
    try:
        # ★ stdin 接 /dev/null（2026-10-26 探针逮到的）：原来继承父进程的 stdin，
        #   于是 `cat`（没给文件）会**卡在等输入**上。现在这种"卡"由静默判据负责。
        # ★★ 走隔离版的 Popen（2026-10-26）：**先套 Job Object 再让进程跑第一行**。
        #   不加这一句的话，跑起来的进程能枚举/操作桌面上别的窗口 ——
        #   那正是"模拟点击付款界面"的原料。实测：隔离后 foreign windows 16 → 0。
        #   失败会自己降级（隔离是加固，不是前提），所以这里不需要 try。
        from .. import safe_executor as _ISO
        from .. import netguard as _NG
        # ★ 子进程环境（2026-10-26）：**凭据类变量不给**（`*_API_KEY`/`*_TOKEN`/`AWS_*`…）。
        #   理由：跑起来的任何一段代码都能 os.environ 全读一遍，
        #   一个"帮我把日志发出去"的脚本顺手就把模型的 key 一起发出去了。
        _env, _ng = _NG.for_child()
        # ★ 二进制管道 + `read1()`（2026-10-28）：要判"有没有输出"，就必须**边跑边读**。
        #   原来 `communicate()` 一阻塞到底，根本看不见过程 —— 只能靠总时长兜。
        # ★ cwd：给了 root 就在 root 里跑（2026-10-28）。
        #   不给的话子进程继承**服务进程**的 cwd —— 于是本我在副本里写的测试，
        #   实际会在原件目录里找文件，测的根本不是那一份。
        p = _ISO.popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       stdin=subprocess.DEVNULL, env=_env,
                       **({"cwd": str(cwd)} if cwd else {}))
    except FileNotFoundError as e:
        return {"ok": False, "rc": 127, "out": "", "err": "",
                "error": "命令不存在：%s" % e}

    import codecs
    buf = {"out": [], "err": [], "last": time.time()}
    # 原始字节也留一份（2026-10-30）。理由见下面 `_dec`：
    # 解码失败时只有字节能反悔，已经变成替换符的字符串救不回来。
    raw = {"out": bytearray(), "err": bytearray()}

    def _pump(stream, key: str) -> None:
        """把一路输出读干净，每读到一段就记一次"它还活着"。"""
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            while True:
                # read1：有多少给多少（不像 read(n) 要等够 n 个字节）——
                # 进度条那种 `\r` 连续刷新的输出也算"活着"。
                chunk = (stream.read1(65536) if hasattr(stream, "read1")
                         else stream.read(4096))
                if not chunk:
                    break
                raw[key].extend(chunk)
                buf[key].append(dec.decode(chunk))
                buf["last"] = time.time()
        except Exception:
            pass
        finally:
            try:
                buf[key].append(dec.decode(b"", True))
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    _th = [threading.Thread(target=_pump, args=(p.stdout, "out"), daemon=True),
           threading.Thread(target=_pump, args=(p.stderr, "err"), daemon=True)]
    for _t in _th:
        _t.start()

    _t0 = time.time()
    _why = ""
    while p.poll() is None:
        # ① 有人叫停 ⇒ 杀了它。留着它继续跑，界面上的"暂停"就是假的。
        if _stop is not None:
            try:
                if _stop():
                    _why = "stopped"
                    break
            except Exception:
                pass
        # ② 静默太久 ⇒ 卡死。这是现在唯一的时间判据。
        if _idle > 0 and (time.time() - buf["last"]) > _idle:
            _why = "idle"
            break
        # ③ 调用方明确要了总时长上限（默认没有）
        if timeout and (time.time() - _t0) > float(timeout):
            _why = "timeout"
            break
        time.sleep(0.05)

    if _why:
        _kill_tree(p, drain=False)
    for _t in _th:
        _t.join(3)
    # ★ 被杀时**把已经产出的输出留住**：卡死的命令，前面那段往往正是线索
    #   （原来是整个丢掉，只回一句"超时"——那等于把现场一起扔了）。
    def _dec(key: str) -> str:
        """把一路输出变成文字：先按 UTF-8；解出替换符就按本机代码页重解。

        ★ 为什么需要（2026-10-30 千行工程实测）
          Windows 自带的命令（find.exe、部分系统工具）在中文系统上吐 GBK 字节。
          只按 UTF-8 解的后果不是"显示难看"，而是**模型看到一串 �** ——
          那条失败的调用等于白跑：它连"找不到文件"都读不出来，
          只能换个写法再试一次，每轮都在付利息。
          这里只在确实解坏时才回退，正常 UTF-8 输出一个字都不动。
        """
        txt = "".join(buf[key])
        if "\ufffd" not in txt:
            return txt
        encs = ["gbk", "cp936", "mbcs"] if sys.platform.startswith("win") else []
        try:
            import locale
            pref = locale.getpreferredencoding(False) or ""
            if pref and pref.lower() not in [e.lower() for e in encs]:
                encs.append(pref)
        except Exception:
            pass
        for enc in encs:
            try:
                alt = bytes(raw[key]).decode(enc)
            except Exception:
                continue
            if "\ufffd" not in alt:
                return alt
        return txt

    out = _dec("out")
    err = _dec("err")
    # ★ 命令输出也进模型上下文（2026-10-26）：`cat config.yaml`、`git diff` 里
    #   都可能带着 key。路径规则管不到"输出的内容"，所以在这里遮一遍。
    #   ★ 输出不会被写回文件，所以"遮"在这里没有副作用 —— 和读文件不一样的是，
    #     读文件遮完还要防"被当成原文写回去"，那条由 `has_mask` 挡住。
    # ★ 输出**默认全给**（2026-10-27 用户：「我不是说不要在读取和输出上做任何限制吗」）。
    #   原来只留末尾 2000 字 —— 而"前面那 2000 行"常常正是要看的那段（比如报错的头一条）。
    #   只有极端长（>200 万字）才截尾，并且**明说略过了多少**：这不是限制，
    #   是防一次把上下文直接撑死（撑死之后这一轮什么都干不了，代价更大）。
    _o_raw, _o_cut = _tail_keep(out)
    _e_raw, _e_cut = _tail_keep(err, _OUT_SOFT // 4)
    _o = _LKS.redact(_o_raw)
    _e = _LKS.redact(_e_raw)
    # ★ 被杀掉的，退出码**按原因给**（2026-10-28）：
    #   进程被 taskkill 之后的真实退出码是 1，直接用它会让"超时"看起来像"命令自己失败"，
    #   而这两件事的处置完全不同（前者要放宽/查卡点，后者要读报错）。
    #   124 = 超时被杀，130 = 被叫停，和 shell 的约定一致。
    _rc = {"stopped": 130, "idle": 124, "timeout": 124}.get(
        _why, p.returncode if p.returncode is not None else 124)
    _res = {"ok": (_why == "" and _rc == 0), "rc": _rc,
            "out": _o[0], "err": _e[0], "out_chars": len(out or ""),
            "err_chars": len(err or "")}
    # ★ 三种被杀的原因分开说，而且**把已产出的输出一起交出去**：
    #   「跑了两分钟才卡住」和「一开始就没动静」是两种问题，人得能分清。
    if _why == "stopped":
        _res["stopped"] = True
        _res["error"] = "被叫停了（这条命令已经杀掉）；下面是它停之前已经输出的部分"
    elif _why == "idle":
        _res["idle_killed"] = True
        _res["error"] = ("超时（卡死）：连续 %.0f 秒**没有任何输出**，判定卡死并杀掉。"
                         "已经输出的部分在 out / err 里。"
                         "如果它本来就该安静地跑很久（没有进度输出），"
                         "请在命令里加一点进度打印，或者明确传一个更长的 idle_timeout。"
                         % _idle)
    elif _why == "timeout":
        _res["timeout_killed"] = True
        _res["error"] = ("超时：这条命令超过你给的总时长上限 %.0f 秒，被杀掉了。"
                         "已经输出的部分在 out / err 里。" % float(timeout or 0))
    if _o_cut or _e_cut:
        _res["skipped_chars"] = _o_cut + _e_cut
        _res["note"] = ("输出太长（共 %d 字），只给了末尾 %d 字；"
                        "要看前面那段请重跑并加过滤（比如 head / grep）。"
                        % (len(out or "") + len(err or ""), len(_o[0]) + len(_e[0])))
    if _o[1] or _e[1]:
        _all = (_o[1] or []) + (_e[1] or [])
        _res["leaks"] = {"count": len(_all),
                         "kinds": sorted({x["kind"] for x in _all})}
        _res["note"] = _LKS.summary(_all) + "（输出的原文请人自己看）"
    return _res


# 命令输出的软上限：正常情况下**一个字都不砍**，超过这个量才留结尾并明说。
_OUT_SOFT = 2_000_000


def _tail_keep(s, n: int = _OUT_SOFT):
    """返回 (要交给模型的文本, 被略过的字数)。没超过上限就原样返回。"""
    s = s or ""
    if len(s) <= n:
        return s, 0
    return s[-n:], len(s) - n


def _kill_tree(p, drain: bool = True) -> None:
    """连子进程一起杀。

    ★ 为什么不能只 `p.kill()`：Windows 上杀掉的只是直接子进程，它下面
      （`python` 起的 `cmd`、`node` 起的 `electron`）会变成孤儿继续跑 ——
      现象是"暂停了但风扇还在响，而且文件还在变"。Linux 同理（进程组）。
    """
    try:
        if getattr(p,"isolation",None):
            p.kill()  # Owned handle/job, never a recycled PID lookup.
        elif sys.platform.startswith("win"):
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                           capture_output=True, timeout=15)
        else:
            p.kill()
    except Exception:
        try:
            p.kill()
        except Exception:
            pass
    try:
        if drain:
            p.communicate(timeout=3)     # 收尸，否则僵尸进程会累积
        else:
            # ★ 管道已经被**我们自己的读取线程**接管时，别再 communicate（2026-10-28）：
            #   它会另起一对 reader 线程去读已经被关掉的流，抛 `ValueError: read of closed file`。
            #   那个异常只出现在 stderr 里，不影响结果 —— 但"每次都刷一段红字"会训练人去忽略报错。
            p.wait(timeout=3)
    except Exception:
        pass

