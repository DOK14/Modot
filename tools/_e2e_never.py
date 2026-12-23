# -*- coding: utf-8 -*-
"""端到端走查「以后这类都别问」：真起服务、真点按钮、真写规则文件、真撤。

★ 为什么必须**自带一套临时环境**（2026-10-26 的教训）：
  第一次跑的时候服务用的是真数据根，结果真许可表里留下了两条 grant
  （一条 `cat x.bin`、一条 `cat id_rsa`）。虽然底线会先拦住，但那两条
  确实是"留在用户机器上的、针对私钥的许可" —— 走查不许留下这种东西。
  ⇒ 现在：临时数据根 + 临时许可表 + 临时提案表，规则文件从**真规则**复制一份当起点，
  跑完整个目录删掉。这样它可以在任何机器上随便跑，不留痕。

用法：
    python tools/_e2e_never.py
（验收里也会跑它 —— 静态判据看不出路由名/字段名对不对。）
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="_e2e_never-"))
(TMP / "harness").mkdir(parents=True, exist_ok=True)
shutil.copy2(ROOT / "harness" / "sandbox_rules.json", TMP / "harness" / "sandbox_rules.json")
(TMP / "api-token").write_text("e2e-token-0123456789", encoding="utf-8")

# ★ 本进程也要指过去（2026-10-26 走查逮到的）：只给子进程设环境的话，
#   本进程的 `sandbox_rules` 读的还是**真规则文件**，于是"服务采纳了、这里还是 ask"
#   —— 看起来像功能坏了，其实是两套环境各读一份。
os.environ["HARNESS_DATA"] = str(TMP)
os.environ["HARNESS_GRANTS"] = str(TMP / "grants.jsonl")
os.environ["HARNESS_PROPOSED"] = str(TMP / "proposed.json")
ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}

from loop import grants as G          # noqa: E402
from loop import ruleedit as RE       # noqa: E402
from loop import sandbox_rules as SB  # noqa: E402

# ★ 端口**不写死**（2026-10-29 撞到）：原来硬写 8799，而那天正好有一个手工起的
#   服务蹲在 8799 上 —— 脚本自己的服务起不来（端口占用），它的请求就全打到
#   **别人那台**上，带着自己的假钥匙 ⇒ 一片 401。而报错看起来像"鉴权坏了"。
#   走查脚本要能在任何机器上随便跑，就不能假定某个端口是空的。
def _free_port(start: int = 8799) -> int:
    import socket
    for _p in range(start, start + 30):
        with socket.socket() as _s:
            try:
                _s.bind(("127.0.0.1", _p))
                return _p
            except OSError:
                continue
    raise RuntimeError("8799-8828 都占着，找不到空端口")


PORT = _free_port()
TOK = "e2e-token-0123456789"
RULES = TMP / "harness" / "sandbox_rules.json"

srv = subprocess.Popen([sys.executable, "bin/server.py", "--port", str(PORT)],
                       cwd=str(ROOT), env=ENV,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def api(path, body=None):
    url = "http://127.0.0.1:%d/api%s" % (PORT, path)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("X-Harness-Token", TOK)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"raw": raw[:200]}


n = 0
ok = True


def chk(name, cond, detail=""):
    global ok, n
    n += 1
    print(("  OK " if cond else "  NO ") + name + ("" if cond else "  <- %s" % (detail,)))
    ok = ok and bool(cond)


try:
    for _ in range(60):
        try:
            if api("/health")[0] == 200:
                break
        except Exception:
            pass
        time.sleep(0.2)

    TARGET = Path.home() / "AppData" / "Local" / "_e2e_never" / "x.bin"
    SIG = G.sig_cmd(["cat", str(TARGET)])
    _dv = SB.decide_file("read", TARGET)
    SCOPE = RE.scope_from_rule(_dv["rule"], _dv["path"], "read")

    print("0 起点")
    chk("0.1 这个路径现在要问人", _dv["action"] == "ask", _dv)
    chk("0.2 范围算出来了（界面点按钮时带的就是这个）", SCOPE.get("domain") == "file", SCOPE)

    print("1 点「以后这类都别问」")
    ORIG = RULES.read_bytes()
    st, d = api("/grants", {"act": "never", "sig": SIG, "kind": "cmd", "label": "cat x.bin",
                            "scope": SCOPE, "why": "端到端走查"})
    chk("1.1 服务接受（200）", st == 200, (st, d))
    chk("1.2 这一步拿到了许可（否则人还得再点一次）", d.get("sig") == SIG, d.get("error"))
    chk("1.3 免问提案记下了", (d.get("proposal") or {}).get("ok") is True, d.get("proposal"))
    chk("1.4 规则文件**一个字没变**（采纳前它不存在）", RULES.read_bytes() == ORIG)

    print("2 待采纳区里能看见它")
    _it = [x for x in (api("/proposed")[1].get("items") or []) if x.get("kind") == "allow"]
    chk("2.1 有一条免问提案", len(_it) == 1, len(_it))
    chk("2.2 提案带着范围（不是一句自然语言）",
        (_it[0].get("allow") or {}).get("path") == SCOPE["path"], _it[0].get("allow"))
    chk("2.3 标题说清是哪个动作 + 哪段路径",
        "读" in _it[0]["title"] and SCOPE["path"] in _it[0]["title"], _it[0]["title"])

    print("3 采纳")
    st, ad = api("/proposed/adopt", {"id": _it[0]["id"]})
    chk("3.1 采纳成功", st == 200 and ad.get("ok") is True, ad)
    chk("3.2 现在不问人了", SB.decide_file("read", TARGET)["action"] == "allow",
        SB.decide_file("read", TARGET))
    chk("3.3 写仍然要问（例外只写了 read）", SB.decide_file("write", TARGET)["action"] == "ask",
        SB.decide_file("write", TARGET))
    chk("3.4 规则文件里真的多了一条例外",
        bool((json.loads(RULES.read_text(encoding="utf-8")).get("allow_rules") or {}).get("file")))
    chk("3.5 提案从待采纳区消失",
        not [x for x in (api("/proposed")[1].get("items") or []) if x.get("kind") == "allow"])

    print("4 状态页能看见它")
    _ex = (api("/grants")[1].get("exceptions") or {}).get("items") or []
    chk("4.1 免问例外列表里有它", any(x.get("key") == SCOPE["path"] for x in _ex), _ex)
    chk("4.2 能拿到 id（撤销靠它）", any(x.get("id") for x in _ex), _ex)

    print("5 撤掉")
    _x = [x for x in _ex if x.get("key") == SCOPE["path"]][0]
    st, rv = api("/rules/exception/revoke",
                 {"id": _x.get("id"), "domain": "file", "key": _x["key"]})
    chk("5.1 撤成功", st == 200 and rv.get("ok") is True, rv)
    chk("5.2 回到问人（唯一的安全阀）", SB.decide_file("read", TARGET)["action"] == "ask",
        SB.decide_file("read", TARGET))

    print("6 底线那条路根本走不通")
    st, d2 = api("/grants", {"act": "never",
                             "sig": G.sig_cmd(["cat", str(Path.home() / ".ssh" / "id_rsa")]),
                             "kind": "cmd", "label": "cat id_rsa",
                             "scope": {"domain": "file", "action": "read",
                                       "path": Path.home().as_posix() + "/.ssh/**"},
                             "why": "端到端走查"})
    chk("6.1 提案阶段就拒，理由说清是底线",
        (d2.get("proposal") or {}).get("ok") is False
        and "底线" in ((d2.get("proposal") or {}).get("error") or ""), d2.get("proposal"))
    chk("6.2 待采纳区里没有这条（不会冒出一条点不动的提案）",
        not [x for x in (api("/proposed")[1].get("items") or [])
             if ".ssh" in json.dumps(x, ensure_ascii=False)])

    print("7 这一轮没碰真环境")
    chk("7.1 临时数据根里才有多出来的东西",
        (TMP / "harness" / "sandbox_rules.json").exists()
        and (TMP / "grants.jsonl").exists())
    chk("7.2 真规则文件里没有 allow_rules（走查没有污染用户机器）",
        "allow_rules" not in json.loads(
            (ROOT / "harness" / "sandbox_rules.json").read_text(encoding="utf-8")))
finally:
    try:
        srv.terminate()
        srv.wait(timeout=8)
    except Exception:
        try:
            srv.kill()
        except Exception:
            pass
    shutil.rmtree(str(TMP), ignore_errors=True)

print()
print(("端到端通过（%d 条）" % n) if ok else "端到端有问题（%d 条）" % n)
sys.exit(0 if ok else 1)
