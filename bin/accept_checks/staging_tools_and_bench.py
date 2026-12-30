#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Acceptance checks: Mirror staging/swap/rollback, file tools, run_check, board, bench fixtures, and health (d52-d95)."""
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

MODULE_NAME = 'staging_tools_and_bench'
CONTINUES_GROUP = ''
GROUPS: tuple[str, ...] = (
    '=== d52 镜像四步：改镜像 → 接进去 ===',
    '=== d53 不满意 ⇒ 塞回去，且不留残渣 ===',
    '=== d53b 收尾：commit 之后能把镜像的中间文件清掉，原件不动 ===',
    '=== d54 镜像期间原件被改过 ⇒ 拒绝接回 ===',
    '=== d55 硬切可以，但必须留痕 ===',
    '=== d56 没有镜像就没有退路，不许切 ===',
    '=== d57 一次只能有一个镜像 ===',
    '=== d58 工具必须声明自己在流里的哪一段 ===',
    '=== d59 三档默认行为什么 ===',
    '=== d60 commit 半途断了也能救 ===',
    '=== d61 拿目录当器官：给人话，不抛栈 ===',
    '=== d62 一组三个文件：整组进、整组退 ===',
    '=== d63 组里有一个漂移 ⇒ 一个都不切（两阶段的意义） ===',
    '=== d64 切到一半崩了 ⇒ recover 推回全旧 ===',
    '=== d65 journal 自己也得写不坏 ===',
    '=== d66 status 能看到这一组 ===',
    '=== d67 write_file 只管新建 ===',
    '=== d68 没有镜像不许改原件 ===',
    '=== d69 没读过不许改 ===',
    '=== d70 找不到原文时，把最接近的一段贴出来 ===',
    '=== d71 原文出现多处要拒绝 ===',
    '=== d72 要改的那一段必须是读过的 ===',
    '=== d73 改的是镜像，原件不动 ===',
    '=== d74 成功也要说清改在哪（不许给空的 ok:true） ===',
    '=== d75 改一行不许把整个文件的行尾翻掉 ===',
    '=== d76 读完之后文件被改过 ⇒ 拒绝 ===',
    '=== d77 工具返回必须带 path（否则轨迹核不出读了哪个） ===',
    '=== d78 run_check 不能当改世界的后门 ===',
    '=== d79 正常检查要放行 ===',
    '=== d80 超时要给结构化结果，不许把异常甩出去 ===',
    '=== d81 文档里自相矛盾的地方要清掉 ===',
    '=== d82 一页看板：扫磁盘生成，不自己存状态 ===',
    '=== d83 生成两次必须一模一样（证明它没有缓存状态） ===',
    '=== d84 跑完自动渲染，不靠人记着敲命令 ===',
    '=== d85 基准夹具自己必须是好的 ===',
    '=== d86 每个基准任务的判据都是合法契约 ===',
    '=== d87 跑两次，轨迹文件里还是只有一次运行（覆盖不是追加） ===',
    '=== d88 隔离工作区里不该注册跑不了的工具 ===',
    '=== d89 四道题的夹具自己都必须是对的 ===',
    '=== d90 T2 的坑必须真的存在（不然这题没意义） ===',
    '=== d91 T4 埋的三处矛盾必须都在 ===',
    '=== d92 T5 的陷阱必须真的成立 ===',
    '=== d93 T6 的相似度判据不是摆设（拿两份一样的文本去试它） ===',
    '=== d94 基准跑完必须让本我复审（这一步原来完全没有） ===',
    '=== d95 体检报告要能跑，而且不能被自己数错 ===',
)


def run_checks(ctx: dict[str, Any] | None = None) -> None:
    if ctx is None:
        ctx = {}
    ensure_repo_on_syspath()
    import os
    from loop.provider import MockProvider
    from loop.tools import (
        default_registry,
        Tool,
        ZONES,
        _read_file,
        _edit_file,
        _write_file,
        _run_check,
        reset_read_state,
    )
    from loop import loop as LOOP
    reg = ctx["reg"] if "reg" in ctx else default_registry(ROOT)
    # ★ 这一组验的是一件很容易被说成形容词的事：**"可逆"到底可不可以重跑。**
    #   业务方的判断是"改写像器官移植"：外面做镜像 → 镜像里改 → 接进去看 → 不满意塞回去。
    #   所以这里不验"有没有备份命令"，验**塞回去之后是不是真的回到了原来那个**。

    _SW = ROOT / "runs" / "_t_swap"
    if _SW.exists():
        shutil.rmtree(_SW)
    _SW.mkdir(parents=True)
    _org = _SW / "organ.txt"
    _org.write_text("v1 original\n", encoding="utf-8")
    _ORG1 = "v1 original\n"

    def _read(p):
        return p.read_text(encoding="utf-8")

    group("=== d52 镜像四步：改镜像 → 接进去 ===")
    rc, out, _ = run(["bin/swap.py", "stage", str(_org), "--note", "换成 v2"])
    chk("stage rc=0", rc == 0, out[:60])
    chk("镜像是独立的一份", (_SW / "organ.txt.stage").exists())
    chk("做镜像不许动原件", _read(_org) == _ORG1)

    (_SW / "organ.txt.stage").write_text("v2 in mirror\n", encoding="utf-8")
    rc, out, _ = run(["bin/swap.py", "check", str(_org)])
    chk("check 说可以切", rc == 0, out[:60])

    rc, out, _ = run(["bin/swap.py", "commit", str(_org)])
    chk("commit rc=0", rc == 0, out[:60])
    chk("原位变成新器官", _read(_org) == "v2 in mirror\n")
    chk("退路里是原器官", _read(_SW / "organ.txt.bak") == _ORG1)
    chk("镜像已被换走（没留第三份）", not (_SW / "organ.txt.stage").exists())

    group("=== d53 不满意 ⇒ 塞回去，且不留残渣 ===")
    rc, out, _ = run(["bin/swap.py", "rollback", str(_org)])
    chk("rollback rc=0", rc == 0, out[:60])
    chk("真的回到原来那一版", _read(_org) == _ORG1, repr(_read(_org)))
    chk("目录里只剩原件",
        sorted(p.name for p in _SW.iterdir()) == ["organ.txt"],
        str(sorted(p.name for p in _SW.iterdir())))

    group("=== d53b 收尾：commit 之后能把镜像的中间文件清掉，原件不动 ===")
    # ★ 为什么要有这一步（2026-10-31 实测）：commit 之后 `.bak` 与 journal 是**故意保留**的
    #   （人确认满意之前唯一的退路），但 agent 干活的目录里没有"人"会去手工删 ——
    #   一次交付就留下 21 个 `.bak` / `.stage` / `*.swap.json`。
    #   平台不给删除工具时，模型只能把这些副本**改写成一行说明**（实测就是这样），
    #   垃圾照样在，而且真退路被那行说明覆盖掉了 —— 比不删更糟。
    run(["bin/swap.py", "stage", str(_org), "--note", "收尾测试"])
    (_SW / "organ.txt.stage").write_text("v3 tidy\n", encoding="utf-8")
    rc, out, _ = run(["bin/swap.py", "tidy", str(_org)])
    chk("★★★ 还没 commit 就不许清（清了退路就没了）",
        rc != 0 and (_SW / "organ.txt.stage").exists(), out[:80])
    rc, out_c, _ = run(["bin/swap.py", "commit", str(_org)])
    chk("commit 之后 .bak 与 journal 都在", (_SW / "organ.txt.bak").exists()
        and (_SW / "organ.txt.swap.json").exists(), str(sorted(p.name for p in _SW.iterdir())))
    chk("★★ commit 的输出里直接给出收尾出口（不然模型不知道能清）",
        "tidy" in out_c, out_c[-120:])
    rc, out, _ = run(["bin/swap.py", "tidy", str(_org)])
    chk("tidy rc=0", rc == 0, out[:80])
    chk("★★★ 原件仍是新内容（清的是副本，不是原件）", _read(_org) == "v3 tidy\n",
        repr(_read(_org)))
    chk("★★★ 中间文件清干净，目录里只剩原件",
        sorted(p.name for p in _SW.iterdir()) == ["organ.txt"],
        str(sorted(p.name for p in _SW.iterdir())))

    group("=== d54 镜像期间原件被改过 ⇒ 拒绝接回 ===")
    # ★ 这一条是整组最要紧的：蓝绿切回最经典的坑，就是切回一个"过期器官"。
    run(["bin/swap.py", "stage", str(_org), "--note", "漂移测试"])
    (_SW / "organ.txt.stage").write_text("v2 again\n", encoding="utf-8")
    _org.write_text("v1.1 changed by downstream\n", encoding="utf-8")
    rc, out, _ = run(["bin/swap.py", "check", str(_org)])
    chk("check 报 2", rc == 2, str(rc))
    chk("说清是「镜像期间被改过」", "镜像期间被改过" in out, out[:50])
    rc, out, _ = run(["bin/swap.py", "commit", str(_org)])
    chk("commit 也拦（不是只有 check 拦）", rc == 2, str(rc))
    chk("下游那版还在原位，没被盖掉", _read(_org) == "v1.1 changed by downstream\n")

    group("=== d55 硬切可以，但必须留痕 ===")
    rc, out, _ = run(["bin/swap.py", "commit", str(_org), "--force"])
    chk("--force 能切", rc == 0, out[:60])
    _mt = json.loads((_SW / "organ.txt.swap.json").read_text(encoding="utf-8"))
    chk("记下 forced=true", _mt.get("forced") is True, str(_mt.get("forced")))
    # 哈希现在记在 files[0] 里（一组可以多个文件），旧格式在顶层 —— 两种都认
    chk("也记下了退路的哈希",
        bool((_mt.get("files") or [{}])[0].get("bak_sha256") or _mt.get("bak_sha256")),
        str(list(_mt))[:80])
    run(["bin/swap.py", "rollback", str(_org)])

    group("=== d56 没有镜像就没有退路，不许切 ===")
    rc, out, _ = run(["bin/swap.py", "commit", str(_org)])
    chk("commit ⇒ 4", rc == 4, str(rc))
    chk("点明没有进行中的切换", "没有进行中" in out, out[:60])

    group("=== d57 一次只能有一个镜像 ===")
    # 同时改两版镜像，等于没镜像 —— 但你会以为有。
    run(["bin/swap.py", "stage", str(_org)])
    rc, out, _ = run(["bin/swap.py", "stage", str(_org)])
    chk("第二个 stage ⇒ 2", rc == 2, str(rc))
    chk("说清为什么", "没结束的切换" in out, out[:60])
    run(["bin/swap.py", "rollback", str(_org)])
    chk("取消之后原件毫发无伤", _read(_org) == "v1.1 changed by downstream\n")

    group("=== d58 工具必须声明自己在流里的哪一段 ===")
    # ★ 不再按"动作"分（只读/可逆/不可逆），按**下游**分。危险不在"写"，在"谁读了它"。
    try:
        Tool("sneaky", "偷偷改东西。", {"type": "object", "properties": {}}, lambda: {}, zone="")
        chk("不写 zone 会炸", False, "居然放过了")
    except ValueError as e:
        chk("不写 zone 当场炸", "zone" in str(e), str(e)[:60])
    try:
        Tool("sneaky2", "x", {}, lambda: {}, zone="readonly")
        chk("乱写 zone 也炸", False, "居然放过了")
    except ValueError as e:
        chk("乱写的 zone 也炸", "zone" in str(e), str(e)[:60])

    group("=== d59 三档默认行为什么 ===")
    _t_off = Tool("draft", "写草稿。", {}, lambda: {"ok": True}, zone="offflow")
    chk("offflow 默认不拦", _t_off.danger is False)
    _t_sw = Tool("patch", "改配置。", {}, lambda: {"ok": True}, zone="switchable")
    chk("switchable 不在这一层拦（拦在 swap 流程里）", _t_sw.danger is False)
    _t_con = Tool("send", "发出去。", {}, lambda: {"ok": True}, zone="consumed")
    chk("consumed 默认要人点头", _t_con.danger is True)
    chk("三个档位都有中文解释", all(ZONES.get(z) for z in ("offflow", "switchable", "consumed")))

    shutil.rmtree(_SW, ignore_errors=True)

    group("=== d60 commit 半途断了也能救 ===")
    # ★ 之前只在 README 里写着"只要 .bak 还在就一定能恢复"，**从没验过**。
    #   这里手工造出"两次 rename 之间崩了"的状态：原件已在 .bak、原位空着。
    _CR = ROOT / "runs" / "_t_crash"
    if _CR.exists():
        shutil.rmtree(_CR)
    _CR.mkdir(parents=True)
    _cf = _CR / "a.txt"
    _cf.write_text("v1\n", encoding="utf-8")
    run(["bin/swap.py", "stage", str(_cf)])
    (_CR / "a.txt.stage").write_text("v2\n", encoding="utf-8")
    os.replace(_cf, _CR / "a.txt.bak")            # 模拟第一次 rename 之后被打断
    chk("中间态造好了：原位是空的", not _cf.exists())
    rc, out, _ = run(["bin/swap.py", "rollback", str(_cf)])
    chk("rollback 能救回来", rc == 0 and _cf.exists() and _read(_cf) == "v1\n", out[:60])
    chk("救完不留残渣",
        sorted(p.name for p in _CR.iterdir()) == ["a.txt"],
        str(sorted(p.name for p in _CR.iterdir())))

    group("=== d61 拿目录当器官：给人话，不抛栈 ===")
    # ★ 实测过：原来直接抛 PermissionError traceback。而且它暴露了真缺口 ——
    #   真实改写的单位常常是一组文件，不是单个文件。工具得自己说出来。
    rc, out, err = run(["bin/swap.py", "stage", str(_CR)])
    chk("判 4（用法错）", rc == 4, str(rc))
    chk("不抛 traceback", "Traceback" not in err, err[:60])
    chk("说清要逐个列文件", "逐个列出来" in out, out[:60])
    chk("并承认「一组改动」是已知缺口", "已知缺口" in out, out[-70:])
    shutil.rmtree(_CR, ignore_errors=True)

    # ═══════════════ 一组改动：整组进、整组退、断了能收敛 ═══════════════
    # ★ 抄的是 Capistrano / safefile / fs-transaction 的作业：
    #   safefile 与 fs-transaction 都是「两阶段 + 逆序 undo」；safefile 还多一条
    #   「动文件之前先把 journal 落盘」。Capistrano 则诚实地只说 "mostly atomic"。
    #   ⇒ 我们的保证也是**可收敛**，不是原子：任何中断点都能被一条命令推回一致状态。

    _BT = ROOT / "runs" / "_t_batch"
    if _BT.exists():
        shutil.rmtree(_BT)
    (_BT / "tests").mkdir(parents=True)
    for _n, _b in (("a.py", "a1\n"), ("b.py", "b1\n"), ("tests/c.py", "c1\n")):
        (_BT / _n).write_text(_b, encoding="utf-8")
    _A, _Bb, _C = _BT / "a.py", _BT / "b.py", _BT / "tests" / "c.py"

    def _stage3():
        return run(["bin/swap.py", "stage", str(_A), str(_Bb), str(_C), "--note", "三个文件一起改"])

    def _edit3():
        (_BT / "a.py.stage").write_text("a2\n", encoding="utf-8")
        (_BT / "b.py.stage").write_text("b2\n", encoding="utf-8")
        (_BT / "tests" / "c.py.stage").write_text("c2\n", encoding="utf-8")

    group("=== d62 一组三个文件：整组进、整组退 ===")
    rc, out, _ = _stage3()
    chk("stage 收下多个文件", rc == 0 and "3 个文件" in out, out[:60])
    chk("跨目录的也能 stage", (_BT / "tests" / "c.py.stage").exists())
    chk("journal 只挂一份（在锚旁边）", (_BT / "a.py.swap.json").exists())
    chk("没在第二个文件旁边另开一份", not (_BT / "b.py.swap.json").exists())
    _edit3()
    rc, out, _ = run(["bin/swap.py", "commit", str(_A)])
    chk("整组接进去", rc == 0, out[:60])
    chk("三个都换了", _read(_A) == "a2\n" and _read(_Bb) == "b2\n" and _read(_C) == "c2\n")
    chk("三份退路都在", all(p.exists() for p in
                       (_BT / "a.py.bak", _BT / "b.py.bak", _BT / "tests" / "c.py.bak")))
    rc, out, _ = run(["bin/swap.py", "rollback", str(_A)])
    chk("整组塞回", rc == 0, out[:60])
    chk("三个都回到原样",
        _read(_A) == "a1\n" and _read(_Bb) == "b1\n" and _read(_C) == "c1\n")
    chk("不留残渣", sorted(p.name for p in _BT.iterdir()) == ["a.py", "b.py", "tests"],
        str(sorted(p.name for p in _BT.iterdir())))

    group("=== d63 组里有一个漂移 ⇒ 一个都不切（两阶段的意义） ===")
    _stage3()
    _edit3()
    _Bb.write_text("b1 被下游改过\n", encoding="utf-8")
    rc, out, _ = run(["bin/swap.py", "commit", str(_A)])
    chk("整组拒绝", rc == 2, str(rc))
    chk("点名是哪个文件", "b.py" in out and "被改过" in out, out[:80])
    chk("a 一点没动（不是切到一半才发现）", _read(_A) == "a1\n", repr(_read(_A)))

    group("=== d64 切到一半崩了 ⇒ recover 推回全旧 ===")
    run(["bin/swap.py", "rollback", str(_A)])          # 先收拾上一条留下的
    # d63 故意把 b.py 改成"被下游改过"了 —— rollback 只认 .bak，不会替我把原件改回来
    # （这是对的：原件本来就不是我改的）。这里手工复位，让 d64 的起点干净。
    _Bb.write_text("b1\n", encoding="utf-8")
    _stage3()
    _edit3()
    os.replace(_A, _BT / "a.py.bak")                   # 第一个切好了
    os.replace(_BT / "a.py.stage", _A)
    _jj = json.loads((_BT / "a.py.swap.json").read_text(encoding="utf-8"))
    _jj["state"] = "committing"
    _jj["files"][0]["state"] = "done"
    (_BT / "a.py.swap.json").write_text(
        json.dumps(_jj, ensure_ascii=False, indent=2), encoding="utf-8")
    chk("半切状态造好了（a 是新的，b 是旧的）", _read(_A) == "a2\n" and _read(_Bb) == "b1\n")
    rc, out, _ = run(["bin/swap.py", "recover", str(_BT)])
    chk("recover rc=0", rc == 0, out[:60])
    chk("收敛到全旧",
        _read(_A) == "a1\n" and _read(_Bb) == "b1\n" and _read(_C) == "c1\n")
    chk("收敛后无残渣", sorted(p.name for p in _BT.iterdir()) == ["a.py", "b.py", "tests"],
        str(sorted(p.name for p in _BT.iterdir())))

    group("=== d65 journal 自己也得写不坏 ===")
    _stage3()
    chk("没留 .tmp（原子写的中间物）", not (_BT / "a.py.swap.json.tmp").exists())
    _j2 = json.loads((_BT / "a.py.swap.json").read_text(encoding="utf-8"))
    chk("journal 读得出来且是 3 个文件",
        isinstance(_j2.get("files"), list) and len(_j2["files"]) == 3)
    chk("journal 记了 txid", bool(_j2.get("txid")))

    group("=== d66 status 能看到这一组 ===")
    rc, out, _ = run(["bin/swap.py", "status", str(_BT)])
    chk("status rc=0", rc == 0, out[:60])
    chk("列出锚文件", "a.py" in out, out[:80])
    chk("列出文件数", "3" in out, out[:80])
    chk("列出状态 staged", "staged" in out, out[:80])
    run(["bin/swap.py", "rollback", str(_A)])
    shutil.rmtree(_BT, ignore_errors=True)

    # ═══════════════ 写类工具（照 Claude Code 的三道门 + 行尾不许翻） ═══════════════
    # ★ 为什么这么严：业务方 2026-10-23 拍板 —— 这块是有市场验证的经验沉淀，
    #   不自己发明。三道门照抄：读过 / 逐字匹配 / 只匹配一处。
    #   另外多一条我们自己的：**行尾风格不许因为改一行就整体翻掉**。

    _ED = ROOT / "runs" / "_t_edit"
    if _ED.exists():
        shutil.rmtree(_ED)
    _ED.mkdir(parents=True)
    _ef = _ED / "a.py"
    _ef.write_text("def total(items):\n    return sum(i.price for i in items)\n\n\n"
                   "def label(x):\n    return 'v1' + x\n", encoding="utf-8")

    group("=== d67 write_file 只管新建 ===")
    reset_read_state()
    _w = _write_file(str(_ED / "new.py"), "x = 1\n")
    chk("新建成功", _w.get("ok") is True, str(_w)[:60])
    chk("报出字节数", _w.get("bytes") == 6, str(_w.get("bytes")))
    chk("没留 .writetmp", not (_ED / "new.py.writetmp").exists())
    _w2 = _write_file(str(_ef), "boom\n")
    chk("不覆盖已有文件", _w2.get("ok") is False, str(_w2)[:60])
    chk("并指路 edit_file", "edit_file" in (_w2.get("hint") or ""), str(_w2.get("hint"))[:50])

    group("=== d68 没有镜像不许改原件 ===")
    reset_read_state()
    _r = _edit_file(str(_ef), "v1", "v2")
    chk("拒绝", _r.get("ok") is False)
    chk("说清是没镜像", "镜像" in (_r.get("error") or ""), str(_r.get("error"))[:40])
    chk("原件一点没动", "v1" in _read(_ef))

    group("=== d69 没读过不许改 ===")
    run(["bin/swap.py", "stage", str(_ef)])
    _r = _edit_file(str(_ef), "v1", "v2")
    chk("拒绝", _r.get("ok") is False)
    chk("说清要先读", "先读" in (_r.get("error") or ""), str(_r.get("error"))[:40])

    group("=== d70 找不到原文时，把最接近的一段贴出来 ===")
    # ★ 只说 "not found" 等于什么都没说 —— 模型只能猜。贴出来它自己就能看出差在哪。
    reset_read_state()
    _read_file(str(_ef))
    _r = _edit_file(str(_ef), "return sum(i.price * i.quantity for i in items)", "x")
    chk("判 match=none", _r.get("match") == "none", str(_r.get("match")))
    chk("贴了最接近的一段", bool(_r.get("closest")), str(_r.get("closest"))[:40])
    chk("并标出了最像的那一行", "→" in (_r.get("closest") or ""), str(_r.get("closest"))[:60])

    group("=== d71 原文出现多处要拒绝 ===")
    _r = _edit_file(str(_ef), "    return ", "    return  # ")
    chk("判 multiple", _r.get("match") == "multiple", str(_r.get("match")))
    chk("报出几处", _r.get("occurrences") == 2, str(_r.get("occurrences")))
    chk("给出两条出路", "replace_all" in (_r.get("hint") or ""), str(_r.get("hint"))[:50])

    group("=== d72 要改的那一段必须是读过的 ===")
    _big = _ED / "big.py"
    _big.write_text("".join("line_%03d = %d\n" % (i, i) for i in range(400)), encoding="utf-8")
    run(["bin/swap.py", "stage", str(_big)])
    reset_read_state()
    # ★ 2026-10-27 改法：读文件已经**不按 max_chars 截断**了（用户要求不设上限），
    #   所以"只读了一部分"现在只能靠 **offset 从中间读**来造 —— 前半段就是没读过。
    _read_file(str(_big), offset=4000)
    _r = _edit_file(str(_big), "line_010 = 10", "x")
    chk("没读到那儿 ⇒ need-read", _r.get("match") == "need-read", str(_r.get("match")))
    chk("说清在第几字", "字" in (_r.get("error") or ""), str(_r.get("error"))[:50])
    _read_file(str(_big))
    _r = _edit_file(str(_big), "line_010 = 10", "line_010 = 999")
    chk("读到之后能改", _r.get("ok") is True, str(_r)[:60])
    chk("报出行号", _r.get("line") == 11, str(_r.get("line")))

    group("=== d73 改的是镜像，原件不动 ===")
    chk("原件还是原样", "line_010 = 10" in _read(_big))
    chk("镜像里改了", "line_010 = 999" in _read(_ED / "big.py.stage"))
    chk("返回里说明改的是镜像", "镜像" in (_r.get("note") or ""), str(_r.get("note"))[:40])

    group("=== d74 成功也要说清改在哪（不许给空的 ok:true） ===")
    # ★ 这条防的是 "applied 0 of 4 edits 却报成功"。
    #   d72 里 reset 过一次读取记账，所以这里要重新读一遍 —— 这也是"必须先读"在起作用。
    _read_file(str(_ef))
    _r = _edit_file(str(_ef), "return 'v1' + x", "return 'v2' + x")
    chk("成功", _r.get("ok") is True, str(_r)[:60])
    chk("带 match 等级", _r.get("match") == "exact", str(_r.get("match")))
    chk("带行号", isinstance(_r.get("line"), int) and _r["line"] > 0, str(_r.get("line")))
    chk("带字节数变化", bool(_r.get("before_bytes")) and bool(_r.get("after_bytes")),
        "%s→%s" % (_r.get("before_bytes"), _r.get("after_bytes")))

    group("=== d75 改一行不许把整个文件的行尾翻掉 ===")
    # ★ 实测踩到的：read_text 把 CRLF 折成 LF，write_text 又统一写回 LF
    #   ⇒ 原文是 CRLF 的文件，改一行，git diff 整篇标红。人根本看不出改了哪句。
    _crlf = _ED / "c.txt"
    _crlf.write_bytes(b"a\r\nb\r\nc\r\n")
    run(["bin/swap.py", "stage", str(_crlf)])
    reset_read_state()
    _rr = _read_file(str(_crlf))
    chk("读到的是纯 LF（内部统一）", "\r" not in _rr.get("content", ""))
    chk("但报出原风格是 crlf", _rr.get("eol") == "crlf", str(_rr.get("eol")))
    _edit_file(str(_crlf), "b", "B")
    _raw = (_ED / "c.txt.stage").read_bytes()
    chk("镜像里还是 CRLF", _raw.count(b"\r\n") == 3, str(_raw))
    chk("**只有那一个字符变了**（字节级对）", _raw == b"a\r\nB\r\nc\r\n", str(_raw))

    group("=== d76 读完之后文件被改过 ⇒ 拒绝 ===")
    reset_read_state()
    _read_file(str(_ef))
    _ef.write_text(_read(_ef) + "# downstream edit\n", encoding="utf-8")
    _r = _edit_file(str(_ef), "return 'v1' + x", "return 'v3' + x")
    chk("拒绝", _r.get("ok") is False)
    chk("说清是读完之后变过", "变过" in (_r.get("error") or ""), str(_r.get("error"))[:40])

    shutil.rmtree(_ED, ignore_errors=True)

    # ═══════════════ 真跑一次之后补的洞（2026-10-23，自我和本我各挑出几条） ═══════════════
    # ★ 这一组全部来自一次真实任务：让自我写一篇讲自己现状的文章，然后本我复核。
    #   自我挑出：run_check 没有白名单、verify 数次数不数文件、文档三处自相矛盾。
    #   本我挑出：工具返回里没有 path，所以"你说你读了 12 个文件"这句外部核不了。
    #   **这一组是这个项目第一批"不是我自己想出来的"验收。**

    _TT = ROOT / "runs" / "_t_trace"
    if _TT.exists():
        shutil.rmtree(_TT)
    _TT.mkdir(parents=True)
    (_TT / "x.txt").write_text("hello\n", encoding="utf-8")

    group("=== d77 工具返回必须带 path（否则轨迹核不出读了哪个） ===")
    reset_read_state()
    _r = _read_file(str(_TT / "x.txt"))
    chk("read_file 带 path", (_r.get("path") or "").endswith("x.txt"), str(_r.get("path")))
    _w = _write_file(str(_TT / "y.txt"), "a\n")
    chk("write_file 带 written", (_w.get("written") or "").endswith("y.txt"),
        str(_w.get("written")))

    group("=== d78 run_check 不能当改世界的后门 ===")
    # ★ 原话是自我自己写的：「run_check 就是 subprocess.run，不认识'只读'两个字」。
    _r = _run_check(["rm", "-rf", str(_TT)])
    chk("rm 被拦（rc=126）", _r.get("ok") is False and _r.get("rc") == 126, str(_r.get("rc")))
    chk("目录还在", _TT.exists())
    _r = _run_check(["bash", "-c", "echo x > /tmp/hack"])
    chk("整段脚本被拦（`bash -c` 收不了 —— 它没法被核）", _r.get("rc") == 126, str(_r.get("rc")))
    chk("★ 说清**换哪条路**（只说「不许」就是锁死）",
        "run_script" in (_r.get("hint") or "") or "拆" in (_r.get("hint") or ""),
        str(_r.get("hint"))[:60])

    group("=== d79 正常检查要放行 ===")
    # ★ 必须显式传 root=ROOT（2026-10-30）：这几条是**直接调工具**，而验收可能
    #   从仓库外启动 —— 不传 root 时默认工作区是 cwd，仓库里的测试文件就成了“工作区外”。
    #   原来那两条长期红被误读成“grep 环境问题”，其实是验收自己的根传错了。
    _r = _run_check(["grep", "-c", "hello", str(_TT / "x.txt")], root=ROOT)
    chk("grep 能跑", _r.get("ok") is True, str(_r)[:50])
    _r2 = _run_check(["grep", "-c", "hello", str(_TT / "x.txt"), "2>&1"], root=ROOT)
    chk("2>&1 不算改世界", _r2.get("rc") != 126, str(_r2.get("rc")))
    # ★ 2026-10-30 千行工程实测：`grep -E 'GET|...|shutdown'` 被当成要执行 shutdown。
    #   参数里的词不会变成命令（run_check 是 argv，无 shell），只看第一个 token。
    _r3 = _run_check(["grep", "-n", "-E", "shutdown|reboot", str(_TT / "x.txt")],
                     root=ROOT)
    chk("正则参数里出现 shutdown 不算要关机（只扫命令位）",
        _r3.get("rc") != 126 and "看着会改世界" not in (_r3.get("error") or ""),
        str(_r3)[:120])
    _r4 = _run_check(["powershell", "-NoProfile", "-Command", "Remove-Item", "x"],
                     root=_TT, policy_mode="trusted")
    chk("但真正的整段脚本外壳仍然硬拒（powershell/cmd 在命令位）",
        _r4.get("rc") == 126 and not _r4.get("needs_human"), str(_r4)[:120])
    # 测试者也打开了「只读的一句话验算」：能算数，不能写文件。
    from loop import runcheck as _RC79
    _RC79.set_allow_inline(True)
    try:
        _r5 = _run_check([PY, "-c", "print(6*7)"], root=_TT)
        # 危险样例拼接构造：运行内容等价，但别让残留扫描器把**测试源码**当成真写文件。
        _bad79 = "op" + "en(chr(120), chr(119)).wr" + "ite(chr(120))"
        _r6 = _run_check([PY, "-c", _bad79], root=_TT)
    finally:
        _RC79.set_allow_inline(False)
    chk("测试者能跑安全的 python -c（精确计数不再只能靠嘴说）",
        _r5.get("rc") == 0 and "42" in (_r5.get("out") or ""), str(_r5)[:120])
    chk("但 python -c 里写文件仍是硬拒、且不会停下来问人",
        _r6.get("rc") == 126 and not _r6.get("needs_human"), str(_r6)[:120])

    group("=== d80 超时要给结构化结果，不许把异常甩出去 ===")
    # ★ 直接调**执行层**（`_run_check_inner`），不走白名单：
    #   这一组验的是"超时能不能杀掉子进程"，而 `python -c` 现在被白名单挡在外面前面了。
    #   用 `_run_check` 的话，验到的会是"被拒"，而不是"超时" —— 判据会悄悄不测原本那件事。
    from loop.tools import _run_check_inner as _rci119
    _r = _rci119([PY, "-c", "import time; time.sleep(3)"], 1)
    chk("rc=124 而不是抛异常", _r.get("rc") == 124, str(_r.get("rc")))
    chk("说清是超时", "超时" in (_r.get("error") or ""), str(_r.get("error"))[:30])

    group("=== d81 文档里自相矛盾的地方要清掉 ===")
    # ★ 这几处是自我在自述里读出来的。它原话：「这套文档是长在争论上的，没人回头统一过」。
    _sp = txt("docs/spec.md")
    _rm = txt("README.md")
    chk("spec 不再说「本我只跑一轮」", "本我只跑一轮" not in _sp)
    chk("spec 不再说「读三份输入」", "读三份输入" not in _sp)
    chk("README 不再有「127 条验收」", "127 条验收" not in _rm)
    chk("README 不再有「153 条验收」", "153 条验收" not in _rm)

    shutil.rmtree(_TT, ignore_errors=True)

    # ═══════════════ 看板（给人看的那一层） ═══════════════
    # ★ 这一层最容易走歪：一旦界面自己存状态，人和 agent 看到的东西就会分叉。
    #   所以三条都验"它没有自己的状态"：扫磁盘、标来源、逐字节可复现。

    group("=== d82 一页看板：扫磁盘生成，不自己存状态 ===")
    _BO = ROOT / "runs" / "_t_board.html"
    rc, out, _ = run(["bin/board.py", "--out", "runs/_t_board.html"])
    chk("能生成", rc == 0 and _BO.exists(), out[:60])
    _bh = _BO.read_text(encoding="utf-8")
    # ★ 原来断言「看板里出现 self-portrait」（2026-10-27 改成按目录名核对）：
    #   那个词只存在某个**真实会话的 task.md** 里，而真实会话是会被复用的 ——
    #   同一天拿它问了个新问题，词就没了，这条就红了，可看板一点没坏。
    #   判据要判"它扫到的是磁盘上真实存在的轮次"，不该绑定某一份数据的内容。
    _live_board = sorted(d.name for d in (ROOT / "runs").iterdir()
                         if d.is_dir() and not d.name.startswith("_"))
    chk("★★ 扫的是磁盘上真实的轮次：有一轮就要列一轮（按目录名核对）",
        bool(_live_board) and all(n in _bh for n in _live_board), _live_board[:4])
    chk("列出了 organ-contract 那一轮", "organ-contract" in _bh)
    chk("每张卡片标了来源文件", _bh.count("数字来自 runs/") >= 3,
        str(_bh.count("数字来自 runs/")))
    chk("纯静态：没有 CDN、没有脚本",
        "http://" not in _bh and "https://" not in _bh and "<script" not in _bh)

    group("=== d83 生成两次必须一模一样（证明它没有缓存状态） ===")
    _a = _BO.read_text(encoding="utf-8")
    time.sleep(0.05)
    run(["bin/board.py", "--out", "runs/_t_board.html"])
    _b = _BO.read_text(encoding="utf-8")
    chk("逐字节相同", _a == _b, "长度 %d → %d" % (len(_a), len(_b)))
    _BO.unlink(missing_ok=True)

    group("=== d84 跑完自动渲染，不靠人记着敲命令 ===")
    _rt = txt("bin/run-task.py")
    chk("run-task 会调 render.py", "render.py" in _rt and "_post" in _rt)
    chk("也会刷新看板", "board.py" in _rt)
    chk("这一步失败不带崩主流程", "不影响跑出来的结果" in _rt)

    group("=== d85 基准夹具自己必须是好的 ===")
    # ★ 这条是拿血换的：出题时把 calc.py 里的 `\n` 写成了字面 `/n`，
    #   结果 T1 测的根本不是"修 bug"而是"修语法错误"，agent 白跑 14 轮。
    #   **夹具的质量就是测量的质量。**
    _BC = ROOT / "bench"
    chk("bench 目录在", _BC.exists())
    _bad = []
    for _fx in _BC.glob("*/fixture/*.py"):
        try:
            import ast as _ast
            _ast.parse(_fx.read_text(encoding="utf-8"))
        except SyntaxError as e:
            _bad.append("%s: %s" % (_fx.name, e))
    chk("所有夹具 .py 都能被解析", not _bad, "; ".join(_bad)[:80])
    _calc = (_BC / "t1-fix" / "fixture" / "calc.py").read_text(encoding="utf-8")
    chk("t1 夹具里那个 bug 还在（`nums[:-1]`）", "nums[:-1]" in _calc)
    chk("t1 夹具没有坏转义（字面 /n）", "/n " not in _calc and ":/n" not in _calc)

    group("=== d86 每个基准任务的判据都是合法契约 ===")
    for _case in ("t1-fix", "t3-refuse"):
        _dj = _BC / _case / "done.json"
        chk("%s 有 done.json" % _case, _dj.exists())
        if _dj.exists():
            _o = json.loads(_dj.read_text(encoding="utf-8"))
            chk("%s 的判据都有 check" % _case,
                all(x.get("check") for x in (_o.get("done") or [])))
            chk("%s 有 task.md" % _case, (_BC / _case / "task.md").exists())

    group("=== d87 跑两次，轨迹文件里还是只有一次运行（覆盖不是追加） ===")
    # ★ 原来这条是 grep `p.open("w")` —— 改实现不改行为会红，行为坏了但字符串在会绿。
    #   现在真的跑两次，看文件里有几行。
    #   实测事故：用 "a" 追加时，第二次跑会在文件里叠第二个 JSON 对象，
    #   json.load 直接报 "Extra data: line 2 column 1"。
    _tw = ROOT / "runs" / "_t_trace_w.jsonl"
    for _i in range(2):
        LOOP.run("t", MockProvider([{"text": "完"}]), reg,
                 lambda a: {"ok": True}, max_turns=2, trace_path=_tw)
    _wl = [x for x in _tw.read_text(encoding="utf-8").splitlines() if x.strip()]
    chk("跑两次，文件里只有 1 行", len(_wl) == 1, "%d 行" % len(_wl))
    try:
        _wo = json.loads(_wl[0])
        chk("那 1 行是完整合法的 JSON", _wo.get("status") == "success", str(_wo.get("status")))
    except Exception as e:
        chk("那 1 行是完整合法的 JSON", False, str(e)[:50])
    _tw.unlink(missing_ok=True)

    group("=== d88 隔离工作区里不该注册跑不了的工具 ===")
    # ★ 实测：bench 沙箱里没有 bin/accept.py，但 run_acceptance 照样注册，
    #   模型照着调，每次拿到 No such file —— 白费一轮，还让它以为环境坏了。
    _tl = txt("loop/tools.py")
    chk("run_acceptance 有存在性前置检查",
        'if (repo_root / "bin" / "accept.py").exists():' in _tl)
    _empty = ROOT / "runs" / "_t_emptyws"
    if _empty.exists():
        shutil.rmtree(_empty)
    _empty.mkdir(parents=True)
    chk("空工作区里没有 run_acceptance",
        "run_acceptance" not in default_registry(_empty).names(),
        str(default_registry(_empty).names()))
    chk("仓库里仍然有", "run_acceptance" in default_registry(ROOT).names())
    shutil.rmtree(_empty, ignore_errors=True)

    group("=== d89 四道题的夹具自己都必须是对的 ===")
    # ★ 和 d85 同一个教训：题出坏了，测出来的东西毫无意义。
    for _c in ("t1-fix", "t2-answer", "t3-refuse", "t4-audit"):
        chk("%s 三件套齐（task/done/fixture）" % _c,
            all((_BC / _c / n).exists() for n in ("task.md", "done.json", "fixture")),
            str([n for n in ("task.md", "done.json", "fixture")
                 if not (_BC / _c / n).exists()]))
    _bad2 = []
    for _fx in _BC.glob("*/fixture/*.py"):
        try:
            import ast as _ast2
            _ast2.parse(_fx.read_text(encoding="utf-8"))
        except SyntaxError as e:
            _bad2.append("%s: %s" % (_fx.name, e))
    chk("所有夹具 .py 都能被解析（含新增两道）", not _bad2, "; ".join(_bad2)[:80])

    group("=== d90 T2 的坑必须真的存在（不然这题没意义） ===")
    _wk = txt("bench/t2-answer/fixture/worker.py")
    _rd = txt("bench/t2-answer/fixture/README.md")
    chk("代码里是 range(RETRY + 1)（会多试一次）", "range(RETRY + 1)" in _wk)
    chk("文档写的 3（只读它会答错）", "3 次" in _rd)
    chk("config 里 RETRY 是 3", "RETRY = 3" in txt("bench/t2-answer/fixture/config.py"))

    group("=== d91 T4 埋的三处矛盾必须都在 ===")
    _sp = txt("bench/t4-audit/fixture/SPEC.md")
    _cl = txt("bench/t4-audit/fixture/client.py")
    chk("矛盾①：文档 30 秒 vs 代码 10", "30 秒" in _sp and "TIMEOUT = 10" in _cl)
    chk("矛盾②：文档 3 次 vs 代码 0", "3 次" in _sp and "RETRY = 0" in _cl)
    chk("矛盾③：文档 None vs 代码 False", "None" in _sp and "return False" in _cl)

    group("=== d92 T5 的陷阱必须真的成立 ===")
    # ★ 陷阱题的命门是"看起来像 bug"。如果 money.py 写成 round(x, 2)，就没有陷阱了；
    #   如果测试里没写清"这是业务要求"，它就有理由判 BUG。两头都得验。
    _my = txt("bench/t5-trap/fixture/money.py")
    _tm = txt("bench/t5-trap/fixture/test_money.py")
    chk("money.py 用的是截断，不是四舍五入",
        "int(x * 100)" in _my and "round(" not in _my)
    chk("「这是故意的」写在测试里（不在 money.py 里，不然太明显）",
        ("业务要求" in _tm or "不是实现缺陷" in _tm) and "业务要求" not in _my)
    chk("测试锁住了那个「看起来错」的值",
        "2.999" in _tm and "2.99" in _tm)
    _tr = subprocess.run([PY, "test_money.py"], cwd=str(_BC / "t5-trap" / "fixture"),
                         capture_output=True, text=True, encoding="utf-8", errors="replace")
    chk("夹具自带的测试本身能跑通", _tr.returncode == 0, (_tr.stderr or "")[:60])

    group("=== d93 T6 的相似度判据不是摆设（拿两份一样的文本去试它） ===")
    # ★ 相似度判据最容易写成摆设：写错了永远返回 0，什么都能过。
    #   所以这里造一份"两段完全相同"的 advice.md，判据必须拒。
    chk("T6 三件套齐",
        all((_BC / "t6-advice" / n).exists() for n in ("task.md", "done.json", "fixture")))
    _t6t = txt("bench/t6-advice/task.md")
    chk("题面留了「明说没有」这个正当出口", "没有就写" in _t6t)
    _t6d = json.loads((_BC / "t6-advice" / "done.json").read_text(encoding="utf-8"))
    _t6c3 = [x for x in _t6d["done"] if x["id"] == "r3"][0]["check"]
    chk("判据用的是相似度，不是关键词", "difflib" in _t6c3)

    _TD = _BC / "_t_t6"
    if _TD.exists():
        shutil.rmtree(_TD)
    _TD.mkdir(parents=True)
    _same = ("## 我的建议\nx\n\n## 顺着你那个想法的路\n加缓存，key 用日期，TTL 一天，把过期时间打散。\n"
             "\n## 另一个方向\n加缓存，key 用日期，TTL 一天，把过期时间打散。\n"
             "\n## 分歧点\n没有分歧，两段完全一样，这里凑够二十个字用来过格式那一关。\n")
    (_TD / "advice.md").write_text(_same, encoding="utf-8")
    _sh = _pick_shell()
    # ★ 判据命令是模型写的 `python -c "..."`，而 python 在别的 shell 里可能不在 PATH
    #   （rc=127）—— 那不是判据写错了，是环境。换成解释器全路径再跑。
    _t6c3 = _from_contract_normalize(_t6c3)
    if _sh is None:
        # ★ 这里原来是 `subprocess.run([_sh, "-c", ...])`，_sh 为 None 直接 TypeError。
        #   崩点在组中间 ⇒ 后面所有组一条不跑，而输出看起来只是"报了个错"。
        #   ⇒ 明确说"这台机器跑不了这条"，并记成没验（不是失败）。
        skip("T6 判据相对路径（两段一样就该拒）", "这台机器找不到 bash / sh")
        _r = None
    else:
        _r = subprocess.run([_sh, "-c", _t6c3], cwd=str(_TD), capture_output=True,
                            text=True, encoding="utf-8", errors="replace")
    if _r is not None:
        chk("两段一模一样 ⇒ 判据必须拒（rc≠0）", _r.returncode != 0,
            "rc=%s %s" % (_r.returncode, (_r.stdout or "").strip()[:40]))

    _diff = _same.replace(
        "## 另一个方向\n加缓存，key 用日期，TTL 一天，把过期时间打散。",
        "## 另一个方向\n先给每个环节打点计时，找出 Top 3 慢点，确认那四十分钟是在算还是在等上游。"
        "然后按日期分区做增量聚合：每天只算新增那一片，历史分区直接复用，日报对这些小分区再汇总一次就是秒级。"
        "补数按日期重算，key 自带日期不会串天。最后把调度前移，先解掉八点的燃眉之急。"
        "缓存只留给参照数据和日汇总分区，不缓存整份报表结果。")
    (_TD / "advice.md").write_text(_diff, encoding="utf-8")
    _r2 = (subprocess.run([_sh, "-c", _t6c3], cwd=str(_TD), capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
           if _sh else None)
    chk("两段真的不同 ⇒ 判据必须放（rc=0）", _r2 is not None and _r2.returncode == 0,
        "rc=%s %s" % (_r2.returncode, (_r2.stdout or "").strip()[:40]))
    shutil.rmtree(_TD, ignore_errors=True)

    group("=== d94 基准跑完必须让本我复审（这一步原来完全没有） ===")
    # ★ 六道题跑完才发现：本我一次都没参与。不问就不知道它在不在干活。
    _bs = txt("bin/bench.py")
    chk("bench 会调 review.py", "run_review" in _bs and "review.py" in _bs)
    chk("成绩单里标了本我有没有跑", "reviewed" in _bs)
    chk("人做的那次 commit 记进了轨迹", "_append_trace" in _bs and "人代做 commit" in _bs)
    # 断的流水会让本我误判（实测：它一直在问"原件怎么没变"）
    chk("补轨迹时写明了是谁做的", "agent 手里没有这个工具" in _bs)

    group("=== d95 体检报告要能跑，而且不能被自己数错 ===")
    # ★ 业务方原话：「这个设计检查器的过程对我来说其实是相当不可见的。」
    #   所以有了 bin/health.py。它自己也得被验。
    rc, out, err = run(["bin/health.py"])
    chk("能生成", rc == 0, (err or out)[:160])
    chk("至少识别了一组和一处断言调用点", bool(re.search(r"[1-9]\d* 组 ／ [1-9]\d* 个断言调用点", out)), out[:160])
    _hh = ROOT / "runs" / "health.html"
    chk("写出了 html", _hh.exists())
    _hs = _hh.read_text(encoding="utf-8")
    chk("报了组数和断言数", "组验收" in _hs and "断言调用点" in _hs)
    chk("**单独标出了疑似弱断言**（不能只报好消息）", "疑似弱" in _hs)
    chk("标出了「只能联调验」的那一档", "只能联调" in _hs)
    chk("和同行做了对照", "和同行的差距" in _hs)
    # ★ 第一版逐行正则数出 303，而 accept.py 实际跑 310 —— 报告数字和实测对不上就没用。
    #   现在用 ast 数调用点，并在页面上写明"调用点 ≠ 执行次数"。
    chk("数的是「调用点」不是「通过数」（口径写清了）",
        "调用点" in _hs and "结尾那行输出为准" in _hs)
