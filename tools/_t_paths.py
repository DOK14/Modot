# -*- coding: utf-8 -*-
"""一次性探针：程序根 / 数据根分开了吗（模拟打包形态）。

做法：起一个**子进程**服务，只给它 `HARNESS_DATA=<临时目录>`，
然后走真实接口写东西，看落在哪。
为什么要子进程：`paths.py` 的两个根是**进程级**的（打包时由 Electron 在 spawn 前注入），
在同进程里改环境变量测出来的东西不算数。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

# ★ 绕开系统代理（这台机器连 127.0.0.1 都会被转发成 502）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 8899
# ★ 接口要钥匙（2026-10-26）。这个探针自己起服务，所以钥匙它说了算 ——
#   用环境变量给，不去碰真实数据目录里那把（探针不该改用户的钥匙）。
TOKEN = "paths-probe-token"
DATA = Path(tempfile.mkdtemp(prefix="datasplit-"))
ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


def get(path, key=True):
    hd = {"X-Harness-Token": TOKEN} if key else {}
    rq = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path), headers=hd)
    with _OPENER.open(rq, timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def post(path, obj):
    req = urllib.request.Request(
        "http://127.0.0.1:%d%s" % (PORT, path),
        data=json.dumps(obj).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "X-Harness-Token": TOKEN}, method="POST")
    with _OPENER.open(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def files_under(p: Path) -> set:
    if not p.exists():
        return set()
    return {str(x.relative_to(p)) for x in p.rglob("*") if x.is_file()}


def some(p: Path, n: int = 5) -> list:
    return sorted(files_under(p))[:n]


_repo_before = files_under(ROOT / "runs") | files_under(ROOT / ".harness") | files_under(ROOT / "harness")
_env = dict(os.environ, HARNESS_DATA=str(DATA), PYTHONIOENCODING="utf-8",
            HARNESS_TOKEN=TOKEN)      # 探针自己起服务，钥匙也自己给（不碰真实那把）
# ★ 别再往仓库里写：这两个是测试用的覆盖，指向临时目录
_env.pop("HARNESS_RULES", None)
_env.pop("HARNESS_PROPOSED", None)

proc = subprocess.Popen([sys.executable, "bin/server.py", "--port", str(PORT)],
                        cwd=str(ROOT), env=_env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
try:
    ready = False
    for _ in range(60):
        try:
            # ★ 要带 `?full=1`：不带 full 的 health 只回「我在跑」（2026-10-26 收窄的），
            #   两个根是"要看细节"，得有钥匙才给。这次探针有钥匙。
            h = get("/api/health?full=1")
            ready = True
            break
        except Exception:
            time.sleep(0.25)
    chk("A0 服务起来了（数据根指到临时目录）", ready)
    if ready:
        p = h.get("paths") or {}
        chk("A1 健康检查自报「两个根分开了」，且数据根就是给的那个目录",
            p.get("split") is True and Path(p.get("data", "")).resolve() == DATA.resolve(),
            p)
        chk("A2 数据目录可写（这最常出问题：装完写不进去，界面表现成「保存失败」）",
            p.get("data_writable") is True, p)

        chk("B1 播种：记忆树拷到数据目录了（不拷的话首次启动是空树）",
            (DATA / "memory" / "tree").is_dir()
            and any((DATA / "memory" / "tree").glob("*.md")),
            some(DATA / "memory"))
        chk("B2 播种：档位配置也拷过去了（不然 build() 找不到记忆库）",
            (DATA / "harness" / "charter.json").exists())
        chk("B3 播种：项目级 policy 拷过去了", (DATA / ".harness" / "policy.json").exists())

        st = get("/api/state")
        chk("C1 总纲能从数据目录拼出来（不是空的）", (st.get("chars") or 0) > 0, st.get("chars"))

        rl = get("/api/rules")
        ids = [x["id"] for x in (rl.get("detail") or [])]
        if ids:
            post("/api/rules/toggle", {"id": ids[0]})
        chk("D1 勾选表写进了**数据目录**",
            (DATA / ".harness" / "rules.json").exists(), ids[:1])
        chk("D2 而且仓库里那份没被动（开发态的表还在原处）",
            (ROOT / ".harness" / "rules.json").exists()
            and json.loads((ROOT / ".harness" / "rules.json").read_text(
                encoding="utf-8")).get("modes") == {},
            "仓库里的表被改了")

        # ★ 不真起会话：那会真的跑一轮任务、花一次模型调用。
        #   改成看服务自报的 runs 落点 —— 它和真正的写用的是同一个常量。
        chk("E1 服务自报的 runs 落点在数据目录下",
            Path(p.get("runs", "")).resolve() == (DATA / "runs").resolve(),
            p.get("runs"))
finally:
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except Exception:
        proc.kill()

_repo_after = files_under(ROOT / "runs") | files_under(ROOT / ".harness") | files_under(ROOT / "harness")
_new = sorted(_repo_after - _repo_before)
chk("F1 ★ 整个过程**没有往仓库里写新东西**（打包后仓库是只读的）",
    not _new, _new[:6])

shutil.rmtree(DATA, ignore_errors=True)
print("\n结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
