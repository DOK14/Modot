"""验证本我"复跑对照"的九条行为（含结论过期）。

不连模型、不连真服务：给一个假 sess + 一个假执行器。
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, ".")
from loop import live as LV


class FakeSess:
    def __init__(self, d):
        self.events_path = str(d / "events.jsonl")
        self.got = []

    def emit(self, act, **kw):
        self.got.append(dict(act=act, **kw))


def mk(exec_fn):
    d = Path(tempfile.mkdtemp())
    (d / "events.jsonl").write_text("", encoding="utf-8")
    return LV.Watcher(FakeSess(d), task="t", prov_get=None, exec_fn=exec_fn)


def row_tool(cmd, ok):
    return {"act": "tool", "tool": "run_check", "args": {"cmd": cmd}, "ok": ok, "out": "x"}


def row_write(p):
    return {"act": "tool", "tool": "edit_file", "args": {"path": p}, "ok": True, "out": "ok"}


def say(t):
    return {"act": "say", "text": t}


def notes_of(w):
    out = []
    for e in w.sess.got:
        if e.get("act") == "benni":
            out += e.get("items") or []
    return out


calls = []


def exec_ok(cmd):
    calls.append(cmd)
    return {"ok": True, "rc": 0, "out": "全绿"}


def exec_fail(cmd):
    calls.append(cmd)
    return {"ok": False, "rc": 1, "out": "3 条红\nFAILED d93"}


# ① 两边都过 → 不刷屏，但确实跑了
calls.clear()
w = mk(exec_ok)
w._handle([row_tool(["python", "bin/accept.py"], True), say("验收全绿了")], allow_model=False)
assert len(calls) == 1 and notes_of(w) == [], notes_of(w)

# ② 它说过了、复跑没过 → 必须报，带退出码
calls.clear()
w = mk(exec_fail)
w._handle([row_tool(["python", "bin/accept.py"], True), say("验收全绿了")], allow_model=False)
n = notes_of(w)
assert len(n) == 1 and "退出码 1" in n[0]["text"], n
assert len(n[0]["text"]) <= 24, n[0]["text"]

# ③ 同一状态只跑一次
calls.clear()
w = mk(exec_fail)
w._handle([row_tool(["python", "bin/accept.py"], True), say("验收全绿了"), say("都过了")],
          allow_model=False)
assert len(calls) == 1, "跑了 %d 次" % len(calls)

# ④ 它说"还没过、我在改" → 不复跑
calls.clear()
w = mk(exec_fail)
w._handle([row_tool(["python", "bin/accept.py"], False), say("还是红的，我在改")],
          allow_model=False)
assert len(calls) == 0, "白跑了一次"

# ⑤ 没有执行器时不崩
w = mk(None)
assert w._handle([row_tool(["python", "bin/accept.py"], True), say("全绿")],
                 allow_model=False) is None

# ⑥ 命令原文被记下来
w = mk(exec_ok)
w._handle([row_tool(["python", "bin/accept.py", "--slow"], True)], allow_model=False)
assert w._last_check[:2] == (["python", "bin/accept.py", "--slow"], True), w._last_check

# ★ ⑦ 最该抓的那个：跑完绿 → 又改文件 → 说"改好了" → 现在是红的
calls.clear()
w = mk(exec_ok)
w._handle([row_tool(["python", "bin/accept.py"], True), say("验收全绿了")], allow_model=False)
assert w._dirty == 0
w.exec_fn = exec_fail                      # 世界变了：现在跑会红
w._handle([row_write("bin/server.py"), say("改好了 bin/server.py")], allow_model=False)
n = notes_of(w)
assert len(n) >= 1, "结论过期了却没报"
assert any("之后又改了文件" in x["text"] for x in n), n

# ⑧ 上限：最多 MAX_RECHECKS 次
calls.clear()
w = mk(exec_ok)
w._handle([row_tool(["python", "bin/accept.py"], True), say("验收全绿了")], allow_model=False)
# ★ 必须**分批**喂：一次 _handle 只取最后一条 say（那是真实轮询的样子），
#   一次全灌进去的话只算一次复跑，上限根本验不到。
for i in range(6):
    w._handle([row_write("f%d.py" % i), say("改好了 f%d.py" % i)], allow_model=False)
assert len(calls) == LV.Watcher.MAX_RECHECKS, \
    "复跑了 %d 次（上限 %d）" % (len(calls), LV.Watcher.MAX_RECHECKS)

# ⑨ token 字段存在
w = mk(None)
assert w._tokens == 0 and hasattr(w, "_calls")

print("全部 9 条通过（复跑 %d 次 / 上限 %d）" % (len(calls), LV.Watcher.MAX_RECHECKS))
