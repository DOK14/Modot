# -*- coding: utf-8 -*-
"""一次性探针：hooks 的两个新时机（UserPromptSubmit / PreCompact）+ matcher 语义。

要钉住的六件事：
1. 六个事件都在 `EVENTS` 里，且**只有**这六个（多出来等于配了不触发）。
2. 不写 matcher ⇒ 任何事件都跑（老行为不变）。
3. 写了 matcher 但事件没有 `tool` ⇒ 退到**事件名**匹配（不然永远不触发，
   而配的人只会觉得"时灵时不灵"）。
4. 写了 matcher + 有 tool ⇒ 仍然匹配**工具名**（PostToolUse 的老语义不变）。
5. 两个新事件的调用点在（`run-task.py` 的 `--task`/`--say` 两个入口、`loop.py` 的压缩之前），
   而且 payload 里带的东西够用（人可以据此写判断）。
6. 钩子失败/超时**不抛**，只标在结果里 —— 观察型的钩子不能把任务停死。
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="_probe_hk2-"))
os.environ["HARNESS_HOOKS"] = str(_TMP / "hooks.json")
os.environ["HARNESS_ROOT"] = str(_TMP)

from loop import hooks as HK      # noqa: E402

_n = 0
ok = True


def chk(name, cond, detail=""):
    global ok, _n
    _n += 1
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


def write_hooks(d: dict):
    (_TMP / "hooks.json").write_text(json.dumps({"hooks": d}, ensure_ascii=False),
                                     encoding="utf-8")
    HK._CACHE.clear()


PY = sys.executable


def cmd_py(code: str) -> str:
    """一个"把 stdin 收到的 JSON 再吐回去"的探针命令（能看见 payload 长什么样）。"""
    return '"%s" -c "%s"' % (PY, code.replace('"', '\\"'))


print("A 事件表")
chk("A1 六个事件都在", set(HK.EVENTS) == {"SessionStart", "UserPromptSubmit", "PostToolUse",
                                          "PreCompact", "Stop", "SessionEnd"}, HK.EVENTS)
chk("A2 没有 PreToolUse（否决权还没想清楚，不能先接）",
    "PreToolUse" not in HK.EVENTS)

print("B 不写 matcher ⇒ 都跑")
write_hooks({"UserPromptSubmit": [{"command": cmd_py(
    "import sys,json;d=json.load(sys.stdin);print(d.get('prompt','')[:20])")}]})
_r = HK.run("UserPromptSubmit", {"event": "UserPromptSubmit", "prompt": "帮我看看这个"}, ROOT)
chk("B1 跑到了一次", len(_r) == 1 and _r[0].get("ok") is True, _r)
chk("B2 stdin 里拿得到 prompt（不是拼进命令行）", "帮我看看" in (_r[0].get("out") or ""),
    _r[0].get("out"))

print("C 写了 matcher、事件没有 tool ⇒ 退到事件名")
write_hooks({"PreCompact": [{"matcher": "PreCompact", "command": cmd_py(
    "import sys,json;d=json.load(sys.stdin);print(d.get('tokens'),d.get('limit'))")}]})
_r = HK.run("PreCompact", {"event": "PreCompact", "tokens": 1234, "limit": 4000}, ROOT)
chk("C1 matcher 写事件名能匹配上（修好之前这里是永远不触发）",
    len(_r) == 1 and _r[0].get("ok") is True, _r)
chk("C2 payload 里带 tokens/limit（人可以据此写判断）",
    "1234" in (_r[0].get("out") or "") and "4000" in (_r[0].get("out") or ""),
    _r[0].get("out"))

write_hooks({"PreCompact": [{"matcher": "Stop", "command": cmd_py("print(1)")}]})
_r = HK.run("PreCompact", {"event": "PreCompact"}, ROOT)
chk("C3 匹配不上的不发（matcher 仍然是个筛子，不是摆设）", _r == [], _r)

print("D 有 tool 的事件：matcher 还是匹配工具名")
write_hooks({"PostToolUse": [{"matcher": "^edit", "command": cmd_py("print(2)")}]})
_r1 = HK.run("PostToolUse", {"event": "PostToolUse", "tool": "edit_file"}, ROOT)
_r2 = HK.run("PostToolUse", {"event": "PostToolUse", "tool": "read_file"}, ROOT)
chk("D1 edit_file 触发、read_file 不触发（老语义没变）",
    len(_r1) == 1 and _r2 == [], (_r1, _r2))

print("E 两个新事件的调用点在")
_rt = (ROOT / "bin" / "run-task.py").read_text(encoding="utf-8")
_lp = (ROOT / "loop" / "loop.py").read_text(encoding="utf-8")
chk("E1 run-task 里接了 UserPromptSubmit", '_HK2.run("UserPromptSubmit"' in _rt)
chk("E2 人的两个入口都覆盖（--task 与 --say）",
    'a.say or "").strip() or (task or ""' in _rt, "只接了一个入口")
_cm = (ROOT / 'loop' / 'context_manager.py').read_text(encoding='utf-8')
chk("E3 provider 实际限额触达后，整理候选之前接 PreCompact",
    "hooks.run('PreCompact'" in _cm
    and _cm.index("hooks.run('PreCompact'") < _cm.index('compacted, handoff = candidate('),
    "顺序反了（压完再跑，看到的已经是少了东西的版本）")

print("F 失败与超时都不抛")
write_hooks({"UserPromptSubmit": [
    {"command": '"%s" -c "import sys;sys.exit(3)"' % PY},
]})
_r = HK.run("UserPromptSubmit", {"event": "UserPromptSubmit", "prompt": "x"}, ROOT)
chk("F1 非零退出只标 ok=False，不抛", len(_r) == 1 and _r[0].get("ok") is False, _r)
write_hooks({"UserPromptSubmit": [
    {"command": '"%s" -c "import time;time.sleep(5)"' % PY},
]})
_t0 = time.time()
_r = HK.run("UserPromptSubmit", {"event": "UserPromptSubmit", "prompt": "x"}, ROOT, timeout=0.5)
chk("F2 超时被截断并标出来（不会把整轮任务拖死）",
    len(_r) == 1 and _r[0].get("timeout") is True and (time.time() - _t0) < 4,
    (_r, round(time.time() - _t0, 1)))

print("G 配错的 json 不让整轮跑不起来")
(_TMP / "hooks.json").write_text("{ 这不是 json", encoding="utf-8")
HK._CACHE.clear()
chk("G1 读坏了返回空、不抛", HK.load(ROOT).get("UserPromptSubmit") in (None, []))

import shutil
shutil.rmtree(str(_TMP), ignore_errors=True)
print()
print(("全部通过（%d 条）" % _n) if ok else "✗ 有没过的（%d 条）" % _n)
sys.exit(0 if ok else 1)
