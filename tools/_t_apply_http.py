# -*- coding: utf-8 -*-
"""一次性探针：合并入口走 HTTP 走通没有（造一个真 git 仓库当工作区）。

要回答四件事：
  A diff 能应用，文件真的变了
  B 应用完 meta 里有 applied 标记
  C 再点一次不重复应用（返回 already）
  D 工作区已经变了之后，应用会被拒，而且**一个字都不动**
"""
import json
import shutil
import subprocess
import sys
import tempfile
import urllib.request

# ★ 这台机器有 http_proxy，连 127.0.0.1 都被转发（返回 502 Bad Gateway）。
#   探针必须显式绕开代理 —— 和启动器里那句 no-proxy-server 是同一个坑。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from loop import sandbox as SB            # noqa: E402

API = "http://127.0.0.1:8788"
W = Path(tempfile.mkdtemp(prefix="apx-"))
REPO = W / "repo"
REPO.mkdir()
SID = "_probe_apply"
SD = ROOT / "runs" / SID
ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


def git(*a, **kw):
    return subprocess.run(["git", "-C", str(REPO), "-c", "user.email=t@t",
                           "-c", "user.name=t"] + list(a), capture_output=True,
                          text=True, encoding="utf-8", errors="replace", **kw)


def post(path):
    req = urllib.request.Request(API + path, method="POST",
                                 data=b"{}",
                                 headers={"Content-Type": "application/json"})
    try:
        with _OPENER.open(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception:
            return e.code, {}


(REPO / "a.txt").write_text("第一行\n第二行\n", encoding="utf-8")
git("init", "-q")
git("add", "-A")
git("commit", "-qm", "init")

# 造一份"子任务改动"：用真的 sandbox.diff 生成，不手写
WS = W / "ws"
SB.create(REPO, WS)
(WS / "a.txt").write_text("第一行\n改过的第二行\n", encoding="utf-8")
(WS / "new.txt").write_text("新文件\n", encoding="utf-8")
d = SB.diff(REPO, WS)

shutil.rmtree(SD, ignore_errors=True)
(SD / "sub" / "1").mkdir(parents=True)
(SD / "task.md").write_text("改一改 a.txt\n", encoding="utf-8")
(SD / "session.json").write_text(json.dumps(
    {"id": SID, "cwd": str(REPO), "status": "success", "task": "改一改 a.txt"},
    ensure_ascii=False), encoding="utf-8")
(SD / "sub" / "1" / "change.diff").write_text(d["text"], encoding="utf-8")
(SD / "sub" / "1" / "meta.json").write_text(json.dumps(
    {"kind": "worker", "label": "改 a", "status": "success",
     "change": d["stat"], "usage": {"total_tokens": 1234, "calls": 2}},
    ensure_ascii=False), encoding="utf-8")

# A 应用
st, b = post("/api/sessions/%s/sub/1/apply" % SID)
print("apply ->", st, str(b)[:160])
chk("A 应用成功", st == 200 and b.get("ok"), (st, b))
chk("A2 文件真的变了",
    (REPO / "a.txt").read_text(encoding="utf-8") == "第一行\n改过的第二行\n",
    (REPO / "a.txt").read_text(encoding="utf-8"))
chk("A3 新增的文件也来了", (REPO / "new.txt").exists())

meta = json.loads((SD / "sub" / "1" / "meta.json").read_text(encoding="utf-8"))
chk("B meta 里记了 applied 和时间", meta.get("applied") is True and meta.get("applied_at"),
    meta)

st2, b2 = post("/api/sessions/%s/sub/1/apply" % SID)
chk("C 再点一次不重复应用（already）", st2 == 200 and b2.get("already"), (st2, b2))

# D 工作区变了 ⇒ 拒绝，且不动文件
(SD / "sub" / "2").mkdir(parents=True, exist_ok=True)
(SD / "sub" / "2" / "change.diff").write_text(d["text"], encoding="utf-8")
(SD / "sub" / "2" / "meta.json").write_text(json.dumps(
    {"kind": "worker", "change": d["stat"]}, ensure_ascii=False), encoding="utf-8")
(REPO / "a.txt").write_text("第一行\n改过的第二行\n别人又动了一下\n", encoding="utf-8")
before = (REPO / "a.txt").read_text(encoding="utf-8")
st3, b3 = post("/api/sessions/%s/sub/2/apply" % SID)
print("冲突时 ->", st3, str(b3)[:200])
chk("D 工作区变了 ⇒ 拒（409），不是硬打", st3 == 409 and not b3.get("ok"), (st3, b3))
chk("D2 拒绝时一个字都没动", (REPO / "a.txt").read_text(encoding="utf-8") == before)

shutil.rmtree(W, ignore_errors=True)
print("\n会话目录留在 %s（看完挪进 _trash）" % SD)
print("结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
