#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Acceptance checks: Context slider, approval resume, free-form tester, writable copies, multi-round jobs, scope, and planner (d185 part 2)."""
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

MODULE_NAME = 'benni_sandbox_and_jobs'
CONTINUES_GROUP = '=== d185 会话切换的三处串台（2026-10-27）==='
GROUPS: tuple[str, ...] = (
)


def run_checks(ctx: dict[str, Any] | None = None) -> None:
    if ctx is None:
        ctx = {}
    ensure_repo_on_syspath()
    import os
    import tempfile
    # ── 拖动条的档位 + 批准之后真的会续跑（2026-10-28 用户实测两处）──
    # ① 界面把 ctx（300K/600K/1M）发过来了，但服务端启动函数根本没有这个参数，
    #    看完就丢 —— 于是窗口永远由"问接口"或配置决定，拖动条纯装饰。
    # ② 点完「允许」，这一轮还在收尾（本我复核 20 秒~3 分钟），服务端回
    #    「这个会话还在跑，等它停下再点」，而那句话界面不显示 —— 人看到的是
    #    「已允许 · 重新发一次同样的动作才会用掉它」，再点还是拒绝。像是"批了就不动了"。

    try:
        _ctx_out = subprocess.run([sys.executable, "-c", r"""
import sys, tempfile, pathlib, time
sys.path.insert(0, ".")
import bin.server as SV
tmp = pathlib.Path(tempfile.mkdtemp()); SV.RUNS = tmp
cap = []
class P:
    pid = 1
    def poll(self): return 0
    def wait(self, timeout=None): return 0
SV.subprocess.Popen = lambda args, **kw: (cap.append(args) or P())
SV._start("任务", ctx=300000)
a = cap[-1]
print("NEW", a[a.index("--ctx") + 1] if "--ctx" in a else "none")
d = tmp / "s"; d.mkdir(parents=True, exist_ok=True)
(d / "session.json").write_text('{"msgs":[{"role":"user","content":"hi"}],"id":"s"}', encoding="utf-8")
SV._continue(d, "继续", ctx=600000)
a2 = cap[-1]
print("SAY", a2[a2.index("--ctx") + 1] if "--ctx" in a2 else "none")
SV._start("不带档位")
print("NONE", "--ctx" not in cap[-1])
ran = {"v": False}
class Slow:
    def wait(self, timeout=None):
        time.sleep(0.2); return 0
SV._queue_after(d, Slow(), lambda: ran.__setitem__("v", True))
time.sleep(0.6)
print("QUEUE", ran["v"])
"""], cwd=str(ROOT), capture_output=True, timeout=120,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _cto = (_ctx_out.stdout or b"").decode("utf-8", "replace")
        _cte = (_ctx_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_ct:
        _ctx_out, _cto, _cte = None, "", "%s: %s" % (type(_e_ct).__name__, "")
    chk("★★★ 拖动条的档位**真的进了命令**：新会话带 `--ctx 300000`、续聊带 `--ctx 600000`、"
        "不传时不加（不能覆盖成接口的 1M，否则拖动条就是装饰）",
        "NEW 300000" in _cto and "SAY 600000" in _cto and "NONE True" in _cto,
        (_cte or _cto)[-260:])
    chk("★★★ 这一轮还在跑时**排队**而不是拒绝：排队的活会在它收尾后真的执行",
        "QUEUE True" in _cto, (_cte or _cto)[-260:])

    _svsrc = (ROOT / "bin" / "server.py").read_text(encoding="utf-8")
    chk("★★★ 两个入口都不再回「还在跑就拒绝」（`/say` 与「允许」续跑），"
        "否则人点完按钮只会看到「重新发一次同样的动作才会用掉它」",
        "这个会话还在跑，等它停下再说" not in _svsrc
        and "这个会话还在跑，等它停下再点" not in _svsrc
        and "_queue_after" in _svsrc and '"queued": True' in _svsrc,
        "还有地方在硬拒绝")


    # ── 静默判据的三个配套（2026-10-28 自查）──
    # ① `run_check` 里模型自己拼的 `python bin/x.py` 原来**没有** `-u`：
    #    管道块缓冲 → 30 秒不吐字 → 被"无输出才杀"误杀。
    # ② 单次输出上限只写在 `prov` 上，而配了降级链时 `prov` 是包装层（没有那个属性）
    #    → 赋值成了空转，真正的请求还按 32768 发。
    # ③ 连点两次「允许」会排两个续跑 → 旧进程一结束两条同时跑，抢同一个会话目录。

    try:
        _aux_out = subprocess.run([sys.executable, "-c", r"""
import sys, tempfile, pathlib, time
sys.path.insert(0, ".")
from loop.tools import _unbuffered
print("A", _unbuffered(["python", "bin/x.py"])[:2])
print("B", _unbuffered(["python", "-m", "pytest"]))
print("C", _unbuffered(["grep", "-c", "x", "f"]))
import bin.server as SV
d = pathlib.Path(tempfile.mkdtemp()) / "s"; d.mkdir()
class P:
    def wait(self, timeout=None): time.sleep(0.3); return 0
n = {"c": 0}
fn = lambda: n.__setitem__("c", n["c"] + 1)
print("Q1", SV._queue_after(d, P(), fn))
print("Q2", SV._queue_after(d, P(), fn))
time.sleep(0.9)
print("QN", n["c"])
"""], cwd=str(ROOT), capture_output=True, timeout=120,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ao = (_aux_out.stdout or b"").decode("utf-8", "replace")
        _ae = (_aux_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_aux:
        _aux_out, _ao, _ae = None, "", "%s: %s" % (type(_e_aux).__name__, "")
    chk("★★★ `run_check` 里的 python 脚本也补 `-u`（否则块缓冲会被「无输出才杀」误杀），"
        "而 `-m` / 非 python 命令不动",
        "A ['python', '-u']" in _ao and "B ['python', '-m', 'pytest']" in _ao
        and "C ['grep', '-c', 'x', 'f']" in _ao, (_ae or _ao)[-260:])
    chk("★★★ 同一个会话**只排一个**续跑（连点两次会同时跑两条、抢同一个会话目录）",
        "Q1 True" in _ao and "Q2 False" in _ao and "QN 1" in _ao, (_ae or _ao)[-260:])

    from loop.provider import OpenAICompatProvider as _TokenProvider, FallbackProvider as _TokenChain
    _token_chain = _TokenChain([
        _TokenProvider(base_url="https://fixture.example/v1", api_key="fixture", model="one", max_tokens=0),
        _TokenProvider(base_url="https://fixture.example/v1", api_key="fixture", model="two", max_tokens=64000),
    ], quiet=True)
    chk("★★ 降级链保留每个模型显式选择的输出额度，不用模型能力覆盖它",
        [p.max_tokens for p in _token_chain.chain] == [0, 64000])


    # ── 本我升级：意图落盘 + 可写副本（2026-10-28 第 1、2 步）──
    # ① 契约里的一行「意图」：没有它，本我判"符不符合预期"时，预期是它自己编的。
    # ② 一间**可写的工作副本**：写测试、跑测试，但原件一个字都动不了。
    # ③ 判断（不是判定）：记录里不许出现能被程序当闸门的字段。

    try:
        _rv_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib, importlib.util
sys.path.insert(0, ".")
from loop import sandbox as SB
from loop.policy import Policy
# ★ 用绝对路径（2026-10-28 残留扫描 R7 点到的就是这一行）：
#   验收里发生过 chdir，字面相对路径会静默指到别处。
root = pathlib.Path.cwd()          # ★ 不写字面 "."：chdir 之后它会被 R7 点名
spec = importlib.util.spec_from_file_location("rv", str(root / "bin" / "review.py"))
rv = importlib.util.module_from_spec(spec); spec.loader.exec_module(rv)
box = pathlib.Path(tempfile.mkdtemp()) / "box"
box.mkdir(parents=True, exist_ok=True)

reg_box = rv._verify_registry(root, box)
reg_none = rv._verify_registry(root, None)
print("BOXTOOLS", sorted(reg_box.names()))
print("NOTOOLS", sorted(reg_none.names()))

pol = Policy("workspace", root=box)
print("WRITEBOX", pol.check("write_file", {"path": str(box / "t.py")})[0])
print("WRITEREAL", pol.check("write_file", {"path": str(root / "boom.py")})[0])

done = {"intent": "让上下文档位一路传到命令行", "done": [{"id": "r1", "claim": "c", "check": "x", "pass": "y"}]}
# ★ 2026-10-29：第 2 个参数从"任务书"改成"**计划要求**"。
#   给原始任务书它就会重新解释需求 —— 那它就是第二个规划者。
p = rv.build_prompt({"actions": []}, "让上下文档位一路传到命令行", done, "",
                    changes=None, box=box)
print("HASPLAN", "让上下文档位一路传到命令行" in p)
print("HASBOX", str(box) in p)
print("NOJUDGE", "不判定，只判断" in p)
print("NOBOXPROMPT", "你只能读，不能写测试" in rv.build_prompt({"actions": []}, "", done, "", box=None))
"""], cwd=str(ROOT), capture_output=True, timeout=120,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ro = (_rv_out.stdout or b"").decode("utf-8", "replace")
        _re_err = (_rv_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_rv:
        _rv_out, _ro, _re_err = None, "", "%s: %s" % (type(_e_rv).__name__, "")
    # ★ 2026-10-29 口径反了：原来断言"有副本时它**能写**"，现在断言"**不许有写**"。
    #   用户的原话：「也不要给测试者能够改写代码的工具」。
    #   理由不只是"不许动手"，还有一层：能写就有了一条"我改一下就知道对不对"的路径，
    #   而它该做的是**判断** —— 判不了就说不判了，那也是一条有用的结论。
    _box_line = ""
    for _l in _ro.splitlines():
        if _l.startswith("BOXTOOLS"):
            _box_line = _l
    chk("★★★ 有副本时测试者拿到**读 + 跑**，**没有写** —— 不许改代码，副本也不行；"
        "判不了就说不判了，那也是一条结论",
        "run_check" in _box_line and "run_script" in _box_line
        and "write_file" not in _box_line and "edit_file" not in _box_line,
        (_re_err or _ro)[-300:])
    chk("★★★ 门禁的根是**副本**：写副本放行、写原件被拒"
        "（审的人不该能改被审的东西）",
        "WRITEBOX True" in _ro and "WRITEREAL False" in _ro, (_re_err or _ro)[-260:])
    chk("★★★ 提示词里有「计划要求」「副本路径」「不判定只判断」三样"
        "（缺一样，它就只能从 diff 反推要求、或者以为自己在下判决）。"
        "★ 注意是**计划要求**不是任务书：看原话它会重新解释需求",
        "HASPLAN True" in _ro and "HASBOX True" in _ro and "NOJUDGE True" in _ro,
        (_re_err or _ro)[-260:])
    chk("★★ 没有副本时要明说「只能读，不能写测试」—— 不许它假装跑过",
        "NOBOXPROMPT True" in _ro, (_re_err or _ro)[-200:])

    # 契约里的 intent：写得进、也 amend 得动
    try:
        _cd = Path(tempfile.mkdtemp()) / "sess"
        _cd.mkdir(parents=True, exist_ok=True)
        _r1 = subprocess.run([sys.executable, str(ROOT / "bin" / "contract.py"), "new", "--dir", str(_cd),
                              "--task", "任务正文", "--intent", "让 A 变成 B",
                              "--done", "判据一::echo ok::退出码 0"],
                             cwd=str(ROOT), capture_output=True, timeout=120,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _d1 = json.loads((_cd / "done.json").read_text(encoding="utf-8"))
        _r2 = subprocess.run([sys.executable, str(ROOT / "bin" / "contract.py"), "amend", "--dir", str(_cd),
                              "--reason", "改了意图", "--intent", "让 A 变成 C"],
                             cwd=str(ROOT), capture_output=True, timeout=120,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _d2 = json.loads((_cd / "done.json").read_text(encoding="utf-8"))
        _intent_ok = (_d1.get("intent") == "让 A 变成 B" and _d2.get("intent") == "让 A 变成 C"
                      and _r1.returncode == 0 and _r2.returncode == 0)
    except Exception as _e_ci:
        _intent_ok = "炸了：%s" % _e_ci
    chk("★★★ 契约能写「意图」、也能 amend 改（都要留痕）—— 没有这一行，"
        "本我只能从 diff 反推意图，而反推出来的东西没法当参照",
        _intent_ok is True, str(_intent_ok)[:200])

    # 记录里不许有"闸门"字段：判断一旦能被程序当判定，边界就没了
    _rvsrc = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
    _recblk = (_rvsrc.split("_rec = {")[1].split("benni-record.json")[0]
               if "_rec = {" in _rvsrc else "")
    chk("★★★ 本我的结构化记录只写**判断**（view / summary / doubts），"
        "不写 can_pass / blocked 这类会被当闸门用的字段",
        bool(_recblk) and '"view": _view' in _recblk
        and "can_pass" not in _recblk and "blocked" not in _recblk,
        "记录里出现了可当判定用的字段")


    # ── 副本必须"真删、且删掉可证"（2026-10-28 用户提醒）──
    # 用户原话：「镜像副本这种东西生成了得删彻底，如果只是丢回收站的话，会把回收站塞满」。
    # 实测过的两类坑：① 删不掉还当删掉了（`ignore_errors=True`）——
    # 一次验收就在盘上留下好几个 193MB；② 副本里 158MB 是 `desktop/.cache/electron.zip`，
    # 一个可以重新下载的安装包。

    try:
        _pg_out = subprocess.run([sys.executable, "-c", r"""
import sys, tempfile, pathlib, os, importlib.util
sys.path.insert(0, ".")
spec = importlib.util.spec_from_file_location("rv", str(pathlib.Path.cwd() / "bin" / "review.py"))
rv = importlib.util.module_from_spec(spec); spec.loader.exec_module(rv)
d = pathlib.Path(tempfile.mkdtemp()) / "box"; (d / "sub").mkdir(parents=True)
f = d / "sub" / "ro.txt"; f.write_text("x", encoding="utf-8"); os.chmod(f, 0o444)
ok, why = rv._purge(d)
print("PURGE", ok, d.exists())
from loop import sandbox as SB
print("SKIP", ".cache" in SB.SKIP_DIRS, "code-index" in SB.SKIP_DIRS)
"""], cwd=str(ROOT), capture_output=True, timeout=120,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _po = (_pg_out.stdout or b"").decode("utf-8", "replace")
        _pe = (_pg_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_pg:
        _pg_out, _po, _pe = None, "", "%s: %s" % (type(_e_pg).__name__, "")
    chk("★★★ 副本删得掉（含只读文件），且删完**验证**它真的不在了 —— "
        "不是 `ignore_errors=True` 那种「删不掉也算删了」",
        "PURGE True False" in _po, (_pe or _po)[-260:])
    chk("★★★ 副本不拷缓存类目录（`.cache` 里那个 158MB 的安装包、代码索引库）—— "
        "否则每轮一次大拷贝，删不掉时就是每轮 193MB 的垃圾",
        "SKIP True True" in _po, (_pe or _po)[-200:])

    _rv2 = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
    chk("★★★ 删除**不进回收站**、删不掉要明说（回收站不会自己清，塞满整机都受影响）",
        "不进回收站" in _rv2 and "_purge(box)" in _rv2
        and "shutil.rmtree(box" not in _rv2,   # 收尾必须走 _purge（它会验证）
        "还在用 ignore_errors 或没说清")


    # ── 本我正文放开成自由形态（2026-10-28 用户口径）──
    # 用户原话：「本我不用再严格输出 5 行格式了，现在本我的测试者身份
    #            已经可以支持他畅所欲言了」。
    # 放开的是**形状**（五行是它没有工具时的笼子）；没放开两样 ——
    # 交空话、替人拍板。那两条跟格式无关，是「判断 vs 判定」这条边界的地面。

    try:
        _free_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib, subprocess
sys.path.insert(0, ".")
root = pathlib.Path.cwd()
tmp = pathlib.Path(tempfile.mkdtemp())

def run(args):
    return subprocess.run([sys.executable, str(root / "bin" / "benni.py"), "check"] + args,
                          capture_output=True, text=True, encoding="utf-8", errors="replace")

free = tmp / "free.md"
free.write_text("它说修好了上下文档位。我在副本里写了个脚本，模拟界面发 300000 下来，\n"
                "跑出来命令里确实带了 --ctx（第 3 步）。\n\n"
                "续跑那条我只读了代码，没有真的起服务点一次「允许」。\n\n"
                "我的判断：看起来过\n", encoding="utf-8")
a = run(["--free", str(free)])
print("FREEOK", a.returncode, json.loads(a.stdout).get("ok"))
b = run([str(free)])
print("OLDRED", b.returncode)

empty = tmp / "e.md"; empty.write_text("看着还行。\n", encoding="utf-8")
c = run(["--free", str(empty)])
print("EMPTY", c.returncode, json.loads(c.stdout).get("ok"))

judge = tmp / "j.md"
judge.write_text("我读了改动，验收通过。这一轮改了 bin/server.py 三处，我看没问题。\n",
                 encoding="utf-8")
d = run(["--free", str(judge)])
print("JUDGE", d.returncode,
      any("判定" in w for w in json.loads(d.stdout).get("warnings") or []))

sys.path.insert(0, str(root / "bin"))
import review as RV
note = RV.put_mark("它对得上。\n\n我的判断：看起来过", "⑤", "实测：1 token")
print("NOTE", "⑤" not in note and "程序附注" in note)

from loop import sandbox as SB
src = pathlib.Path(tempfile.mkdtemp())
(src / "api-token").write_text("K", encoding="utf-8")
(src / "server.key").write_text("K", encoding="utf-8")
(src / "ok.py").write_text("print(1)", encoding="utf-8")
dst = pathlib.Path(tempfile.mkdtemp()) / "b"
SB.create(src, dst)
names = sorted(x.name for x in dst.iterdir())
print("KEYS", "api-token" not in names and "server.key" not in names, "ok.py" in names)
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _fo = (_free_out.stdout or b"").decode("utf-8", "replace")
        _fe = (_free_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_free:
        _free_out, _fo, _fe = None, "", "%s: %s" % (type(_e_free).__name__, "")

    chk("★★★ 自由写的一篇复核（有结论、写了测试、有判断行）**放行**；"
        "同一份拿老契约去查仍然红 —— 老的严格模式没被拆掉",
        "FREEOK 0 True" in _fo and "OLDRED 1" in _fo, (_fe or _fo)[-300:])
    chk("★★★ 「看着还行」这种**交空话**的仍会被点名，但**不再让整轮失败** ——"
        "否决权只该在人手里，程序只负责把事实写出来",
        "EMPTY 0 False" in _fo, (_fe or _fo)[-260:])
    chk("★★★ 写「验收通过」要被提醒**判定权在人** —— 自由之后更容易替人拍板",
        "JUDGE 0 True" in _fo, (_fe or _fo)[-260:])
    chk("★★★ 程序附注不再硬塞一个「⑤」进自由正文（会让人以为被改坏了）",
        "NOTE True" in _fo, (_fe or _fo)[-200:])
    chk("★★★ 工作副本**不拷凭据**（旧的 `runs/benni-box/` 里就躺着一份 api-token，"
        "而副本会被人留着、打包、上传）",
        "KEYS True True" in _fo, (_fe or _fo)[-200:])

    _rvs3 = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
    chk("★★★ 本我不再被要求按五行写（提示词与收尾校验都换掉了）——"
        "否则一份把事说清楚、只是没编号的报告会被判 rc=1，"
        "而上游看到 rc≠0 会当成「本我没干活」",
        "## ⑥ 你是测试者：怎么写随你" in _rvs3
        and '"--free"' in _rvs3
        and "## ⑥ 输出格式（五行" not in _rvs3
        and "按格式给出五行" not in _rvs3,
        "还有地方在强制五行")

    chk("★★★ 结构化记录要标明这一轮是自由形态 —— 否则读的人会把"
        "「doubts 是空的」读成「它一点疑点都没有」（自由形态下根本不分段）",
        '"mode": "free" if _free else "marks"' in _rvs3
        and '"segmented": not _free' in _rvs3,
        "记录里没标形态")


    # ── job：一次委托一个容器，多轮各占 rN/（2026-10-28）──
    # 为什么要有它：无人值守要跑多轮，而"这一族轮次属于同一次委托吗、第 N 轮比
    # 第 N-1 轮好了没有、这轮的人锁参数是什么"这三件事，靠更多命令行参数答不上来。

    try:
        _job_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J

tmp = pathlib.Path(tempfile.mkdtemp())
J.JOBS = tmp / "jobs"

task = tmp / "t.md"
task.write_text("做一件事\n", encoding="utf-8")
J.main(["new", "--task", str(task), "--crew", "l0", "--rounds", "3",
        "--scope", "a.py,b/"])
d = max(J.JOBS.iterdir())
cfg = json.loads((d / "job.json").read_text(encoding="utf-8"))
print("NEW", (d / "task.md").exists(), cfg.get("crew"), cfg.get("max_rounds"),
      cfg.get("scope"))

J.main(["run", "--job", str(d), "--dry"])
print("DRY", [p.name for p in d.glob("r[0-9]*")] == [])

r1 = d / "r1"; r1.mkdir()
(r1 / "session.json").write_text(json.dumps({
    "created": "2026-10-28 10:00:00", "updated": "2026-10-28 10:00:50",
    "round": 1, "status": "success"}), encoding="utf-8")
(r1 / "summary.json").write_text(json.dumps({
    "status": "success", "turns": 3, "actions": 5, "at": "2026-10-28T10:01:00"}),
    encoding="utf-8")
ev = [{"act": "llm", "prompt_tokens": 100, "completion_tokens": 20},
      {"act": "llm", "prompt_tokens": 200, "completion_tokens": 30}]
(r1 / "events.jsonl").write_text("\n".join(json.dumps(x) for x in ev),
                                 encoding="utf-8")
f = J._round_facts(r1)
print("FACTS", f["tokens"].get("prompt"), f["tokens"].get("completion"),
      (f["elapsed_s"] or -1) > 0)
print("RAN", f.get("benni_ran"))

r2 = d / "r2"; r2.mkdir()
try:
    J._next_n(d)
    print("BROKEN", False)
except SystemExit:
    print("BROKEN", True)

print("STATUS", J.main(["status", "--job", str(d)]) == 0)
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _jo = (_job_out.stdout or b"").decode("utf-8", "replace")
        _je = (_job_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_job:
        _job_out, _jo, _je = None, "", "%s: %s" % (type(_e_job).__name__, "")

    chk("★★★ 一个 job 目录装下「参数 + 任务书 + 多轮」，参数**落在文件里**而不是"
        "命令行（25 个参数再加档位/范围/轮数就 30+，而「哪些是人锁的」会完全看不出来）",
        "NEW True l0 3" in _jo, (_je or _jo)[-300:])
    chk("★★★ `run --dry` **不留任何副作用**（实测踩过：它建了个空 r1，"
        "于是真跑时从 r2 开始，第 1 轮凭空消失）",
        "DRY True" in _jo, (_je or _jo)[-260:])
    chk("★★★ 每轮的 token 与耗时读得对 —— 字段是**平铺**的（`prompt_tokens` 挂在"
        "事件上，不在 `usage` 里）；耗时取目录里最晚那个文件，不是 summary 的 at"
        "（那个在收尾复核之前就写了，会少算掉测试者的 40 秒）",
        "FACTS 300 50 True" in _jo, (_je or _jo)[-300:])
    chk("★★ 汇总里分得清「测试者没跑」和「跑了没给判断」——"
        "混成一句，人就会以为它看过但没意见",
        "RAN False" in _jo, (_je or _jo)[-200:])
    chk("★★★ 有不完整的一轮时**停下**，不静默跳到下一号（轮次错位之后极难发现）",
        "BROKEN True" in _jo, (_je or _jo)[-260:])
    chk("★★ status 能跑出来", "STATUS True" in _jo, (_je or _jo)[-200:])

    _jsrc = (ROOT / "bin" / "job.py").read_text(encoding="utf-8")
    _rtsrc2 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★★ 轮次与所属 job 要**落进 session.json**（不能只靠目录名）——"
        "目录名是可以被人改的，判断依据不该建在可改的东西上",
        # ★ 对着**实际写法**断言（2026-10-28 自查）：`_sess.save()` 用的是关键字参数
        #   （`round=...`），第一版按字典键的样子写成 `"round": ...`，于是判据红了
        #   而代码是对的 —— 一条写错的判据比没有判据更费时间。
        'round=int(getattr(a, "round", 0) or 0)' in _rtsrc2
        and 'job=str(getattr(a, "job", "") or "")' in _rtsrc2,
        "run-task 没把轮次落盘")
    chk("★★★ job 必须显式传 `--trace` —— 不传的话 run-task 一条轨迹都不写，"
        "而测试者会**正确地拒绝跑**，于是 l1 档名义上有测试者、实际一个都没跑",
        '"--trace", str(rnd / "trace.jsonl")' in _jsrc
        and '"--round", str(n)' in _jsrc, "job 没传轨迹")


    # ── 范围：这一轮只许改说好的地方（2026-10-28 第 3 步）──
    # 用户原话：「不能出现 agent 因为做完事了自己给自己找活干」。
    # 两道防线：门禁拦"带着路径参数的写"；收尾拿**改动清单**再核一遍，
    # 拦"命令里写文件"那种门禁看不见的。

    try:
        _sc_out = subprocess.run([sys.executable, "-c", r"""
import sys, tempfile, pathlib, importlib.util
sys.path.insert(0, ".")
from loop.policy import Policy

root = pathlib.Path(tempfile.mkdtemp())
(root / "sub").mkdir()
pol = Policy("workspace", root=root, scope=["a.py", "sub/"])
print("IN1", pol.check("write_file", {"path": str(root / "a.py")})[0])
print("IN2", pol.check("write_file", {"path": str(root / "sub" / "d" / "y.py")})[0])
_ok, _why = pol.check("write_file", {"path": str(root / "b.py")})
print("OUT", _ok, "范围" in _why)
print("NONE", Policy("workspace", root=root).check(
    "write_file", {"path": str(root / "b.py")})[0])

spec = importlib.util.spec_from_file_location(
    "rt", str(pathlib.Path.cwd() / "bin" / "run-task.py"))
rt = importlib.util.module_from_spec(spec); spec.loader.exec_module(rt)
ch = {"changed": [{"path": "a.py"}], "added": [{"path": "README.md"}],
      "removed": [{"path": "old.txt"}]}
print("VIO", rt._scope_violations(ch, "a.py", root))
print("CLEAN", rt._scope_violations(ch, "a.py,README.md,old.txt", root) == [])
print("EMPTY", rt._scope_violations(ch, "", root) == [])
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _so = (_sc_out.stdout or b"").decode("utf-8", "replace")
        _se = (_sc_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_sc:
        _sc_out, _so, _se = None, "", "%s: %s" % (type(_e_sc).__name__, "")

    chk("★★★ 范围生效：范围内放行（含子目录）、范围外**拒**，且理由说清是"
        "「不在这一轮的范围里」而不是「你没权限」—— 两者对人的处置完全不同",
        "IN1 True" in _so and "IN2 True" in _so and "OUT False True" in _so,
        (_se or _so)[-300:])
    chk("★★★ 不填范围 = **不限**（现状语义）。这条不能反过来：默认拒绝会让所有"
        "既有调用当场失效，而它们本来就不带范围",
        "NONE True" in _so, (_se or _so)[-200:])
    chk("★★★ 收尾拿**改动清单**再核一遍，能抓到门禁看不见的（命令里写文件、批量写）——"
        "新增和删除也算，不只「改」",
        "VIO ['README.md', 'old.txt']" in _so and "CLEAN True" in _so
        and "EMPTY True" in _so, (_se or _so)[-300:])

    _rts3 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    _jsrc3 = (ROOT / "bin" / "job.py").read_text(encoding="utf-8")
    chk("★★★ 范围一路传到底：job.json → job.py → run-task → 门禁（中间断一环，"
        "范围就是摆设）",
        "Policy(a.policy, scope=[" in _rts3
        and '"--scope", ",".join' in _jsrc3
        and '"--scope", default=""' in _rts3, "有一环没接上")
    chk("★★★ 越界有**独立的退出码 5**，不混进 1（「没跑成」）——"
        "混进去会让人以为任务失败，而它可能活干对了、只是顺手改了别处",
        "if _scope_bad:" in _rts3 and "return 5" in _rts3
        and "越界了（rc=5）" in _rts3, "越界没有独立退出码")
    chk("★★★ 「越界」的停止理由排在**最前** —— 其它理由是「跑够了/没进展」，"
        "只有这条是「它跑出界了」，处置是立刻停下看",
        0 <= _jsrc3.find('_oob = [r for r in rows if r.get("scope_violation")]')
        < _jsrc3.find('mx = int(job.get("max_rounds") or 0)'),
        "越界理由被别的理由盖住了")


    # ── 串职责怎么判：看"它改的是谁的东西"，不看"它有没有写权限" ──（2026-10-28）
    # 测试者必须能写，不然它写不出测试 —— 所以收走工具这条路走不通。
    # 能判的是：它新增测试（本职）还是**改了被审的已有文件**（代做）。

    try:
        _cw_out = subprocess.run([sys.executable, "-c", r"""
import sys, tempfile, pathlib, shutil, importlib.util
sys.path.insert(0, ".")
spec = importlib.util.spec_from_file_location(
    "rv", str(pathlib.Path.cwd() / "bin" / "review.py"))
rv = importlib.util.module_from_spec(spec); spec.loader.exec_module(rv)

root = pathlib.Path(tempfile.mkdtemp())
(root / "greet.py").write_text("x", encoding="utf-8")
box = pathlib.Path(tempfile.mkdtemp()) / "b"
shutil.copytree(root, box)

n1, m1 = rv._classify_wrote(["benni_test_x.py", "greet.py"], box, root)
print("REL", n1, m1)
n2, m2 = rv._classify_wrote(
    [str(box / "benni_test_y.py"), str(box / "greet.py")], box, root)
print("ABS", n2, m2)
n3, m3 = rv._classify_wrote(
    [str(pathlib.Path(tempfile.gettempdir()) / "outside_probe.txt")], box, root)
print("UNKNOWN", n3, m3)
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _co = (_cw_out.stdout or b"").decode("utf-8", "replace")
        _ce = (_cw_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_cw:
        _cw_out, _co, _ce = None, "", "%s: %s" % (type(_e_cw).__name__, "")

    chk("★★★ 分得清「新增测试」（本职）和「改了已有文件」（代做）——"
        "这两件事性质相反，只记路径的话机器判不出来",
        "REL ['benni_test_x.py'] ['greet.py']" in _co
        and "ABS ['benni_test_y.py'] ['greet.py']" in _co, (_ce or _co)[-300:])
    chk("★★★ 模型传的相对路径要按**副本**解，不能按进程 cwd 解 ——"
        "按 cwd 解会把「它新建的测试」全报成「它改了已有文件」，"
        "刚好把这件事说反（实测踩过）",
        "REL ['benni_test_x.py']" in _co, (_ce or _co)[-260:])
    chk("★★ 判不出位置的**一律归到「改了已有」** —— 宁可让人多看一眼，"
        "也不要把可疑的算成干净",
        "UNKNOWN []" in _co and "outside_probe.txt" in _co.split("UNKNOWN")[-1], (_ce or _co)[-200:])

    _rvs9 = (ROOT / "bin" / "review.py").read_text(encoding="utf-8")
    _rts9 = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
    chk("★★★ 记录里把「新增 / 改了已有 / 要人多看一眼」分开写 ——"
        "改了已有又说过，那个「过」可能是它自己改出来的",
        '"new_files": _new_files' in _rvs9 and '"modified_files": _mod_files' in _rvs9
        and '"needs_eye": _needs_eye' in _rvs9, "记录里没分开")
    chk("★★★ 副本必须从**这一轮的工作区**拷，不是仓库根 ——"
        "任务跑在别的目录时，拷仓库根等于让测试者审一个空仓库；"
        "**审错对象比没审更坏**，它还会交出一份像样的报告",
        '"--root", str(root)' in _rts9 and "root=work_root" in _rts9
        and '_src = Path(a.root).resolve() if getattr(a, "root", "") else ROOT' in _rvs9,
        "副本源还是写死的仓库根")
    chk("★★★ 复核**写完正文后崩掉**要出声 —— 原来只判「文件在不在」，"
        "一次 NameError 让结构化记录没写出来，而这件事一点声音都没有",
        "写完正文后异常退出" in _rts9 and "pr.returncode != 0" in _rts9,
        "崩溃仍然是静默的")


    # ── 规划者（plan.py）：起草判据，但**不锁** ──（2026-10-28）
    # 三个角色的第一个。它只做一件事：把自由文本的任务要求变成可执行的判据。
    # 它不能锁契约 —— 出题的人不能同时宣布题目没问题。

    try:
        _pl_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib, importlib.util
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
spec = importlib.util.spec_from_file_location(
    "pl", str(pathlib.Path.cwd() / "bin" / "plan.py"))
pl = importlib.util.module_from_spec(spec); spec.loader.exec_module(pl)

print("J1", pl._extract_json('好的，这是契约：\n```json\n{"done": []}\n```') is not None)
print("J2", pl._extract_json('{"intent": "x"}') is not None)
print("J3", pl._extract_json("随便说点什么") is None)

good, bad = pl._check_shape({"done": [
    {"claim": "甲", "check": "rc", "pass": "0"},
    {"claim": "乙", "check": "", "pass": "0"},
    {"claim": "", "check": "x", "pass": "0"},
    {"claim": "丙", "check": "y"},
]})
print("SHAPE", len(good), len(bad))
"""], cwd=str(ROOT), capture_output=True, timeout=120,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _po2 = (_pl_out.stdout or b"").decode("utf-8", "replace")
        _pe2 = (_pl_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_pl:
        _pl_out, _po2, _pe2 = None, "", "%s: %s" % (type(_e_pl).__name__, "")

    chk("★★★ 规划者的 JSON 提取要三级回退（整体 → 代码块 → 第一个大括号）——"
        "模型常会在前后加一句「好的，这是契约：」，只认整体会让合格产出被当成失败",
        "J1 True" in _po2 and "J2 True" in _po2 and "J3 True" in _po2,
        (_pe2 or _po2)[-260:])
    chk("★★★ 缺 claim / check / pass 的条目**丢掉**，不硬塞进契约 ——"
        "写进去只会让人以为验过了",
        "SHAPE 1 3" in _po2, (_pe2 or _po2)[-200:])

    _plsrc = (ROOT / "bin" / "plan.py").read_text(encoding="utf-8")
    chk("★★★ 规划者**永远不写 done.lock**（起草的人不能同时宣布题目没问题）——"
        "锁只能由人的动作产生",
        "done.lock" in _plsrc and 'lock_p.exists()' in _plsrc
        and "done_p.write_text" in _plsrc
        and not re.search(r"lock_p\s*\.\s*write_text", _plsrc),
        "规划者能自己锁契约")
    chk("★★ 已锁的契约**拒绝被重新起草**（要改只能走人的 amend）",
        "已经锁了" in _plsrc and "起草者不能改已锁的契约" in _plsrc,
        "没有拒绝逻辑")

    # 契约校验：通过时也要给出"过了几条"
    try:
        _vc_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib, subprocess
sys.path.insert(0, ".")
from loop import verify as V
d = pathlib.Path(tempfile.mkdtemp())
d.joinpath("done.json").write_text(json.dumps({
    "task": "x", "intent": "y",
    "done": [{"id": "r1", "claim": "能跑", "check": 'python -c "pass"', "pass": "退出码 0"}]
}, ensure_ascii=False), encoding="utf-8")
subprocess.run([sys.executable, "bin/contract.py", "lock", "--dir", str(d)],
               capture_output=True)
r = V.verify_by_contract(d, d)
print("OK", r.get("ok"), "条数", (r.get("contract") or {}).get("total"))
print("REASON", str(r.get("reason"))[:40])
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _vo = (_vc_out.stdout or b"").decode("utf-8", "replace")
        _ve = (_vc_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_vc:
        _vc_out, _vo, _ve = None, "", "%s: %s" % (type(_e_vc).__name__, "")

    chk("★★★ 判据**通过时也要说清「过了几条」** —— 原来返回 ok=True 而 reason 为空，"
        "人无法复核它是不是真跑了（空契约也是 0 条全过）",
        "OK True 条数 1" in _vo and "1 条判据全过" in _vo, (_ve or _vo)[-300:])

    _loopsrc = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
    chk("★★★ 判据结果要**落进会话状态** —— 只留在返回值里，人翻 session.json 看到的是"
        "`verify: null`，会被读成「这一轮没验」",
        "verify=last_verify" in _loopsrc, "没落盘")


    # ── 「提问 + 多轮」在启动时拦住（2026-10-28）──
    # 无人值守的前提是"有可判定目标，一轮一轮逼近它"。而**一个问题没有「更接近」**：
    # 答案要么站得住要么站不住，第 2 轮不会比第 1 轮更对。跑 N 轮 = 同一件事做 N 遍。

    try:
        _kd_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J

tmp = pathlib.Path(tempfile.mkdtemp())
J.JOBS = tmp / "jobs"
task = tmp / "t.md"; task.write_text("这个方案可行吗？\n", encoding="utf-8")

J.main(["new", "--task", str(task), "--kind", "question", "--rounds", "5",
        "--cwd", str(tmp)])
d = max(J.JOBS.iterdir())
cfg = json.loads((d / "job.json").read_text(encoding="utf-8"))
print("KIND", cfg.get("kind"), cfg.get("max_rounds"))
rc = J.main(["run", "--job", str(d), "--dry"])
print("BLOCK", rc)

cfg["max_rounds"] = 1
(d / "job.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
print("ONE", J.main(["run", "--job", str(d), "--dry"]))

d2 = tmp / "jobs2"
J.JOBS = d2
J.main(["new", "--task", str(task), "--rounds", "5", "--cwd", str(tmp)])
dd = max(d2.iterdir())
print("TASK", J.main(["run", "--job", str(dd), "--dry"]))
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _ko = (_kd_out.stdout or b"").decode("utf-8", "replace")
        _ke = (_kd_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_kd:
        _kd_out, _ko, _ke = None, "", "%s: %s" % (type(_e_kd).__name__, "")

    chk("★★★ 一个「提问 + N 轮」的 job，在**开跑之前**就被拦住（rc=2）——"
        "一个问题没有「更接近」这回事，跑 N 轮只是把同一个问题答 N 遍；"
        "发现得越晚浪费越多",
        "KIND question 5" in _ko and "BLOCK 2" in _ko, (_ke or _ko)[-300:])
    chk("★★★ 拦住时给的是**替代方案**，不是「不许」：轮数设 1 就能跑",
        "ONE 0" in _ko, (_ke or _ko)[-200:])
    chk("★★ 派活（task）的多轮**不受影响** —— 那边的多轮是有意义的（判据没全过就再来一轮）",
        "TASK 0" in _ko, (_ke or _ko)[-200:])

    _jsrc4 = (ROOT / "bin" / "job.py").read_text(encoding="utf-8")
    chk("★★★ 类型要**显式声明**（task / question），不靠猜 ——"
        "漏传参数和「这是聊天」长得一模一样，有人少传一个参数，派活就被当成聊天",
        '"kind": "task"' in _jsrc4 and 'choices=("task", "question")' in _jsrc4
        and "它没有意义" in _jsrc4, "类型还是靠猜")


    # ── 每轮纪要：上一轮的事实 + 这一轮该谁（2026-10-28）──
    # 事实部分**由程序生成，不做模型总结** —— 纪要存在的意义就是"谁做了什么"这个
    # 客观事实；让模型复述自己做了什么，等于把唯一一个客观来源也变成自述。

    try:
        _mo_out = subprocess.run([sys.executable, "-c", r"""
import sys, json, tempfile, pathlib
sys.path.insert(0, ".")
sys.path.insert(0, "bin")
import job as J

R = J._next_role
print("EMPTY", R({})[0])
print("OOB", R({"scope_violation": ["x.py"]})[0])
print("NOVERIFY", R({"contract": {}})[0])
print("FAIL", R({"contract": {"ok": False, "reason": "r"}})[0])
print("PASSOK", R({"contract": {"ok": True}, "verdict": "看起来过"})[0])
print("PASSNO", R({"contract": {"ok": True}, "verdict": "看起来没过"})[0])
print("PASSNONE", R({"contract": {"ok": True}, "verdict": ""})[0])
print("CANT", R({"contract": {"ok": True},
                 "verdict": "判不了（它没给机器可读的判断）"})[0])
print("NO-CLAIM", "不要再找活干" in R({"contract": {"ok": True},
                                       "verdict": "看起来过"})[1])

tmp = pathlib.Path(tempfile.mkdtemp())
J.JOBS = tmp / "jobs"
t = tmp / "t.md"; t.write_text("做点事\n", encoding="utf-8")
J.main(["new", "--task", str(t), "--cwd", str(tmp)])
d = max(J.JOBS.iterdir())
r1 = d / "r1"; r1.mkdir()
(r1 / "session.json").write_text(json.dumps({
    "status": "success", "turns": 4, "round": 1,
    "verify": {"ok": True, "reason": "契约 1 条判据全过", "contract": {"total": 1}}}),
    encoding="utf-8")
(r1 / "changes.json").write_text(json.dumps({
    "changed": [{"path": "a.py"}], "added": [{"path": "b.py"}], "removed": []}),
    encoding="utf-8")
memo, txt = J._memo(d, 2)
print("MEMO-FILES", "a.py" in txt and "b.py" in txt)
print("MEMO-ROLE", memo.get("next_role"))
print("MEMO-JSON", "before" in memo and memo["before"].get("changed"))
"""], cwd=str(ROOT), capture_output=True, timeout=180,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        _mo = (_mo_out.stdout or b"").decode("utf-8", "replace")
        _me = (_mo_out.stderr or b"").decode("utf-8", "replace")
    except Exception as _e_mo:
        _mo_out, _mo, _me = None, "", "%s: %s" % (type(_e_mo).__name__, "")

    chk("★★★ 「这一轮该谁」是**规则推导**，不问模型：越界→人；契约没过→执行者；"
        "契约全过且测试者也说站得住→**人**（而不是让它再找活干）",
        "OOB human" in _mo and "FAIL executor" in _mo
        and "PASSOK human" in _mo and "PASSNO executor" in _mo,
        (_me or _mo)[-300:])
    chk("★★★ 「判不了」不是「有疑点」——它多半是测试者没给出机器能读的那一行判断。"
        "当成疑点让执行者再核一遍，就是白跑一轮，而那一轮判据还会全过",
        "CANT human" in _mo, (_me or _mo)[-300:])
    chk("★★★ 契约**没验**要单独算一种（不能当成「没过」，也不能当成「过」）——"
        "连判据都没跑，说它「没过」会让人以为验过了",
        "NOVERIFY human" in _mo and "PASSNONE human" in _mo, (_me or _mo)[-260:])
    chk("★★★ 推导出「该人」时，纪要要**明说别自己找活** ——"
        "这一条防的正是「做完了顺手再干点」",
        "NO-CLAIM True" in _mo, (_me or _mo)[-200:])
    chk("★★ 纪要里要写出上一轮**真正变了哪些文件**（含新增），"
        "而不是让模型总结「我做了什么」",
        # ★ 对着**实际输出**断言（2026-10-28 又踩一次）：`MEMO-JSON` 打的是
        #   changed 的值（一个列表），不是布尔。第一版写成 `"MEMO-JSON True"`，
        #   于是判据红了而代码是对的。
        "MEMO-FILES True" in _mo and "['a.py', 'b.py']" in _mo, (_me or _mo)[-300:])

    _jsrc5 = (ROOT / "bin" / "job.py").read_text(encoding="utf-8")
    chk("★★★ 纪要要拼进**这一轮的任务书**并落盘（memo.json）——"
        "落盘才查得到「它当时看到的到底是什么」，提示词里的东西跑完就没了",
        'round_task.write_text' in _jsrc5 and '"memo.json"' in _jsrc5
        and '"--task", str(round_task)' in _jsrc5, "纪要没进任务书")
