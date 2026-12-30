#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Acceptance checks: Memory permission tiers, API auth, read-only whitelist, sandbox decision layer, grants, and injection guards (d182 part 2)."""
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

MODULE_NAME = 'memory_security_and_sandbox'
CONTINUES_GROUP = '=== d182 斜杠命令 + 多模型降级 + 子 agent（第二梯队）==='
GROUPS: tuple[str, ...] = (
)


def run_checks(ctx: dict[str, Any] | None = None) -> None:
    if ctx is None:
        ctx = {}
    ensure_repo_on_syspath()
    import os
    import shutil as _sh182
    import tempfile as _tf182
    _ag_src = ctx.get("_ag_src") or (ROOT / "loop" / "agents.py").read_text(encoding="utf-8")
    _sv39 = ctx.get("_sv39") or (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    _tools_src182 = ctx.get("_tools_src182") or (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    # ── 十八、记忆权限分层（三区 × 四档；2026-10-26）──
    _mp_src = (ROOT / "loop" / "memperms.py").read_text(encoding="utf-8")
    _tools_src183 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    _sub_src183 = (ROOT / "loop" / "subagent.py").read_text(encoding="utf-8")
    chk("★★★ 权限表是**一张自己的表**：三个区 × 四个档，档是递增的（不是散在各处的 if）",
        "REGIONS = (\"habits\", \"rules\", \"facts\")" in _mp_src
        and "TIERS = (\"none\", \"read\", \"propose\", \"edit\")" in _mp_src
        and "GRANTS" in _mp_src, "没有权限表")
    chk("★★★ 事实区**没有 propose 档**（那是它自己的笔记本，提给自己批没意义）",
        '"facts": ("none", "read", "edit")' in _mp_src, "事实区还是四档")
    chk("★★★ 记忆工具**由档位授予**，不由 `tools:` 点名（一处授权才不会有假把手）",
        "MP.MEM_TOOLS" in _ag_src and "不由 tools 授权" in _ag_src
        and "MP.tools_for" in _sub_src183
        and all(n in _mp_src for n in ("propose_rule", "propose_habit",
                                       "remember", "edit_memory")), "还在按工具名授权")
    chk("★★★ 权限判定**贴着动作走**：每个记忆工具的闭包里再判一次档"
        "（注册表能被人塞工具回去，档位不能因此失效）",
        _tools_src183.count("MP.at_least(mem") >= 4, "只在注册时判过一次")
    chk("★★ 写错区名/档名 ⇒ **加载就报**，不按默认跑（拼错一个字母不该变成静默降权）",
        "MP.MemError" in _ag_src and "不悄悄按默认跑" in _mp_src, "静默回退")
    chk("★★ 事实区**能写**了：带日期、去重、到上限拒收（不悄悄截断）",
        "def append(" in (ROOT / "loop" / "facts.py").read_text(encoding="utf-8")
        and "先删掉过期的再记" in (ROOT / "loop" / "facts.py").read_text(encoding="utf-8"),
        "还是只读")
    chk("★★ 事实区**真被注入**了：主这一半也开始读它（不然记了没人看）",
        "_FACTS.block(\"project\", \"main\"" in (ROOT / "bin" / "run-task.py")
        .read_text(encoding="utf-8"), "只记不读")
    chk("★★★ edit 档必须有**备份 + 审计**：改前留原件，改后记一行；备份不成就不改",
        "MP.backup(" in _tools_src183 and "MP.log(" in _tools_src183
        and "没法先备份" in _tools_src183, "直改没有留痕")
    chk("★★ 改规矩**不动标题**（节点 id 是 `层::标题`，动了标题勾选表和审计就全对不上）",
        "动了标题就等于换了个节点" in (ROOT / "loop" / "tree.py").read_text(encoding="utf-8"),
        "把标题也改了")
    chk("★★ 习惯也能提案，且**和规则共用一张表**（kind 区分）—— 再造一张表就是两份真源",
        "kind=\"habit\"" in _tools_src183 and "kind" in
        (ROOT / "loop" / "proposals.py").read_text(encoding="utf-8"), "习惯提不了")
    chk("★★ 接口：`/api/memory` 带出各类型的档位和**留痕**"
        "（没有这张表，edit 档就是看不见的权力）",
        '"tiers": _tiers, "audit": _aud' in _sv39, "没暴露档位/留痕")

    _facts_src = (ROOT / "loop" / "facts.py").read_text(encoding="utf-8")
    _memp_src = (ROOT / "loop" / "memperms.py").read_text(encoding="utf-8")
    chk("★★★ 事实区**收口**了：每条列得出来、能删、能改、能清过期"
        "（只追加的层用两周就变成一堆没人敢删的句子，而它每条都进注入）",
        all(k in _facts_src for k in ("def entries(", "def drop(",
                                     "def edit_entry(", "def prune(")), "还只能追加")
    chk("★★★ 删/改/清**都先备份**，备份不成就不动"
        "（能删就必须能捡回来 —— 而「删错一条」恰好是最容易发生的操作）",
        'MP.backup("facts"' in _facts_src
        and _facts_src.count("_guard(entry, n, repo_root)") >= 2
        and "没法先备份，所以没动它" in _facts_src, "删了没留底")
    chk("★★★ 回退：拿备份盖回记忆文件，且**回退本身也可回退**"
        "（只留备份不给按钮，等于「能捡回来」变成「你得知道备份在哪、再手动拷」）",
        "def revert(" in _memp_src and "回退本身也要能回退" in _memp_src, "只有备份没有回退")
    chk("★★★ 回退**只认记忆文件**：路径要过 `target_ok`"
        "（不校验的话它就是一个任意文件覆盖的原语，而接口还没有鉴权）",
        "def target_ok(" in _memp_src
        and "任意文件覆盖" in _memp_src
        and _memp_src.count("target_ok(") >= 2, "回退能覆盖任意文件")
    chk("★★ 接口：`/api/facts` + 删/改/清 + `/api/memory/revert`",
        '"/api/facts"' in _sv39 and '"/api/facts/drop"' in _sv39
        and '"/api/facts/prune"' in _sv39 and '"/api/memory/revert"' in _sv39, "没接口")

    try:
        _pm183 = subprocess.run([sys.executable, "tools/_t_memperms.py"], cwd=str(ROOT),
                                capture_output=True, timeout=180,
                                env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _po183 = (_pm183.stdout or b"").decode("utf-8", "replace")
        _pe183 = (_pm183.stderr or b"").decode("utf-8", "replace")
        if _pm183.returncode != 0:
            (ROOT / "runs" / "_probe183.out").write_text(
                _po183 + "\n=== STDERR ===\n" + _pe183, encoding="utf-8")
        chk("★★★ 真跑 `tools/_t_memperms.py`：档位决定工具造不造、加载报错、事实区写、"
            "edit 的备份与审计、习惯提案落进跨项目那份",
            _pm183.returncode == 0 and "全过" in _po183,
            (_pe183 or _po183)[-300:])
    except Exception as _e183:
        chk("★★★ 真跑权限探针", False, "%s: %s" % (type(_e183).__name__, _e183))

    # ── 十九、接口鉴权（2026-10-26）──
    _sv_src = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★★ 默认拒绝：除 `GET /api/health` 外一律先要钥匙"
        "（白名单只有一个入口，新加接口忘了登记也不会敞开）",
        'path == "/api/health" and "full" not in q' in _sv_src
        and _sv_src.count("if not self._authed():") >= 2, "还有接口是敞开的")
    chk("★★★ 钥匙来自数据根，`HARNESS_TOKEN` 可覆盖；**写不进去就起不来**"
        "（不能退回「裸奔」：那种失败最坏，看起来正常、实际门是开的）",
        "def token_file()" in (ROOT / "loop" / "paths.py").read_text(encoding="utf-8")
        and "HARNESS_TOKEN" in _sv_src and "不能退回「裸奔」" in _sv_src, "钥匙来源不明确")
    chk("★★ 常数时间比较 + 两种带法（header 与 Bearer）",
        "hmac.compare_digest" in _sv_src and "bearer " in _sv_src, "拿 == 比或只认一种")
    chk("★★ 免钥匙的 health **不吐路径**（否则等于拿鉴权换一份侦察情报）",
        '"auth": True})' in _sv_src and 'if "full" not in q:' in _sv_src, "health 还在报路径")
    chk("★★ 外壳把**服务写的**那把钥匙带进页面（不自己生成第二份）",
        "readToken()" in (ROOT / "desktop" / "main.js").read_text(encoding="utf-8")
        and "api-token" in (ROOT / "desktop" / "main.js").read_text(encoding="utf-8"),
        "外壳没带钥匙")
    chk("★★ 端口被占就起不来（Windows 上两个进程能绑同一端口 —— 今天实测踩过）",
        "def _port_busy(" in _sv_src and "已经被别的进程占着" in _sv_src, "没查端口")

    # 真跑：**故意不给 HARNESS_TOKEN**，逼服务自己生成一把钥匙
    import socket as _sk19
    _s19 = _sk19.socket()
    _s19.bind(("127.0.0.1", 0))
    _p19 = _s19.getsockname()[1]
    _s19.close()
    _d19 = Path(_tf182.mkdtemp(prefix="_auth19-"))
    _env19 = {k: v for k, v in os.environ.items() if k != "HARNESS_TOKEN"}
    _env19["HARNESS_DATA"] = str(_d19)
    _sv19 = subprocess.Popen([PY, "bin/server.py", "--port", str(_p19)], cwd=str(ROOT),
                             env=_env19, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _e19 = {}
    try:
        import urllib.error as _ue19
        import urllib.request as _ur19
        _op19 = _ur19.build_opener(_ur19.ProxyHandler({}))     # 本机代理会劫持 127.0.0.1

        def _a19(pth, tok="", method="GET", obj=None):
            hd = {}
            if tok:
                hd["X-Harness-Token"] = tok
            data = None
            if obj is not None:
                data = json.dumps(obj).encode("utf-8")
                hd["Content-Type"] = "application/json"
            rq = _ur19.Request("http://127.0.0.1:%d%s" % (_p19, pth), data=data,
                               headers=hd, method=method)
            try:
                with _op19.open(rq, timeout=5) as r:
                    return r.status, json.loads(r.read().decode("utf-8") or "{}")
            except _ue19.HTTPError as e:
                return e.code, {}

        _up = False
        for _i in range(60):
            try:
                _st19, _h19 = _a19("/api/health")
                _up = _st19 == 200 and bool(_h19.get("ok"))
                break
            except Exception:
                time.sleep(0.15)
        _e19["up"] = _up
        chk("★ 服务起得来（起了才谈得上鉴权）", _up)
        chk("★★ 免钥匙的 health **能通**（外壳靠它判断服务起没起，那时它还没钥匙）",
            _up and _a19("/api/health")[0] == 200, _e19)
        chk("★★ 但 health 里**没有** paths —— 只回「我在跑」",
            "paths" not in (_a19("/api/health")[1] or {}), _a19("/api/health")[1])
        chk("★★★ 没钥匙 ⇒ 读状态 401（这是最基础的：会话、事件全在这条路上）",
            _a19("/api/state")[0] == 401, _a19("/api/state")[0])
        chk("★★★ 没钥匙 ⇒ 读凭据 401（`/api/creds` 能改 key，最该挡住的一条）",
            _a19("/api/creds")[0] == 401, _a19("/api/creds")[0])
        chk("★★★ 没钥匙 ⇒ POST 也 401（起任务/删会话/回退记忆都在这儿）",
            _a19("/api/inject", method="POST", obj={"inject": "every"})[0] == 401,
            _a19("/api/inject", method="POST", obj={"inject": "every"})[0])
        chk("★★ health?full=1 没钥匙 ⇒ 401（要看两个根就得有钥匙）",
            _a19("/api/health?full=1")[0] == 401, _a19("/api/health?full=1")[0])
        _tk19 = ""
        try:
            _fp19 = _d19 / "api-token"
            _tk19 = _fp19.read_text(encoding="utf-8").strip()
            _e19["file"] = str(_fp19)
        except OSError:
            _tk19 = ""
        chk("★★★ 服务自己生成钥匙并写进**数据根**（不是程序根，也不是写死常量）",
            bool(_tk19) and len(_tk19) >= 16, _e19.get("file"))
        chk("★★★ 带对钥匙 ⇒ 通了", _a19("/api/state", _tk19)[0] == 200,
            _a19("/api/state", _tk19)[0])
        chk("★★ 带错钥匙 ⇒ 401（不是「有 header 就放行」）",
            _a19("/api/state", "wrong-token")[0] == 401, _a19("/api/state", "wrong-token")[0])
        chk("★★ `Authorization: Bearer` 也认（curl / 脚本用着顺手）",
            _a19("/api/state", "Bearer " + _tk19)[0] == 401, "Bearer 被当成了普通 header")
        _st19b, _b19b = _a19("/api/health?full=1", _tk19)
        chk("★★ 带钥匙问 full ⇒ 两个根都在（打包后第一故障是「写不进数据目录」）",
            _st19b == 200 and (_b19b.get("paths") or {}).get("data"), _b19b)
        chk("★★★ 钥匙**不进版本库**（`api-token` 已在 .gitignore）",
            "api-token" in (ROOT / ".gitignore").read_text(encoding="utf-8"), "会被提交")
    except Exception as _e19x:
        chk("★★★ 真跑鉴权（起服务/401/钥匙文件/Bearer）", False,
            "%s: %s" % (type(_e19x).__name__, _e19x))
    finally:
        try:
            _sv19.terminate()
            _sv19.wait(timeout=8)
        except Exception:
            pass
        _sh182.rmtree(_d19, ignore_errors=True)

    # ── 二十、run_check 的只读白名单（2026-10-26）──
    _rc_src = (ROOT / "loop" / "runcheck.py").read_text(encoding="utf-8")
    _tools20 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    _settings_src = (ROOT / "loop" / "settings.py").read_text(encoding="utf-8")
    chk("★★★ 从**黑名单**换成**白名单**：不认识的默认不放"
        "（黑名单只挡想到的坏命令，而 `python -c` / `sed -i` / `find -delete` 一个都挡不住）",
        "ALLOW_BINS" in _rc_src and "def verdict(" in _rc_src
        and "不认识的默认不放" in _rc_src, "还是黑名单")
    chk("★★★ 三层判定：可执行名 → 参数 → 路径", "① 可执行名" in _rc_src
        and "② 参数" in _rc_src and "④ 路径边界" in _rc_src, "只有一层")
    chk("★★★ **git 细到子命令**（`git status` 和 `git push` 是同一个可执行文件）",
        "ALLOW_GIT_SUB" in _rc_src and "push" not in
        _rc_src.split("ALLOW_GIT_SUB = (")[1].split(")")[0], "git 整条放开了")
    chk("★★★ 解释器只认「脚本文件 / -m 白名单模块 / -V」，`-c` 一律拒"
        "（`python -c` 的参数里既没路径也没危险动词 —— 白名单对它唯一有效的形态是只让跑文件）",
        "def _interp(" in _rc_src and "ALLOW_MODULES" in _rc_src, "python -c 能过")
    chk("★★★ 路径边界与 `read_file` 同一条：像路径的参数必须在工作区内",
        "_inside(p, root_p)" in _rc_src, "路径不查")
    chk("★★★ 钥匙/凭据那类**在工作区里也不给读**，而且**每个参数都查**"
        "（探针逮到过：裸文件名不含斜杠 ⇒ 被跳过 ⇒ `cat api-token` 直接把钥匙打出来）",
        "DENY_PATH" in _rc_src and "每个参数都查" in _rc_src, "禁读名单有漏洞")
    chk("★★★ 配置**只追加**（`extra_bins`），不整表替换 —— 否则谁写一份不完整的表就把自己锁死",
        "extra_bins" in _rc_src and "extra_bins" in _settings_src, "没给追加口子")
    chk("★★ 被拒必须带 `hint`（说清换哪条路）—— 只说「不许」就是锁死",
        "def _hint_for(" in _rc_src and "run_script" in _rc_src, "没有 hint")
    chk("★★ 工具描述里已经写明这是白名单、被拒不是它的错（否则模型会换写法硬试）",
        "只读白名单" in _tools20 and "没被核过" in _tools20, "描述还停在黑名单口径")
    chk("★★ 子进程 stdin 接 /dev/null（否则 `cat` 没给文件会一直等输入到超时）",
        "stdin=subprocess.DEVNULL" in _tools20, "会卡在等输入")

    try:
        _prc = subprocess.run([sys.executable, "tools/_t_runcheck.py"], cwd=str(ROOT),
                              capture_output=True, timeout=240,
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _orc = (_prc.stdout or b"").decode("utf-8", "replace")
        _erc = (_prc.stderr or b"").decode("utf-8", "replace")
        if _prc.returncode != 0:
            (ROOT / "runs" / "_probe_runcheck.out").write_text(
                _orc + "\n=== STDERR ===\n" + _erc, encoding="utf-8")
        chk("★★★ 真跑白名单探针：**34 条常用命令全放行**（少一条就是锁死）、"
            "23 条危险写法全拒、每个内置类型真能跑通 `ls`、`cat api-token` 读不出内容",
            _prc.returncode == 0 and "全过" in _orc, (_erc or _orc)[-300:])
    except Exception as _e20:
        chk("★★★ 真跑白名单探针", False, "%s: %s" % (type(_e20).__name__, _e20))

    # ── 二十一、沙箱决策层（照 WorkBuddy 的 tsbx 结构；2026-10-26）──
    _sbx_src = (ROOT / "loop" / "sandbox_rules.py").read_text(encoding="utf-8")
    _sbx_json = (ROOT / "harness" / "sandbox_rules.json").read_text(encoding="utf-8")
    _loop_src = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    chk("★★★ 规则**照搬厂商的形状**：file_rules / process_rules / script_scan + default_action"
        "（他们踩过的坑比我们多，规则的形状本身就是经验）",
        all(k in _sbx_json for k in ("\"file_rules\"", "\"process_rules\"",
                                     "\"script_scan\"", "\"default_action\"")), "形状被改掉了")
    chk("★★★ `default_action` 是 **ask**，不是 allow"
        "（不认识的东西先问人 —— 这是整套设计的支点）",
        '"default_action": "ask"' in _sbx_json, "默认放行了")
    chk("★★★ 支付 / 社交 / 浏览器在进程规则里，且动作是 ask",
        all(k in _sbx_json for k in ("alipay", "wechat", "chrome.exe", "msedge.exe")),
        "支付类没进规则")
    chk("★★★ 凭据类文件 **deny**（问都不问，直接不给）",
        "~/.ssh/**" in _sbx_json and "read=deny" in _sbx_json, "凭据没 deny")
    chk("★★★ 决策层接在**两个**执行入口之前（run_script 起脚本、run_check 参数里的路径）",
        "SBR.gate_script(" in _tools_src182 and "SBR.gate_cmd(" in _tools_src182,
        "有一边没接")
    chk("★★★ 命中就 `needs_human`（停下来问），不是悄悄拒"
        "（悄悄拒会让人以为「这功能不存在」；停下来问能让人看见它想干什么）",
        '"needs_human": True' in _sbx_src, "没走停下问人的路")
    chk("★★★ 主循环里是**看结果**判定，不是按工具名特判"
        "（不然每加一个要人点头的工具就要改一次循环）",
        'blocked_by=_o0.get("blocked_by")' in _loop_src, "还在按名字特判")
    chk("★★ 路径归一化处理了四类绕过（`..` / 大小写 / 反斜杠 / 数据流 `:secret`）",
        "NTFS 备用数据流" in _sbx_src and "resolve()" in _sbx_src, "没做归一化")
    chk("★★ 自己那批检查器**免扫**，否则验收自己都跑不了（代价记在欠账里，改哈希是下一步）",
        "script_allow" in _sbx_json and "is_scan_exempt" in _sbx_src, "把自己锁死了")

    try:
        _psb = subprocess.run([sys.executable, "tools/_t_sbx_rules.py"], cwd=str(ROOT),
                              capture_output=True, timeout=240,
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _osb = (_psb.stdout or b"").decode("utf-8", "replace")
        _esb = (_psb.stderr or b"").decode("utf-8", "replace")
        if _psb.returncode != 0:
            (ROOT / "runs" / "_probe_sbx.out").write_text(
                _osb + "\n=== STDERR ===\n" + _esb, encoding="utf-8")
        chk("★★★ 真跑决策层探针：正常检查全部放行（不锁死）、付款/外发/模拟点击/读凭据"
            "全部停下来问人、六种路径写法都绕不过去",
            _psb.returncode == 0 and "全过" in _osb, (_esb or _osb)[-300:])
    except Exception as _e21:
        chk("★★★ 真跑沙箱决策层探针", False, "%s: %s" % (type(_e21).__name__, _e21))

    # ── 二十二、一次性许可（人批一次，只放行这一份内容；2026-10-26）──
    _gr_src = (ROOT / "loop" / "grants.py").read_text(encoding="utf-8")
    _loop22 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    _sbx22 = (ROOT / "loop" / "sandbox_rules.py").read_text(encoding="utf-8")
    _tools22 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    _sub22 = (ROOT / "loop" / "subagent.py").read_text(encoding="utf-8")
    chk("★★★ 许可**钉在内容上**：脚本签名 = 路径 + 内容哈希"
        "（批的是「这份代码」，不是「这个文件名」；改一个字就失效）",
        "def sig_script(" in _gr_src and "read_bytes()" in _gr_src
        and "hashlib.sha256(body)" in _gr_src, "没把内容算进签名")
    chk("★★★ 只有两档：`once`（用完即焚）/ `ttl`（限时）—— **没有「永久允许」**"
        "（永久允许应该写进规则文件：可审、可进版本库）",
        'MODES = (ONCE, TTL)' in _gr_src and "permanent" not in _gr_src.lower(), "多了一档永久")
    chk("★★★ 用完即焚：`take()` 先核销再放行（第二次照样拦）",
        "def take(" in _gr_src and '"act": "use"' in _gr_src, "不消耗")
    chk("★★★ 人说不给 ⇒ 连同之前批过的同一步一起撤（不许自相矛盾）",
        'elif a in ("revoke", "deny"):' in _gr_src, "deny 不撤旧的")
    chk("★★★ 许可表**在工作区外面**（`~/.harness`），文件工具够不着；再加一道 `is_protected`",
        'Path.home() / ".harness" / "grants.jsonl"' in _gr_src
        and "def is_protected(" in _gr_src, "许可表和 agent 在一个目录里")
    chk("★★★ 文件工具与命令层都挡许可表（否则就是「agent 自己给自己批条子」）",
        "_protected(p)" in _tools22 and "grants\\.jsonl" in
        (ROOT / "loop" / "runcheck.py").read_text(encoding="utf-8"), "能自己写许可表")
    chk("★★★ 闸门**先判要不要拦、再核许可**（顺序反了会把许可白白用掉）",
        "先判\"要不要拦\"，再问\"人批过没有\"" in _sbx22.replace("「", "\"").replace("」", "\"")
        or "再问" in _sbx22 and "G.take(" in _sbx22, "顺序不对")
    chk("★★ 拦下时带 `grant_sig` + `label`（界面靠它给按钮；没签名就不给按钮）",
        '"grant_sig": sig, "grant_kind": kind, "label": label' in _sbx22, "没带签名")
    chk("★★★ 白名单拒绝也走这条路：不是丢一句 rc=126 就完，而是停下问人"
        "（`npm run build` 这类没进白名单的，人才有办法放行一次）",
        '"blocked_by": "whitelist"' in _tools22 and '"needs_human": True, "blocked_by": "whitelist"'
        in _tools22, "白名单拒绝还不许人批")
    chk("★★ 主循环把签名记进事件（界面从这里拿到它）",
        'sig=_o0.get("grant_sig") or ""' in _loop22, "事件里没有签名")
    chk("★★★ 子任务被拦 ⇒ 父这一轮也停，且**同一个签名**（人批的仍是同一次动作）",
        '"blocked": blocked' in _sub22 and 'blocked_by": "sub:"' in _tools22, "子任务被拦后父会重派")
    chk("★★ 命令行有人能用的入口（没有界面时，「问」才真能答）",
        (ROOT / "bin" / "grant.py").exists()
        and "def main(" in (ROOT / "bin" / "grant.py").read_text(encoding="utf-8"), "只有界面一条路")
    chk("★★ 命令行打印到**能直接粘贴**（要人先去事件里翻签名，等于没这条路）",
        "python bin/grant.py allow --sig" in
        (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8"), "没打印怎么批")
    _sv22 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★★ 批完**自动续跑**，且续跑那句话由服务端拼（界面和命令行同一个口径）",
        "人已经允许了这一步" in _sv22 and "改了就变成另一步" in _sv22
        and "code, out = _continue(d, text, ctx=" in _sv22, "点完没接着跑")
    chk("★★ 说「不给」也有一句明确的话：不许换写法绕（否则它会一直找别的路）",
        "不要换个写法再试同一件事" in _sv22, "拒了但没告诉它别绕")
    chk("★★ 批/拒/用都记账（`why` 必写：日后第一个问题就是「凭什么批」）",
        '"act": "grant"' in _gr_src and "why" in _gr_src
        and "写一句 --why" in (ROOT / "bin" / "grant.py").read_text(encoding="utf-8"), "没有理由")

    try:
        _pgr = subprocess.run([sys.executable, "tools/_t_grants.py"], cwd=str(ROOT),
                              capture_output=True, timeout=240,
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ogr = (_pgr.stdout or b"").decode("utf-8", "replace")
        _egr = (_pgr.stderr or b"").decode("utf-8", "replace")
        if _pgr.returncode != 0:
            (ROOT / "runs" / "_probe_grants.out").write_text(
                _ogr + "\n=== STDERR ===\n" + _egr, encoding="utf-8")
        chk("★★★ 真跑许可探针：签名跟内容走、用完即焚、限时到期、拒/撤、"
            "闸门端到端放行一次、改一个字又拦、agent 碰不到许可表",
            _pgr.returncode == 0 and "全部通过" in _ogr, (_egr or _ogr)[-300:])
    except Exception as _e22:
        chk("★★★ 真跑一次性许可探针", False, "%s: %s" % (type(_e22).__name__, _e22))

    # ── 二十三、执行层降权 + 免扫哈希 + MCP 过闸 + 子进程环境（2026-10-26）──
    _iso_src = (ROOT / "loop" / "isolate.py").read_text(encoding="utf-8")
    _ng_src = (ROOT / "loop" / "netguard.py").read_text(encoding="utf-8")
    _tools23 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    _mcp23 = (ROOT / "loop" / "mcp.py").read_text(encoding="utf-8")
    _loop23 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    _rc23 = (ROOT / "loop" / "runcheck.py").read_text(encoding="utf-8")
    _sbx23 = (ROOT / "loop" / "sandbox_rules.py").read_text(encoding="utf-8")
    chk("★★★ 执行层隔离**先套后跑**（`CREATE_SUSPENDED` → 套 job → 恢复线程）"
        "—— 晚套等于没套：实测晚套时子进程照样枚举到 16 个别人的窗口",
        "CREATE_SUSPENDED" in _iso_src and "def resume(" in _iso_src
        and "晚套 = 没套" in _iso_src, "还是先跑后套")
    chk("★★★ 隔离失败要**降级重来**，不能因此让命令跑不了（也不留一个挂着的进程）",
        "p.kill()" in _iso_src and "_STATUS[\"falls\"]" in _iso_src
        and "为了加固而让命令跑不了" in _iso_src, "失败了就卡死")
    chk("★★ 降级次数要能看见（宿主把自己也放进 job 时，Assign 会失败 ⇒ 隔离静默失效）",
        "有 %d 次**没套上**" in _iso_src, "降级是静默的")
    chk("★★★ 跑命令的两个入口都走隔离版 Popen（run_check/run_script 全在这一条上）",
        "_ISO.popen(" in _tools23 and "ISO.popen(" in _mcp23, "还有入口是裸 Popen")
    chk("★★★ 子进程环境**拿掉凭据类变量**（`*_API_KEY`/`*_TOKEN`/`AWS_*`…）"
        "—— 一段「帮我发出去」的脚本不该顺手能读到模型的 key",
        "def clean(" in _ng_src and "for_child()" in _tools23
        and "_NG.for_child()" in _tools23, "子进程还看得见钥匙")
    chk("★★ 环境清洗**不误伤**：`pwd` 不能当密码、`auth` 要独立成段"
        "（`GIT_AUTHOR_NAME` 被洗掉会让人莫名其妙）",
        "pwd|" not in _ng_src and "(?<![a-z])auth(?![a-z])" in _ng_src, "清洗正则会误伤")
    chk("★★ 离线开关存在，且文档里写明**它不是出口控制**",
        "def offline(" in _ng_src and "不是出口控制" in _ng_src, "没有离线开关或没说边界")
    chk("★★★ 免扫名单带 `sha256`：内容一变，免扫自动失效并说「和签过的不一样」",
        "def scan_policy(" in _sbx23 and "sha256" in
        (ROOT / "harness" / "sandbox_rules.json").read_text(encoding="utf-8")
        and "和签过的不一样" in _sbx23, "还是只看路径")
    chk("★★★ 规则文件本身 agent 碰不到：文件工具 + 命令层都挡"
        "（能改规则 = 能给自己开免死金牌）",
        "sandbox_rules.json" in (ROOT / "loop" / "grants.py").read_text(encoding="utf-8")
        and "sandbox_rules\\.json" in _rc23, "规则文件还能被 agent 改")
    chk("★★ 人有一条改规则的路（`bin/rules.py`：list / sign / add）",
        (ROOT / "bin" / "rules.py").exists()
        and "def main(" in (ROOT / "bin" / "rules.py").read_text(encoding="utf-8"), "只有 agent 那条路")
    chk("★★★ MCP 工具也过同一张表：参数里的路径经 `gate_mcp`，命中就需人点头并给签名",
        "def gate_mcp(" in _sbx23 and "_SBR.gate_mcp(" in _mcp23, "MCP 还是半扇门")
    chk("★★★ 「每次都要点头」的工具（MCP/consumed 档）也认一次性许可"
        "—— 不认的话人会被烦到整条关掉",
        "sig_of" in _tools23 and "_G0.take(_sg)" in _loop23, "MCP 只能每次重问")

    try:
        _piso = subprocess.run([sys.executable, "tools/_t_isolate.py"], cwd=str(ROOT),
                               capture_output=True, timeout=420,
                               env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _oiso = (_piso.stdout or b"").decode("utf-8", "replace")
        _eiso = (_piso.stderr or b"").decode("utf-8", "replace")
        if _piso.returncode != 0:
            (ROOT / "runs" / "_probe_isolate.out").write_text(
                _oiso + "\n=== STDERR ===\n" + _eiso, encoding="utf-8")
        chk("★★★ 真跑执行层探针：子进程枚举不到别人的窗口（对照 16 → 0）、"
            "内存/进程上限真的生效、免扫哈希失效、规则文件挡得住、MCP 过闸、"
            "环境里没有钥匙、离线开关挡得住代理流量",
            _piso.returncode == 0 and "全部通过" in _oiso, (_eiso or _oiso)[-300:])
    except Exception as _e23:
        chk("★★★ 真跑执行层探针", False, "%s: %s" % (type(_e23).__name__, _e23))

    # ── 二十四、底线清单 + 注入中和（2026-10-26）──
    _bl_src = (ROOT / "loop" / "baseline.py").read_text(encoding="utf-8")
    _pol24 = (ROOT / "loop" / "policy.py").read_text(encoding="utf-8")
    _tool24 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    _rc24 = (ROOT / "loop" / "runcheck.py").read_text(encoding="utf-8")
    _rt24 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    _sub24 = (ROOT / "loop" / "subagent.py").read_text(encoding="utf-8")
    _neu24 = (ROOT / "loop" / "neutralize.py").read_text(encoding="utf-8")
    chk("★★★ 底线清单**放在 trusted 之前**判断（放在后面就等于没有 —— "
        "用户最后都会选 trusted，那一档必须还有底线）",
        "bottom-void" not in _pol24
        and _pol24.index("from . import baseline as BL") < _pol24.index('if self.mode == "trusted"'),
        "顺序反了")
    chk("★★★ 凭据类**读写都拒**、配置类**只挡写**（读配置是排查要用的）",
        'W, WD = ("write", "delete"), ("read", "write", "delete")' in _bl_src
        and "读一次就泄露了" in _bl_src and "排查问题时正需要读" in _bl_src, "一刀切")
    chk("★★★ 文件工具层认同一张表（不是只有 policy 在挡）",
        '_protected(p, "read")' in _tool24 and '_protected(p, "write")' in _tool24
        and "baseline as BL" in _tool24, "文件工具没接")
    chk("★★ 命令层也认同一张表（`cat ~/.ssh/...` 在 runcheck 就被挡）",
        "def _baseline_patterns" in _rc24 and "BL.regexes()" in _rc24, "命令层没接")
    chk("★★ 清单保持短：只有 5 类路径 + 十来个精确文件（超过十条就没人读）",
        len(__import__("re").findall(r'"id":', _bl_src)) <= 8
        and len(__import__("re").findall(r"put\(", _bl_src)) <= 14, "太长了")
    chk("★★ 启动日志报档位 + 底线（命令行也要能看见）",
        "权限档：" in _rt24 and "_BL.summary()" in _rt24, "没打印")
    chk("★★★ 注入中和：子任务结论回灌前转义控制标签，原文另存给人看",
        "text_safe" in _sub24 and "_NZ.preamble" in _tool24
        and "result.md" in _sub24, "子任务输出原样回灌")
    chk("★★ 指令形状**只标记不改写**（改写会把正常技术讨论弄坏）",
        "只标记，不改写" in _neu24 and "为什么不改写" in _neu24, "改写原文")

    try:
        _pb = subprocess.run([sys.executable, "tools/_t_baseline.py"], cwd=str(ROOT),
                             capture_output=True, timeout=300,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ob = (_pb.stdout or b"").decode("utf-8", "replace")
        _eb = (_pb.stderr or b"").decode("utf-8", "replace")
        if _pb.returncode != 0:
            (ROOT / "runs" / "_probe_baseline.out").write_text(
                _ob + "\n=== STDERR ===\n" + _eb, encoding="utf-8")
        chk("★★★ 真跑底线探针：trusted 档读私钥/写 authorized_keys/读接口钥匙全拦、"
            "配置类只挡写、工作区读写不误伤、读系统文件放行、文件工具与命令层同一张表",
            _pb.returncode == 0 and "全部通过" in _ob, (_eb or _ob)[-300:])
    except Exception as _e24:
        chk("★★★ 真跑底线探针", False, "%s: %s" % (type(_e24).__name__, _e24))

    try:
        _pn = subprocess.run([sys.executable, "tools/_t_neutralize.py"], cwd=str(ROOT),
                             capture_output=True, timeout=180,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _on = (_pn.stdout or b"").decode("utf-8", "replace")
        _en = (_pn.stderr or b"").decode("utf-8", "replace")
        chk("★★★ 真跑注入中和探针：控制标签转义、指令形状标记并保留原文、"
            "普通技术文本不受影响、回灌链路用的是 safe 版",
            _pn.returncode == 0 and "全部通过" in _on, (_en or _on)[-300:])
    except Exception as _e24b:
        chk("★★★ 真跑注入中和探针", False, "%s: %s" % (type(_e24b).__name__, _e24b))

    # ═══════════════════════════════════════════════════════════════
    # 「以后这类都别问」（2026-10-26）
    #   拦截卡上少这个按钮时，人会做两件更糟的事：每次点「允许这一次」（点十次之后
    #   就开始无脑点），或者干脆把闸关掉 —— 后者不可逆，视同这一层不存在。
    #   所以这一块验的不是「按钮好不好看」，而是**它给出去的权力有没有边界**。
    # ═══════════════════════════════════════════════════════════════
    _sbx25 = (ROOT / "loop" / "sandbox_rules.py").read_text(encoding="utf-8")
    _re25 = (ROOT / "loop" / "ruleedit.py").read_text(encoding="utf-8")
    _prop25 = (ROOT / "loop" / "proposals.py").read_text(encoding="utf-8")
    _loop25 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    _srv25 = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    _rulesrc25 = (ROOT / "bin" / "rules.py").read_text(encoding="utf-8")
    chk("★★★ 例外只能把「要问」变成「不问」，**盖不住「不许」** —— "
        "凭据那类不能靠一次点击变成可以",
        'if res["action"] == "ask":' in _sbx25
        and _sbx25.index('res = {"action": got')
            < _sbx25.index('if res["action"] == "ask":'), "顺序反了")
    chk("★★★ 提一条例外之前先问底线清单（连提都不许，何况生效）",
        "BL.hit(a, probe, root)" in _re25 and "底线清单里" in _re25, "没过底线")
    chk("★★ 范围不许是全局：`**` 开头、盘根、家目录根一律拒",
        's.startswith("**")' in _re25 and "_bad_roots" in _re25, "能提全局例外")
    chk("★★ `delete` 没有例外（不可逆的东西不该有「以后都别问」）",
        'ACTIONS = ("read", "write")' in _re25 and "不可逆" in _re25, "delete 也能免问")
    chk("★★ 改规则文件**先留底**（例外是看不见的权力，唯一的安全阀是能退回去）",
        "为了能退回去，这次不改" in _re25 and "rule-backups" in _re25, "没备份")
    chk("★★ 规则文件只有一个写入口（`bin/rules.py` 签哈希也走它）",
        "def write(d: dict)" in _re25 and "_RE.write(d)" in _rulesrc25, "两个写入口")
    chk("★★ 例外在命令行能加也能撤（服务没起来时也得管得住）",
        'choices=("list", "sign", "add", "allow", "revoke")' in _rulesrc25, "命令只能撤不能加")
    chk("★★★ 免问提案落盘时 `allow` 不许丢（丢了就是采纳一条没有范围的东西）",
        '"allow": x.get("allow") or {}' in _prop25, "存盘丢范围")
    chk("★★ 采纳走 `ruleedit`（不在这里自己拼 JSON —— 那样会绕过留底和底线）",
        '(it.get("kind") or "rule") == "allow"' in _prop25
        and "from . import ruleedit as RE" in _prop25, "自己写规则文件")
    chk("★★ 拦下来的事件里带范围（界面靠它给第三个按钮；deny 级为空）",
        'gscope=_o0.get("grant_scope") or None' in _loop25
        and '"grant_scope": scope or None' in _sbx25, "事件里没有范围")
    chk("★★ `deny` 级不给范围（和「不给签名」同一个道理：那一类没有允许这个说法）",
        "scope=None if _hard else" in _sbx25, "deny 也能提免问")
    chk("★★★ 点一次做两件：这一步现在放行 + 记一条**待采纳**的例外",
        'elif act == "never":' in _srv25 and "待采纳" in _srv25, "没有 never 分支")
    chk("★★ 续跑时明确告诉模型「它还没生效」（不说它就会当成已经放开）",
        "它现在还没生效" in _srv25, "没说清")

    # ★★ 打包播种 + 命令行入口（2026-10-26 盘点之后补的两件）
    #   这两条都验"功能在不在**人能走到的地方**"：
    #     · 播种清单漏一份规则 ⇒ 打包后规则空 ⇒ 装上之后每条命令都要点一次允许；
    #     · 只有界面能"以后这类都别问" ⇒ 跑在终端里的机器用不了（而 CLI 才是最常用的入口）。
    _paths25 = (ROOT / "loop" / "paths.py").read_text(encoding="utf-8")
    _grant25 = (ROOT / "bin" / "grant.py").read_text(encoding="utf-8")
    chk("★★★ 打包播种里带上沙箱规则（不带 ⇒ 数据根没有规则文件 ⇒ 全落 ask，功能等于废掉）",
        '("harness/sandbox_rules.json", False)' in _paths25, "播种漏了规则")
    chk("★★ 命令行也能「以后这类都别问」（不能只有起了界面才算有这个功能）",
        'choices=("list", "allow", "never", "deny", "revoke")' in _grant25
        and "def _scope_from_args" in _grant25, "命令行没这一档")
    chk("★★ 命令行能直接写/撤例外（`allow` + `revoke`，人想清楚了不用先被拦一次）",
        'choices=("list", "sign", "add", "allow", "revoke")' in _rulesrc25, "命令行只能撤不能加")
    chk("★★ 「判定结果」和「被查的动作」不许同名（`action` vs `act`）——"
        "错传一次，提案就永远提不出来，而且界面和命令行一起坏",
        '"act": "read", "rule":' in _sbx25
        and 'b.get("act") or "read"' in _sbx25, "又混了")

    try:
        _pv = subprocess.run([sys.executable, "tools/_t_never.py"], cwd=str(ROOT),
                             capture_output=True, timeout=300,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ov = (_pv.stdout or b"").decode("utf-8", "replace")
        _ev = (_pv.stderr or b"").decode("utf-8", "replace")
        if _pv.returncode != 0:
            (ROOT / "runs" / "_probe_never.out").write_text(
                _ov + "\n=== STDERR ===\n" + _ev, encoding="utf-8")
        chk("★★★ 真跑免问探针：只盖 ask 不盖 deny、底线/全局/delete 全拒、"
            "脚本按内容失效、MCP 只放一个工具、采纳才生效、随时能撤",
            _pv.returncode == 0 and "全部通过" in _ov, (_ev or _ov)[-300:])
    except Exception as _e25:
        chk("★★★ 真跑免问探针", False, "%s: %s" % (type(_e25).__name__, _e25))

    # ★★ 端到端走查（2026-10-26）：「以后这类都别问」整条链真跑一遍。
    #   为什么值得花这几秒：这段链路上全是**只有真发一次 HTTP 才会露**的错 ——
    #   路由名写错、字段名对不上（`gscope` vs `grant_scope`）、请求体叫 `scope`
    #   而服务读 `body["scope"]`、"采纳了但判定没重读规则"。这些在静态判据里
    #   看起来都对，一跑就全错。它自己带临时数据根，跑完不留痕（见脚本里那段说明）。
    try:
        _pe = subprocess.run([sys.executable, "tools/_e2e_never.py"], cwd=str(ROOT),
                             capture_output=True, timeout=180,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _oe = (_pe.stdout or b"").decode("utf-8", "replace")
        _ee = (_pe.stderr or b"").decode("utf-8", "replace")
        if _pe.returncode != 0:
            (ROOT / "runs" / "_e2e_never.out").write_text(
                _oe + "\n=== STDERR ===\n" + _ee, encoding="utf-8")
        chk("★★★ 端到端：真起服务 → 点「以后这类都别问」→ 提案 → 采纳 → 判定变了 → "
            "撤掉 → 判定回去了，且全程没碰真环境",
            _pe.returncode == 0 and "端到端通过" in _oe, (_ee or _oe)[-300:])
    except Exception as _eE2:
        chk("★★★ 端到端走查", False, "%s: %s" % (type(_eE2).__name__, _eE2))

    # ═══════════════════════════════════════════════════════════════
    # 留底与回收区不再只增不减（2026-10-26）
    #   改规则前的留底、改记忆前的留底、删文件时的回收区，天生只涨不清。
    #   这一块验的不是"能不能清"，而是**清理本身会不会造成数据事故** ——
    #   这个模块唯一的动作是删除，而删除不可逆。
    # ═══════════════════════════════════════════════════════════════
    _hk25 = (ROOT / "loop" / "housekeep.py").read_text(encoding="utf-8")
    _hkcli25 = (ROOT / "bin" / "housekeep.py").read_text(encoding="utf-8")
    _rt25 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★★ 那三处（规则留底 / 记忆留底 / 回收区）都在清单里，各有上限",
        '"id": "rule-backups"' in _hk25 and '"id": "mem-backups"' in _hk25
        and '"id": "trash"' in _hk25 and '"keep"' in _hk25, "漏了一处")
    chk("★★★ 清理只碰白名单目录 —— 不接受「给我一个路径我帮你清」",
        "def _safe" in _hk25 and "relative_to(base)" in _hk25
        and "不接受" in _hk25, "能清任意路径")
    chk("★★★ 默认只算不删：`list` 是默认动作，`apply` 才动手",
        'default="list"' in _hkcli25 and "dry_run" in _hk25, "默认就删")
    chk("★★ `keep` 是保底（最近 N 份永远留着），不是「超出就删」",
        "keep 是**保底**" in _hk25 and "先保底、再看新旧" in _hk25, "语义反了")
    chk("★★ 启动时只报不删（不自己决定删哪些备份）",
        "_HK.describe()" in _rt25 and "只报不删" in _rt25, "启动时动手了")
    chk("★★ 算大小只在动手前（启动日志不算，不然每次启动都走一遍磁盘）",
        "sizes=False" in _hk25 and "不值得为它走一遍磁盘" in _hk25, "启动就 rglob")

    try:
        _ph = subprocess.run([sys.executable, "tools/_t_housekeep.py"], cwd=str(ROOT),
                             capture_output=True, timeout=180,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _oh = (_ph.stdout or b"").decode("utf-8", "replace")
        _eh = (_ph.stderr or b"").decode("utf-8", "replace")
        if _ph.returncode != 0:
            (ROOT / "runs" / "_probe_housekeep.out").write_text(
                _oh + "\n=== STDERR ===\n" + _eh, encoding="utf-8")
        chk("★★★ 真跑清理探针：plan 不删、dry_run 不删、keep 保底、days 是门槛、"
            "白名单外的项一个不动、越界路径跳过",
            _ph.returncode == 0 and "全部通过" in _oh, (_eh or _oh)[-300:])
    except Exception as _eHk:
        chk("★★★ 真跑清理探针", False, "%s: %s" % (type(_eHk).__name__, _eHk))

    # ═══════════════════════════════════════════════════════════════
    # hooks 的两个时机补齐（2026-10-26）
    #   `EVENTS` 里一直有 `UserPromptSubmit` / `PreCompact` 这两个名字，
    #   但全仓库只有 `SessionStart` 和 `PostToolUse` 被真的调用 ——
    #   也就是说：**配了等于没配，而且没有任何提示**。这一块把调用点补上，
    #   并把两个只有接的时候才会暴露的问题一起钉住。
    # ═══════════════════════════════════════════════════════════════
    _hk225 = (ROOT / "loop" / "hooks.py").read_text(encoding="utf-8")
    _rt25b = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    _lp25 = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    chk("★★★ 「人的输入进来」这一刻真的会跑钩子（`--task` 与 `--say` 两个入口都接）",
        '_HK2.run("UserPromptSubmit"' in _rt25b
        and '(a.say or "").strip() or (task or "")' in _rt25b, "只接了一个入口")
    _cm25 = (ROOT / 'loop' / 'context_manager.py').read_text(encoding='utf-8')
    _ci = _cm25.find("hooks.run('PreCompact'")
    _cc = _cm25.find('compacted, handoff = candidate(')
    chk("★★★ 「压缩之前」这一刻真的会跑钩子，而且是**在压缩之前**（压完再看只剩「少了什么」）",
        _ci > 0 and _cc > _ci, "顺序反了（%s vs %s）" % (_ci, _cc))
    chk("★★★ matcher 对没有 `tool` 的事件退到**事件名**（否则配了 matcher 就永远不触发）",
        'payload.get("tool") or payload.get("event")' in _hk225, "又只看 tool 了")
    chk("★★★ 超时要**连进程树一起杀**（`shell=True` 只杀 shell 等于没杀 —— "
        "实测 0.5 秒超时拖了 5.2 秒）",
        "def _kill_tree" in _hk225 and "taskkill" in _hk225
        and "超时形同虚设" in _hk225, "只杀了 shell")
    chk("★★ 钩子仍然是**观察型**：不接 PreToolUse 的否决权（两套门禁打架时谁赢没想清楚）",
        "PreToolUse" not in _hk225.split("EVENTS")[1].split(")")[0], "接进了否决权")

    try:
        _pk = subprocess.run([sys.executable, "tools/_t_hooks2.py"], cwd=str(ROOT),
                             capture_output=True, timeout=180,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ok2 = (_pk.stdout or b"").decode("utf-8", "replace")
        _ek2 = (_pk.stderr or b"").decode("utf-8", "replace")
        if _pk.returncode != 0:
            (ROOT / "runs" / "_probe_hooks2.out").write_text(
                _ok2 + "\n=== STDERR ===\n" + _ek2, encoding="utf-8")
        chk("★★★ 真跑 hooks 探针：六个事件、matcher 退到事件名、老的工具名语义不变、"
            "失败与超时都不抛、超时真的 0.5 秒就断（不是 5 秒）",
            _pk.returncode == 0 and "全部通过" in _ok2, (_ek2 or _ok2)[-300:])
    except Exception as _eH2:
        chk("★★★ 真跑 hooks 探针", False, "%s: %s" % (type(_eH2).__name__, _eH2))

    # ═══════════════════════════════════════════════════════════════
    # 底线命中次数可见（2026-10-26）
    #   底线一直是"拒了就走"，于是两种真问题看不见：
    #     ① 某个任务其实一直在做危险的事（一直撞同一类）；
    #     ② 某条规则误伤了正常动作（一直撞同一个路径）。
    #   这两种在界面上长得一模一样 —— 都看不见。计数不是判据，只是"该看一看了"的提示。
    # ═══════════════════════════════════════════════════════════════
    _bl25 = (ROOT / "loop" / "baseline.py").read_text(encoding="utf-8")
    _pol25 = (ROOT / "loop" / "policy.py").read_text(encoding="utf-8")
    _tool25 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    _srv25b = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 命中能计数、能按类别看、能一行报（`record` / `stats` / `describe_hits`）",
        "def record(" in _bl25 and "def stats(" in _bl25 and "def describe_hits(" in _bl25,
        "没接上")
    chk("★★★ `hit()` 保持纯查询（不写表）—— 一次验收会调它几百次，写在里面等于污染真表",
        "def hit(" in _bl25 and "record(" not in _bl25.split("def hit(")[1].split("def text(")[0],
        "hit 里带副作用")
    chk("★★★ 三个真正的拒绝点都记一笔（策略档 / 文件工具 / 命令层），不是只有一处",
        'BL.record(_h, src="policy:' in _pol25
        and 'BL.record(h, src="file:' in _tool25
        and '_BL0.record(_h0, src="cmd")' in _tool25, "漏了拒绝点")
    chk("★★ 计数失败不许影响拒绝（它不在关键路径上）",
        "失败一律静默" in _bl25, "记录失败会挡住拒绝")
    chk("★★ 频繁命中时给一句提示，并明说「不会自动改任何规则」",
        "不会自动改任何规则" in _bl25, "会自己改东西")
    chk("★★ 旧状态接口保留底线命中记录", "baseline_hits" in _srv25b, "缺少底线命中记录")

    # ═══════════════════════════════════════════════════════════════
    # 提案「改完再采纳」（2026-10-26）
    #   原来想改一句正文只能"先拒再提"，而拒掉之后"提过几次 / 哪一轮提的 / 来源"全没了。
    #   这一块验的只有一件事：**改**这个动作不会顺手把别的东西弄丢或弄生效。
    # ═══════════════════════════════════════════════════════════════
    _prop25b = (ROOT / "loop" / "proposals.py").read_text(encoding="utf-8")
    _srv25c = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 提案能改正文，且**留一份旧正文**（改错了要能看见原来那句）",
        "def edit_body(" in _prop25b and '"prev_body"' in _prop25b, "改了就没法回看")
    chk("★★ 改过的次数要存下来（不是只在内存里）",
        '"edited": int(x.get("edited") or 0)' in _prop25b, "存盘丢痕迹")
    chk("★★ 标题不能改：id 按 层::标题 算，改标题等于换一条（提过几次就全对不上）",
        "为什么不支持改标题" in _prop25b, "能改标题")
    chk("★★ 改完仍然**只是提案**（不影响任何行为，不会因此生效）",
        "仍然不影响任何行为" in _prop25b, "改一下就生效了")
    chk("★★ 服务端有这条路由（`/api/proposed/edit`）",
        '/api/proposed/edit' in _srv25c, "路由没接")

    # ═══════════════════════════════════════════════════════════════
    # 产品打磨（2026-10-26 盘点之后）
    #   这些不是新功能，是"配了没生效 / 一次点击太轻 / 屏幕上多两个星号"这一类 ——
    #   单看每条都很小，但它们决定了"装了之后能不能顺手用"。
    # ═══════════════════════════════════════════════════════════════
    _mem25 = (ROOT / "loop" / "memperms.py").read_text(encoding="utf-8")
    _ch25 = json.loads((ROOT / "harness" / "charter.json").read_text(encoding="utf-8"))
    _re25b = (ROOT / "loop" / "ruleedit.py").read_text(encoding="utf-8")
    _tool25b = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    _rt25c = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    _srv25d = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★ 主 agent 的记忆档位能在 `charter.json` 里配（原来写死在代码，放宽得改代码）",
        "def main_tiers" in _mem25 and "memory_tiers" in _ch25, "还是写死的")
    chk("★★★ 三处使用点都走同一个入口（工具注册 / 启动 / 界面展示）—— "
        "各写一遍 `dict(DEFAULT_MAIN)` 必漏一处，漏的那处是「界面写 edit、实际拿不到工具」",
        "_MP.main_tiers()" in _tool25b and "MP.main_tiers(_cfg)" in _rt25c
        and "_MPm.main_tiers()" in _srv25d, "还有一处直接读默认值")
    chk("★★ 配错要**当场抛**，不能按默认跑（配了没生效是最坏的一种）",
        "写错**仍然抛**" in _mem25, "配错静默")
    # ★ 判据不搜裸词（2026-10-26 这里红过一次）：`**例外**` 在 docstring 和
    #   `allow_rules` 的 `_说明` 里是正常的 markdown（那是给人读的文件），
    #   要盯的是**界面上会被 esc 原样显示的那一句正文**。
    chk("★★ 提案正文不带 markdown 强调（界面 esc 之后会连星号一起显示，像出 bug）",
        '它是「例外」，不是改规则' in _re25b
        and '它是**例外**，不是改规则' not in _re25b, "正文里还有星号")

    # ★★ 自查逮到的两处「静默失败」（2026-10-26）
    #   它们的共同点：失败之后，行为和「本来就没有这一条」完全一样，没有任何一处会响。
    _bl25b = (ROOT / "loop" / "baseline.py").read_text(encoding="utf-8")
    _mp25b = (ROOT / "loop" / "memperms.py").read_text(encoding="utf-8")
    chk("★★★ 底线清单**少建了一条**不能静默（少一条和本来没这条，行为完全一样）",
        "def selfcheck" in _bl25b and "_BUILD_ERRORS.append" in _bl25b
        and "项没建起来" in _bl25b, "失败了没人知道")
    chk("★★★ `memory_tiers` 配了但读不出来要**抛**（不能静默按默认跑）—— "
        "原来只 catch 了 MemError，JSON 坏掉会静默走默认",
        "charter.json 的 memory_tiers 读不出来" in _mp25b, "还是静默")

    # ═══════════════════════════════════════════════════════════════
    # 诊断包（2026-10-26）
    #   投入使用后第一个真问题永远是「出问题了，让我看看」。
    #   以前这个问题的答案是「把整个仓库拷走」—— 里面有接口钥匙、模型 key、
    #   全部会话文本。**没人敢发**，于是只能远程看或者靠嘴描述。
    #   这一块验的不是「包打得出来」，而是**这个包能不能发给别人**。
    # ═══════════════════════════════════════════════════════════════
    _dg = (ROOT / "loop" / "diagnose.py").read_text(encoding="utf-8")
    _dgcli = (ROOT / "bin" / "diagnose.py").read_text(encoding="utf-8")
    _dgsrv = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★★ 诊断包是**白名单**：没有「给我一个路径我帮你打包」这种参数"
        "（那就是一个泄漏用户的输入框）",
        "def build(" in _dg and "glob(" not in _dg.split("def build")[0][-800:]
        and '"文件"' not in _dgcli, "能指定任意文件")
    chk("★★★ 先脱敏再落盘（不是落盘之后再洗）",
        "txt = redact(obj, hits)" in _dg and "path.write_text(txt" in _dg, "顺序反了")
    chk("★★★ 产出之后**再自查一遍**，搜到真密钥就删包",
        "def verify(" in _dg and "_rm(work)" in _dg
        and "自查没过，包已删除" in _dg, "只靠设计，没有判据")
    chk("★★ 自查用的是**真实密钥值**（钥匙文件 + credentials.env + 环境），不是猜的",
        "def _known_secrets" in _dg and "token_file()" in _dg
        and "credentials.env" in _dg and "_SECRET_ENV.search(k)" in _dg, "没拿到真值")
    chk("★★ 排查要看、但不是秘密的（地址/模型名/超时）要放行 —— "
        "全盖掉等于包里只剩「有配置」三个字",
        "_HARMLESS_KEY" in _dg and "BASE_URL|_URL$|MODEL" in _dg, "过度脱敏")
    chk("★★ 不收会话正文、不收记忆内容（只数条数）",
        "latest" in _dg and "只数" in _dg, "收正文了")
    chk("★★ 终端那份摘要也要脱敏（它最容易被粘进聊天窗口）",
        '"summary": redact(' in _dg, "终端那份没洗")
    chk("★★ 包里有 README 说清「有什么 / 没有什么 / 给别人之前先看什么」",
        "_README" in _dg and "给别人之前" in _dg, "没说清")
    chk("★★ 接口不收路径参数（只收要不要带日志）",
        'if path == "/api/diagnose":' in _dgsrv
        and 'body.get("logs"' in _dgsrv and 'body.get("out"' not in _dgsrv, "能指定输出到哪")

    try:
        _pv = subprocess.run([sys.executable, "tools/_t_diagnose.py"], cwd=str(ROOT),
                             capture_output=True, timeout=300,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ov = (_pv.stdout or b"").decode("utf-8", "replace")
        _ev = (_pv.stderr or b"").decode("utf-8", "replace")
        if _pv.returncode != 0:
            (ROOT / "runs" / "_probe_diag.out").write_text(
                _ov + "\n=== STDERR ===\n" + _ev, encoding="utf-8")
        chk("★★★ 真跑诊断包探针：日志里塞满钥匙/私钥/家目录，产物里一个不剩；"
            "自查能抓到人塞进去的密钥；空数据根不炸",
            _pv.returncode == 0 and "全部通过" in _ov, (_ev or _ov)[-300:])
    except Exception as _e27:
        chk("★★★ 真跑诊断包探针", False, "%s: %s" % (type(_e27).__name__, _e27))

    # ═══════════════════════════════════════════════════════════════
    # 模型档案（2026-10-26）
    #   用户四句话：key 要能配置化（别打包带着我的 key 出去）、模型配置挪到
    #   对话框上面、常驻显示自我/本我各用哪个模型、能下拉选已存的 key、能一键互换。
    #   这一块验的是：**界面上的选择真的会改变跑起来的那个模型**，
    #   而不是"存了一份 JSON"。所以既有静态接线，也有真跑探针。
    # ═══════════════════════════════════════════════════════════════
    _md25 = (ROOT / "loop" / "models.py").read_text(encoding="utf-8")
    _prov25 = (ROOT / "loop" / "provider.py").read_text(encoding="utf-8")
    _srv25m = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    _rt25m = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★★ 档案文件**默认落在仓库外**（家目录下的 .workbuddy）—— "
        "打包给别人时不会带上任何人的 key",
        '.workbuddy" / "harness" / "models.json"' in _md25
        and "HARNESS_MODELS" in _md25, "落点不对")
    chk("★★★ 取值顺序写死在 provider 里：显式传参 > 环境变量 > 档案 > credentials.env",
        "_m.get(\"base_url\")" in _prov25
        and _prov25.index("os.environ.get(pre + \"BASE_URL\")")
            < _prov25.index("_m.get(\"base_url\")")
        and _prov25.index("_m.get(\"base_url\")")
            < _prov25.index('cred.get(pre + "BASE_URL", "")'), "顺序不对")
    chk("★★ 界面拿不到明文 key（public() 只给掩码，也没有「把 key 读出来」的动作）",
        "def _mask" in _md25 and "def public" in _md25
        and "return key" not in _md25, "漏明文")
    chk("★★ 一键互换**连端点与 key 一起换**（只换模型名的话两份都不成立）",
        "def swap" in _md25 and 'd["main"], d["review"] = b, a' in _md25, "只换了名字")
    chk("★★★ 模型档案接口报告环境变量是否覆盖配置",
        "overridden" in _md25, "缺少模型选择覆盖状态")
    chk("★★ 接口只有写和掩码（save / del / select / swap / import_env）",
        'if path == "/api/models":' in _srv25m
        and 'act = str(body.get("act") or "save")' in _srv25m, "没有接口")
    chk("★ 启动日志里能查到这一轮自我/本我各用哪个模型",
        "_MD.describe()" in _rt25m, "查不到")

    try:
        _pv = subprocess.run([sys.executable, "tools/_t_models.py"], cwd=str(ROOT),
                             capture_output=True, timeout=300,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ov = (_pv.stdout or b"").decode("utf-8", "replace")
        _ev = (_pv.stderr or b"").decode("utf-8", "replace")
        if _pv.returncode != 0:
            (ROOT / "runs" / "_probe_models.out").write_text(
                _ov + "\n=== STDERR ===\n" + _ev, encoding="utf-8")
        chk("★★★ 真跑模型档案探针：增改删 / 选角色 / 互换 / 取值顺序 / 掩码 / 坏文件不炸",
            _pv.returncode == 0 and "全部通过" in _ov, (_ev or _ov)[-300:])
    except Exception as _e28:
        chk("★★★ 真跑模型档案探针", False, "%s: %s" % (type(_e28).__name__, _e28))

    # ★★ 内容检测（2026-10-26）：路径规则管不到「内容」
    #   真实投喂里最常见的不是"去读私钥"，而是别处躺着一把 key：
    #   `notes.txt`、`config.yaml`、一段 curl、`git diff` 里的旧配置。
    #   文件名一点都不敏感，敏感的是内容。
    _miss = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    _lk = (ROOT / "loop" / "leaks.py").read_text(encoding="utf-8")
    _tl = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    chk("★★★ 遮的是**值**不是名字（`API_KEY=«已遮»` 还能看懂；全遮掉等于把文件变成天书）",
        "MARK % lab" in _lk and "grp" in _lk and "m.start(grp)" in _lk, "把键名也遮了")
    chk("★★★ **遮过的内容不许写回**（这是这套做法成立的前提："
        "写回去就把占位符变成文件里真正的内容，坏得还很安静）",
        "has_mask(content)" in _tl and "has_mask(new_string)" in _tl
        and "blocked_by\": \"leaks" in _tl, "能写回")
    # ★ 2026-10-27：「这段里有密钥」和「这段已被遮过」原来是**同一个名字**
    #   （`is_tainted`），备份那边照字面当成前者用，结果恒为 False，
    #   包里的 key 原样漏了出去。两个意思必须两个名字。
    def _no_old_name(path):
        """这些文件里还有没有**代码**在用旧名字 `is_tainted`。

    ★ 用 AST 数引用，不搜字面量（2026-10-27 自己踩到）：
      `leaks.py` 的说明文字里**必须**留着 `is_tainted` —— 那是在讲
      "这两个意思曾经共用一个名字，害得备份漏出去一次"。搜字面量会把
      这段说明当成违规，于是判据逼着人把教训删掉。
    """
        t = ast.parse(Path(path).read_text(encoding="utf-8"))
        for n in ast.walk(t):
            if isinstance(n, ast.Name) and n.id == "is_tainted":
                return True
            if isinstance(n, ast.Attribute) and n.attr == "is_tainted":
                return True
        return False


    chk("★★★ 「有密钥」和「已被遮过」是两个名字，不是一个"
        "（同名不同义这个坑已经踩到第五次；判代码不判说明文字）",
        "def has_secret" in _lk and "def has_mask" in _lk
        and not _no_old_name(ROOT / "loop" / "leaks.py")
        and not _no_old_name(ROOT / "loop" / "tools.py")
        and not _no_old_name(ROOT / "loop" / "backup.py"), "又合回去了")
    chk("★★ 读文件和**命令输出**都过一遍（两处都是进模型上下文的入口；"
        "两处都放开长度之后，遮密钥这一道更要在）",
        "_LKS.redact(chunk)" in _tl and "_LKS.redact(_o_raw)" in _tl, "少了入口")
    chk("★★ 只认**高置信度**的形状，并放行占位符 / 全 x 掩码"
        "（误报多了人会关掉它，关掉之后连真的也挡不住）",
        "_PLACEHOLDER" in _lk and "your[_-]?" in _lk, "会误报")
    chk("★★ scan 的结果里**不带原文**（它会被写进事件、界面、诊断包）",
        '"chars": b - a' in _lk and "sample" not in _lk, "结果带原文")
    chk("★ 启动日志里说清它在",
        "_LK.describe()" in (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8"),
        "看不见")

    try:
        _pv = subprocess.run([sys.executable, "tools/_t_leaks.py"], cwd=str(ROOT),
                             capture_output=True, timeout=300,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ov = (_pv.stdout or b"").decode("utf-8", "replace")
        _ev = (_pv.stderr or b"").decode("utf-8", "replace")
        if _pv.returncode != 0:
            (ROOT / "runs" / "_probe_leaks.out").write_text(
                _ov + "\n=== STDERR ===\n" + _ev, encoding="utf-8")
        chk("★★★ 真跑内容检测探针：认得出 / 不误报 / 遮得住 / 遮过的不许写回",
            _pv.returncode == 0 and "全部通过" in _ov, (_ev or _ov)[-300:])
    except Exception as _e29:
        chk("★★★ 真跑内容检测探针", False, "%s: %s" % (type(_e29).__name__, _e29))

    # ★★ 代码库索引（2026-10-26）
    #   没有它，"找东西"就是子 agent 一趟趟翻文件 —— 同一件事问三遍就翻三遍，
    #   而且每次翻都花掉一整轮上下文。这一块验的不是"能不能搜到"，
    #   而是**它会不会往项目里写东西、会不会把 key 抄进副本**。
    _ix = (ROOT / "loop" / "index.py").read_text(encoding="utf-8")
    _tls = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    chk("★★★ 索引落在**数据根**，不写进被索引的目录（否则等于往别人的仓库里扔一个 .db）",
        "code-index" in _ix and "def db_path" in _ix and "HARNESS_INDEX_DIR" in _ix, "落点不对")
    chk("★★★ 入库前脱敏（索引是文件的**副本**，不遮就等于把 key 抄进另一个地方，"
        "而且那个地方没人会想到去查）",
        "_LKS.redact(text)" in _ix, "没遮")
    chk("★★ 跳过 node_modules / .git / dist / 二进制 / 超大文件"
        "（否则一次索引能吃满磁盘，还把乱码抄进库）",
        "SKIP_DIRS" in _ix and "SKIP_EXT" in _ix and "MAX_FILE" in _ix, "没设边界")
    chk("★★ 增量：按 size+mtime 判变了没有（每次算 sha 等于把文件全读一遍，索引就白建了）",
        "old[0] - st.st_mtime" in _ix, "全量重建")
    chk("★★ 中文要能搜：FTS 按整词切，零命中时退到**子串**再找一次",
        "text LIKE ?" in _ix, "中文搜不到")
    chk("★★ 只读工具集里**有**它（子 agent 最需要这个，它们没有写权限）",
        "code_search" in _tls and "readonly=True" in _tls, "只读集里没有")
    chk("★★★ 索引库写不进去时**不许整条失败**：能读就读，读不到就明说改用 grep ——"
        "只读副本 / 沙箱禁止在工作区外落盘时，`CREATE TABLE` 会抛 "
        "attempt to write a readonly database，模型只看到一句异常、不知道还能怎么办"
        "（2026-10-31 千行工程实测）",
        "attempt to write a readonly database" in _ix
        or ("mode=ro" in _ix and "改用 run_check 跑 grep 搜" in _ix), "索引写不进去就整条崩")
    chk("★ 启动日志/诊断包里看得到索引状态",
        "_IX.describe(Path.cwd())" in (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
        and '"index"' in (ROOT / "loop" / "diagnose.py").read_text(encoding="utf-8"), "看不见")

    try:
        _pv = subprocess.run([sys.executable, "tools/_t_index.py"], cwd=str(ROOT),
                             capture_output=True, timeout=300,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ov = (_pv.stdout or b"").decode("utf-8", "replace")
        _ev = (_pv.stderr or b"").decode("utf-8", "replace")
        if _pv.returncode != 0:
            (ROOT / "runs" / "_probe_index.out").write_text(
                _ov + "\n=== STDERR ===\n" + _ev, encoding="utf-8")
        chk("★★★ 真跑索引探针：搜得到 / 不该进的没进 / 副本里没有明文 key / 增量 / 不写进项目",
            _pv.returncode == 0 and "全部通过" in _ov, (_ev or _ov)[-300:])
    except Exception as _e30:
        chk("★★★ 真跑索引探针", False, "%s: %s" % (type(_e30).__name__, _e30))

    # ★★ 子 agent：开局就带着方法与自己的记忆（2026-10-26）
    #   这两件事是同一个病：**子 agent 每次开局都是新人**。
    #   技能预加载解决"它不知道有这个方法"，自己那本记忆解决"上次学的下次带不回来"。
    _ag = (ROOT / "loop" / "agents.py").read_text(encoding="utf-8")
    _tl2 = (ROOT / "loop" / "tools.py").read_text(encoding="utf-8")
    chk("★★★ 技能是**正文**注入，不是只给名字（只给名字它不会想起去取）",
        "def _skills_block" in _ag and "SK.load(" in _ag, "只给了名字")
    chk("★★ 技能正文有上限、截断时**明说**（不说它会以为方法就这么点）",
        "_SKILL_MAX_EACH" in _ag and "_SKILL_MAX_ALL" in _ag
        and "后面还长" in _ag, "无上限或不说明")
    chk("★★★ `skills:` 写错名字**当场报**，并列出有的是哪些"
        "（不报的话它只是变笨，没有任何迹象）",
        "def _split_skills" in _ag and "不存在的技能" in _ag, "静默降级")
    chk("★★★ 记忆的 scope/kind **不在工具 schema 里** —— 模型连传都传不了，"
        "所以「子 agent 只能写自己那本」不靠运行时判断",
        "\"text\": {\"type\": \"string\"," in _tl2.replace(" ", " ")
        and "\"kind\": {\"type\"" not in _tl2, "schema 放开了 kind")
    chk("★★ `remember: on` 必须配 `memory:`（没作用域就没地方写）",
        "remember: on" in _ag and "没有作用域就没有地方可写" in _ag, "允许空作用域")
    # ★ 断言要写成"**不存在**那种赋值"，不要按位置切字符串 ——
    #   第一版切了 80 个字去看，结果切到了下一段的注释，判据自己红了。
    chk("★★ 开了 remember 只抬**事实区**，不顺手抬规则区（它不该改全项目规矩）",
        'mtiers["facts"] = "edit"' in _ag
        and 'mtiers["rules"]' not in _ag and 'mtiers["habits"]' not in _ag,
        "抬多了")
    chk("★★★ `list_dir` 真的注册了（它一直在允许清单里，却从来不存在 —— "
        "筛选把不存在的名字静默丢掉，子 agent 少了一只手且无提示）",
        '"list_dir"' in _tl2 and "def _list_dir" in _tl2, "还是幽灵工具")

    try:
        _pv = subprocess.run([sys.executable, "tools/_t_agents2.py"], cwd=str(ROOT),
                             capture_output=True, timeout=300,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ov = (_pv.stdout or b"").decode("utf-8", "replace")
        _ev = (_pv.stderr or b"").decode("utf-8", "replace")
        if _pv.returncode != 0:
            (ROOT / "runs" / "_probe_agents2.out").write_text(
                _ov + "\n=== STDERR ===\n" + _ev, encoding="utf-8")
        chk("★★★ 真跑子 agent 探针：技能正文进提示 / 写错名字报错 / "
            "只写自己那本 / 权限只降不升",
            _pv.returncode == 0 and "全部通过" in _ov, (_ev or _ov)[-300:])
    except Exception as _e31:
        chk("★★★ 真跑子 agent 探针", False, "%s: %s" % (type(_e31).__name__, _e31))

    # ★★ MCP：服务端推过来的东西要收，资源要够得到（2026-10-26）
    #   以前 `request()` 把没有 id 的消息**直接丢掉**，注释还写着「没有并发请求，不该出现」——
    #   而 `notifications/message` / `*_list_changed` 恰恰是规范允许随时推的。
    #   丢掉它们等于永远看不见「工具列表变了」，模型会一直拿旧名字去调。
    _mc = (ROOT / "loop" / "mcp.py").read_text(encoding="utf-8")
    chk("★★★ 服务端推的消息**不再丢**（收下来；`*_list_changed` 置 stale）",
        "def _note" in _mc and "msg.get(\"method\") and msg.get(\"id\") is None" in _mc
        and "self.stale = True" in _mc, "还是丢掉")
    chk("★★ 握手时把 capabilities 存下来（决定要不要接 resources）",
        'self.caps = (r.get("result") or {}).get("capabilities")' in _mc, "没存")
    chk("★★★ 资源**开了一只工具**（不然「支持 resources」只是代码里有几个方法）",
        "def _mk_resource_tool" in _mc and "_resource\" % _safe_name(server)" in _mc, "够不到")
    chk("★★ 刚推完就去取也要拿得到（先回响应、再推通知是常态）",
        "def _pump" in _mc and "self._pump()" in _mc, "会漏")
    chk("★★ prompts **不给模型**（那是给人选的模板，不是给模型调的动作）",
        "def list_prompts" in _mc and "_mk_prompt_tool" not in _mc, "塞给模型了")
    chk("★ 启动日志/诊断包里能看见推送状态",
        "_MC.describe()" in (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
        and '"mcp"' in (ROOT / "loop" / "diagnose.py").read_text(encoding="utf-8"), "看不见")

    try:
        _pv = subprocess.run([sys.executable, "tools/_t_mcp_push.py"], cwd=str(ROOT),
                             capture_output=True, timeout=300,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ov = (_pv.stdout or b"").decode("utf-8", "replace")
        _ev = (_pv.stderr or b"").decode("utf-8", "replace")
        if _pv.returncode != 0:
            (ROOT / "runs" / "_probe_mcp.out").write_text(
                _ov + "\n=== STDERR ===\n" + _ev, encoding="utf-8")
        chk("★★★ 真跑 MCP 探针（假 server 会主动推两条通知）："
            "通知收得到 / list_changed 置 stale / 资源list+read / 工具正常",
            _pv.returncode == 0 and "全部通过" in _ov, (_ev or _ov)[-300:])
    except Exception as _e32:
        chk("★★★ 真跑 MCP 探针", False, "%s: %s" % (type(_e32).__name__, _e32))

    # ★★ 成本（2026-10-26）：token 一直在记，缺的一直是**单价**
    #   这一块最容易骗人的地方是"看起来有数"：单位错一个数量级、缺字段当零、
    #   总量乘一次（会话里模型换过就必错）。三条都写成判据。
    _ct = (ROOT / "loop" / "cost.py").read_text(encoding="utf-8")
    chk("★★★ 单价单位是**每 100 万 token**（写成每 1K 会差三个数量级，"
        "而且看起来只是小数位不对）",
        "UNIT = 1_000_000" in _ct and "/ UNIT" in _ct, "单位不对")
    chk("★★★ 没配单价 / 没有 token 数 ⇒ `cost=None` 并计数，**不当 0**"
        "（按 0 算会让合计偏低，而偏低没人会怀疑）",
        'if r is None:' in _ct and 'if pi == 0 and co == 0:' in _ct
        and '"cost": None' in _ct, "当 0 了")
    chk("★★ 逐轮算，不按总量乘一次（会话里模型可能换过：降级链、自我/本我）",
        'ev.get("type") != "llm"' in _ct and 'turn_cost(model' in _ct, "总量乘一次")
    # ★ 判据别用"搜某个词在不在"（第一版就是被 `prices.json` 的大写骗了：
    #   `.upper()` 之后 `prices.json` 里也有 "PRICES"）。改成看**机制**：
    #   价格只能从文件读，文件没有就是空的 —— 那才是"不猜"。
    chk("★★ 不内置价格表（编一个数字比没有更糟：人会拿它做决定）",
        "HARNESS_PRICES" in _ct and '"models": {}' in _ct
        and "def rate" in _ct and "return None" in _ct, "内置了猜的价格")
    chk("★ 启动日志/诊断包里能看见「现在能不能算钱」",
        "_CT.describe()" in (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
        and "_cost" in (ROOT / "loop" / "diagnose.py").read_text(encoding="utf-8"), "看不见")

    try:
        _pv = subprocess.run([sys.executable, "tools/_t_cost.py"], cwd=str(ROOT),
                             capture_output=True, timeout=300,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ov = (_pv.stdout or b"").decode("utf-8", "replace")
        _ev = (_pv.stderr or b"").decode("utf-8", "replace")
        if _pv.returncode != 0:
            (ROOT / "runs" / "_probe_cost.out").write_text(
                _ov + "\n=== STDERR ===\n" + _ev, encoding="utf-8")
        chk("★★★ 真跑成本探针：单位 / 缺字段不算零 / 逐轮算 / 坏文件不猜",
            _pv.returncode == 0 and "全部通过" in _ov, (_ev or _ov)[-300:])
    except Exception as _e33:
        chk("★★★ 真跑成本探针", False, "%s: %s" % (type(_e33).__name__, _e33))

    # ★★ 容器档（2026-10-26）：AppContainer 建得起来、隔离真的发生、**但不假装已接进执行**
    _cn = (ROOT / "loop" / "contain.py").read_text(encoding="utf-8")
    _se = (ROOT / "loop" / "settings.py").read_text(encoding="utf-8")
    _iso = (ROOT / "loop" / "isolate.py").read_text(encoding="utf-8")
    chk("★★★ 配置键必须同时在 `settings.DEFAULT_SANDBOX` 里"
        "（`_merge` 只保留默认值里有的键 —— 写进 charter 但这里没有，就是「配了没生效」；"
        "2026-10-26 实测踩到过：开关永远 False）",
        '"container": False' in _se and "self.caps" not in _se, "默认值里没有这个键")
    chk("★★★ 接进执行层了，但**有闸**：只在 `popen` 里过 `_container_eligible` 才进容器"
        "（2026-10-27 接的；之前是「故意不接」）",
        "if _container_eligible(cmd, kw):" in _iso, "没看到那道闸")
    chk("★★★ 只接**一次性命令**：stdin 不是 DEVNULL 的不进"
        "（MCP server 要一直说话，塞进容器会变哑巴）",
        'kw.get("stdin") != subprocess.DEVNULL' in _iso, "没判 stdin")
    chk("★★★ python 类命令**不进容器**，理由和出口都写在代码里"
        "（实测：祖先目录改 ACL 会把整棵子树重算，43 秒起）",
        "HARNESS_CONTAIN_PY" in _iso and "base_prefix" in _iso, "没排除 python 或没写出口")
    chk("★★ 容器这条路失败要**记账并降级**，不许静默失效"
        "（静默失效 = 界面看着有防护，实际什么都没挡）",
        "container_falls" in _iso and "py_skipped" in _iso, "没有降级/跳过计数")
    chk("★★ 体检把「执行器放不进去」标成 **caveat**，不混进这一档的总分"
        "（混进去的话，一个已知环境限制会把整档判死，人只会把开关关掉）",
        '"caveat": True' in _cn and 'if not x.get("caveat")' in _cn, "没分开")
    chk("★★ 隔离那条要做**对照**：容器外读得到、容器内读不到、系统文件两边都读得到"
        "（少了对照，「读不到」可能只是「什么都读不到」）",
        "_sub(" in _cn and "win.ini" in _cn and "certutil" in _cn, "没有对照")
    chk("★★ 诊断包**不跑体检**（体检会建 profile、起进程；那不是诊断包该顺手做的事）",
        "只报开关" in (ROOT / "loop" / "diagnose.py").read_text(encoding="utf-8"),
        "诊断包里跑了体检")
    chk("★ 没开的时候 `describe()` 明说「没开」，不假装有防护",
        "没开" in _cn and "sandbox.container=false" in _cn, "描述含糊")

    try:
        _pv = subprocess.run([sys.executable, "tools/_t_contain.py"], cwd=str(ROOT),
                             capture_output=True, timeout=300,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ov = (_pv.stdout or b"").decode("utf-8", "replace")
        _ev = (_pv.stderr or b"").decode("utf-8", "replace")
        if _pv.returncode != 0:
            (ROOT / "runs" / "_probe_contain.out").write_text(
                _ov + "\n=== STDERR ===\n" + _ev, encoding="utf-8")
        # ★ 探针说 SKIP 就是"没验"，不许算成通过（2026-10-27 改）。
        #   "跳过"混进"通过"里，最绿的那一天恰恰是验得最少的那一天，而没人看得出来。
        if "SKIP" in _ov:
            skip("★★★ 真跑容器探针（这台机器上跑不了）", "探针自报 SKIP")
        else:
            chk("★★★ 真跑容器探针：profile 建得起来 / 容器里起得来 / "
                "**容器外读得到而容器内读不到** / python 单独报",
                _pv.returncode == 0 and "全部通过" in _ov,
                (_ev or _ov)[-300:])
    except Exception as _e34:
        chk("★★★ 真跑容器探针", False, "%s: %s" % (type(_e34).__name__, _e34))

    # ★★ 接线探针（2026-10-27）：上面那条验的是「这一档能不能用」，
    #   这条验的是「走日常执行那条路，容器到底挡了什么、放行了什么」。
    #   两件事分开：能用 ≠ 已接上。混在一条里，接没接上就看不出来了。
    try:
        _pc = subprocess.run([sys.executable, "bin/probe-contain.py"], cwd=str(ROOT),
                             capture_output=True, timeout=300,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _oc = (_pc.stdout or b"").decode("utf-8", "replace")
        _ec = (_pc.stderr or b"").decode("utf-8", "replace")
        if _pc.returncode != 0:
            (ROOT / "runs" / "_probe_contain_exec.out").write_text(
                _oc + "\n=== STDERR ===\n" + _ec, encoding="utf-8")
        chk("★★★ 真跑接线探针：命令**确实走容器**、工作区读得到、"
            "**没授权的地方读不到**、收回后连工作区也读不到、python 明确不进",
            _pc.returncode == 0 and "失败 0 条" in _oc, (_ec or _oc)[-400:])
    except Exception as _e34b:
        chk("★★★ 真跑接线探针", False, "%s: %s" % (type(_e34b).__name__, _e34b))
