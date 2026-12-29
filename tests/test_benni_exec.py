"""用真执行器验四件事（不打桩）：
① 本我通过 exec_readonly 真能跑命令，拿到退出码
② 跑的时候 _BUSY 亮着，跑完熄掉（漏一条路径 = 本我从此再也不复跑）
③ 自我在跑时，本我 skip_if_busy 会退让，且不占名额
④ 复跑真的把"它说过了但我跑不过"报出来
"""
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, ".")
from loop import live as LV
from loop import tools as TL

tmp = Path(tempfile.mkdtemp())
fail = tmp / "fail.py"
fail.write_text("raise SystemExit(3)\n", encoding="utf-8")
okp = tmp / "ok.py"
okp.write_text("print('fine')\n", encoding="utf-8")

PY = sys.executable

# ① 真跑（显式传 root=tmp，满足只读白名单的工作区路径边界）
r = TL.exec_readonly([PY, str(okp)], root=tmp)
assert r["ok"] is True and r["rc"] == 0, r
print("① 真跑成功路径 OK（rc=%s）" % r["rc"])

r2 = TL.exec_readonly([PY, str(fail)], root=tmp)
assert r2["ok"] is False and r2["rc"] == 3, r2
print("① 真跑失败路径 OK（rc=%s）" % r2["rc"])

# ② _BUSY 在跑的时候亮、跑完熄
seen = {}
def _probe():
    time.sleep(0.4)
    seen["busy"] = TL._BUSY.is_set()

slow = tmp / "slow.py"
slow.write_text("import time\ntime.sleep(1.2)\n", encoding="utf-8")
t = threading.Thread(target=_probe, daemon=True)
t.start()
TL.exec_readonly([PY, str(slow)], root=tmp)
t.join()
assert seen.get("busy") is True, "跑的时候旗子没亮 —— 退让机制是假的"
assert TL._BUSY.is_set() is False, "跑完旗子没熄 —— 本我以后再也不复跑了"
print("② _BUSY 亮/熄正确")

# ③ 自我在跑时退让
out = {}
def _during():
    time.sleep(0.3)
    out["r"] = TL.exec_readonly([PY, str(okp)], skip_if_busy=True, root=tmp)

t2 = threading.Thread(target=_during, daemon=True)
t2.start()
TL.exec_readonly([PY, str(slow)], root=tmp)
t2.join()
assert out["r"].get("skipped") is True, "自我在跑时本我还抢了：%s" % out["r"]
print("③ 自我在跑时本我退让 OK")

# ④ 端到端：说"过了"但复跑不过
class FS:
    def __init__(self, d):
        self.events_path = str(d / "e.jsonl")
        self.got = []
    def emit(self, act, **kw):
        self.got.append(dict(act=act, **kw))

d = Path(tempfile.mkdtemp())
(d / "e.jsonl").write_text("", encoding="utf-8")
w = LV.Watcher(FS(d), task="t", prov_get=None,
               exec_fn=lambda cmd: TL.exec_readonly(cmd, skip_if_busy=True, root=tmp))
w._handle([{"act": "tool", "tool": "run_check",
            "args": {"cmd": [PY, str(fail)]}, "ok": True, "out": "假装成功"},
           {"act": "say", "text": "验收全绿了"}], allow_model=False)
notes = []
for e in w.sess.got:
    if e.get("act") == "check":
        notes += e.get("items") or []
assert len(notes) == 1, notes
assert "退出码 3" in notes[0]["text"], notes
print("④ 端到端 OK：%s" % notes[0]["text"])

print("\n四条全过（真执行器，未打桩）")
