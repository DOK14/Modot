# -*- coding: utf-8 -*-
"""一次性探针：子 agent 的「类型」这层，到底有没有真的约束住能力。

只读代码看不出"plan 拿到的是不是真的只有三样工具" —— 要跑。
"""
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loop import agents as AG          # noqa: E402
from loop import subagent as SUB       # noqa: E402
from loop.provider import Reply        # noqa: E402

W = Path(tempfile.mkdtemp(prefix="ag-"))
ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % detail))
    ok = ok and bool(cond)


# ── 1. 自定义类型能被发现 ──
d = W / ".harness" / "agents"
d.mkdir(parents=True)
(d / "reader.md").write_text(
    "---\nname: reader\ndescription: 只读一个文件并复述\ntools: read_file\n---\n"
    "你只读文件，不干别的。\n", encoding="utf-8")
names = [a["name"] for a in AG.scan(W)]
chk("自定义 .harness/agents/*.md 被扫到", "reader" in names, names)
chk("自定义类型只拿到指定的工具",
    [a for a in AG.scan(W) if a["name"] == "reader"][0]["tools"] == ["read_file"])

# ── 2. 想给子 agent 写权限 ⇒ 加载就失败（不许悄悄剔掉）──
(d / "bad.md").write_text(
    "---\nname: bad\ndescription: 想写文件\ntools: read_file, write_file\n---\n"
    "x\n", encoding="utf-8")
try:
    AG.scan(W)
    chk("定义了 write_file ⇒ 加载失败", False, "居然加载成功了")
except AG.AgentError as e:
    chk("定义了 write_file ⇒ 加载失败", "write_file" in str(e), str(e))
(d / "bad.md").unlink()

# ── 3. 类型真的决定能力 ──
class Spy:
    """假 provider：记下每次拿到哪些工具，然后给一句话收尾。"""
    name = "spy"
    label = "spy-1"
    supports_stream = False
    profile = "HARNESS"
    model = "main-model"

    def __init__(self):
        self.seen = []

    def chat(self, messages, tools, should_stop=None):
        self.seen.append([t.get("name") for t in tools])
        return Reply(text="查完了")


for kind, must_not in (("plan", "run_check"), ("explorer", "run_check")):
    p = Spy()
    r = SUB.run("看看这个文件", p, W, kind=kind)
    got = p.seen[0] if p.seen else []
    chk("%s 类型拿不到 %s" % (kind, must_not), must_not not in got, got)
    chk("%s 跑完有结论" % kind, bool(r.get("text")), r)

p = Spy()
SUB.run("跑一遍验收", p, W, kind="verifier")
got = p.seen[0] if p.seen else []
chk("verifier 拿得到 run_check", "run_check" in got, got)

# ── 4. 未知类型不抛异常，把可选的说出来 ──
r = SUB.run("x", Spy(), W, kind="nope")
chk("未知类型 ⇒ ok=False 且列出可选", (not r["ok"]) and "general" in r["why"], r.get("why"))

# ── 5. 类型指定 model 时换模型（同一把 key，只换 model 名）──
(d / "cheap.md").write_text(
    "---\nname: cheap\ndescription: 用便宜模型\ntools: read_file\nmodel: glm-4-flash\n---\n"
    "x\n", encoding="utf-8")
spec = AG.load("cheap", W)
got_prov = AG.provider_for(spec, Spy())
chk("指定 model ⇒ 换了 provider，模型名对",
    got_prov is not None and str(getattr(got_prov, "model", "")) == "glm-4-flash",
    getattr(got_prov, "model", None))

# ── 6. 子 agent 也要拿到本项目的规矩（习惯 + 规则）──
# 理由是"只约束说话的那一半没有意义"：worker 会改文件，看不到「改之前先读」
# 那条习惯就等于没写；verifier 会跑命令，不知道「门禁不是沙箱」就会把被拒当环境坏了。
_sp = AG.system_prompt({"name": "plan", "desc": "只出方案", "tools": [],
                        "spawn": [], "write": False, "memory": "", "body": ""})
chk("F1 规矩段进了系统提示（有那句「和你被门禁拒绝时撞上的是同一批」）",
    "这个项目的规矩" in _sp and "同一批" in _sp, _sp[:60])
chk("F2 习惯区（跨项目）在，且层级降过一级（`## 习惯` → `### 组` → `#### 叶子`）",
    "## 习惯（跨项目" in _sp and "\n### " in _sp and "\n#### " in _sp,
    [l for l in _sp.splitlines() if l.startswith("##")][:6])
chk("F3 项目规则也在（不是只给习惯）", "## L3.守卫与判据" in _sp,
    [l for l in _sp.splitlines() if l.startswith("## L")])

# 记忆库找不到 ≠ 这个项目没有规矩：前者是故障，后者是常态，两者不能长得一样
from loop import charter as _CH          # noqa: E402
_old_root = _CH.ROOT
_CH.ROOT = W / "nope"
try:
    _sp2 = AG.system_prompt({"name": "plan", "desc": "x", "tools": [],
                             "spawn": [], "write": False, "memory": "", "body": ""})
finally:
    _CH.ROOT = _old_root
chk("F4 记忆库找不到时**说一句**（不能静默当「没有规矩」）",
    "记忆库没找到" in _sp2, _sp2[:80])

shutil.rmtree(W, ignore_errors=True)
print("\n结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
