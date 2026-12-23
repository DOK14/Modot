# -*- coding: utf-8 -*-
"""一次性探针：steer（中途插话）到底进没进它的上下文。

要回答四件事：
  A 它跑到一半时塞进 steer.txt，**下一轮**它真的看到了（消息里出现那句话）
  B 那句话只生效一次（取走即删，不会每轮重复变成噪音）
  C 已经跑完的子任务再插话 ⇒ 明说"没用上"，不假装送达
  D 接口把话写进了 sub/<n>/steer.txt
"""
import json
import shutil
import sys
import tempfile
import urllib.error
import urllib.request

# ★ 这台机器有 http_proxy，连 127.0.0.1 都被转发（返回 502 Bad Gateway）。
#   探针必须显式绕开代理 —— 和启动器里那句 no-proxy-server 是同一个坑。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loop import subagent as SUB         # noqa: E402
from loop.provider import Reply          # noqa: E402

API = "http://127.0.0.1:8788"
W = Path(tempfile.mkdtemp(prefix="str-"))
REPO = W / "repo"
REPO.mkdir()
(REPO / "a.txt").write_text("x\n", encoding="utf-8")
SD = W / "sub" / "1"
ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


class SP:
    """第一轮：自己往目录里塞一句"人说的话"，然后调工具；
    第二轮：检查那句话有没有进它的消息。"""
    name = "s"
    label = "s-1"
    supports_stream = False

    def __init__(self, sd):
        self.turn = 0
        self.sd = sd
        self.saw = False
        self.saw_text = ""

    def chat(self, messages, tools, should_stop=None):
        self.turn += 1
        if self.turn == 1:
            (self.sd / "steer.txt").write_text("别查 a.txt 了，去看 b.txt\n",
                                               encoding="utf-8")
            return Reply(tool_calls=[{"id": "1", "name": "read_file",
                                      "args": {"path": "a.txt"}}])
        for m in messages:
            c = str(getattr(m, "content", "") or "")
            if "人在中途补了一句" in c:
                self.saw = True
                self.saw_text = c
        return Reply(text="好，改看 b.txt")


p = SP(SD)
r = SUB.run("看看 a.txt", p, REPO, kind="explorer", sub_dir=SD)
chk("A 下一轮它真的看到了那句插话", p.saw, p.saw_text[:120] or "没看到")
chk("A2 措辞是「人在中途补了一句」（不是复核批注那套）",
    "人在中途补了一句" in p.saw_text, p.saw_text[:80])
chk("B 取走即删（文件没了，不会每轮重复）", not (SD / "steer.txt").exists(),
    "steer.txt 还在")
rows = [json.loads(x) for x in (SD / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()]
chk("B2 事件流里有一条 steer（事后能查到人插过话）",
    any(x.get("act") == "steer" for x in rows),
    [x.get("act") for x in rows])


def post(path, body):
    req = urllib.request.Request(API + path, method="POST",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with _OPENER.open(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception:
            return e.code, {}


# ── HTTP 接口 ──
SID = "_probe_steer"
D = ROOT / "runs" / SID
shutil.rmtree(D, ignore_errors=True)
(D / "sub" / "1").mkdir(parents=True)
(D / "task.md").write_text("插话测试\n", encoding="utf-8")
(D / "session.json").write_text(json.dumps({"id": SID, "cwd": str(REPO)}), encoding="utf-8")
(D / "sub" / "1" / "meta.json").write_text(json.dumps(
    {"kind": "explorer", "status": "running"}, ensure_ascii=False), encoding="utf-8")

st, b = post("/api/sessions/%s/sub/1/steer" % SID, {"text": "只看 bin/ 目录"})
chk("D 接口收下了（200）", st == 200 and b.get("ok"), (st, b))
sp = D / "sub" / "1" / "steer.txt"
chk("D2 话真的写进了 steer.txt", sp.exists() and "只看 bin/" in sp.read_text(encoding="utf-8"),
    sp.read_text(encoding="utf-8") if sp.exists() else "没有文件")

(D / "sub" / "1" / "meta.json").write_text(json.dumps(
    {"kind": "explorer", "status": "success"}, ensure_ascii=False), encoding="utf-8")
st2, b2 = post("/api/sessions/%s/sub/1/steer" % SID, {"text": "再补一句"})
chk("C 已经跑完 ⇒ 409 且明说「没用上」（不假装送达）",
    st2 == 409 and b2.get("late") is True, (st2, b2))

shutil.rmtree(W, ignore_errors=True)
print("\n会话目录留在 %s（看完挪进 _trash）" % D)
print("结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
