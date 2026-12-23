# -*- coding: utf-8 -*-
"""一次性探针：配置化到底有没有生效（改一个数字，行为跟着变）。

只读代码看不出"配置读了但没人用" —— 那是最常见的一种假实现。
所以每一项都改配置、跑一遍、看行为变没变：
  A max_depth：0 ⇒ 子 agent 拿不到 task；1 ⇒ 拿得到
  B max_chars：设 50 ⇒ 结论被截断
  C sandbox.only：只拷指定子树
  D 写错配置 ⇒ 用默认值 + 有警告（不静默）
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loop import agents as AG          # noqa: E402
from loop import sandbox as SB         # noqa: E402
from loop import settings as SET       # noqa: E402
from loop import subagent as SUB       # noqa: E402
from loop.provider import Reply        # noqa: E402

W = Path(tempfile.mkdtemp(prefix="cfg-"))
REPO = W / "repo"
(REPO / "loop").mkdir(parents=True)
(REPO / "bin").mkdir()
(REPO / "loop" / "a.py").write_text("x = 1\n", encoding="utf-8")
(REPO / "bin" / "b.py").write_text("y = 2\n", encoding="utf-8")
CFG = W / "cfg.json"
ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % detail))
    ok = ok and bool(cond)


def use_cfg(obj):
    CFG.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    SET.CONFIG = CFG                  # 探针改模块级路径，不动真配置


class Spy:
    """记下这一趟拿到哪些工具，然后给一句结论。"""
    name = "spy"
    label = "spy-1"
    supports_stream = False

    def __init__(self, text="查完了"):
        self.tools = []
        self.text = text

    def chat(self, messages, tools, should_stop=None):
        self.tools = [t.get("name") for t in tools]
        return Reply(text=self.text)


# ── A max_depth ──
use_cfg({"agents": {"max_depth": 0}})
p0 = Spy()
SUB.run("看看 loop", p0, REPO, kind="plan", depth=0)
chk("A1 max_depth=0 ⇒ 子 agent 拿不到 task（默认就是不能）",
    "task" not in p0.tools, p0.tools)

use_cfg({"agents": {"max_depth": 1}})
p1 = Spy()
SUB.run("看看 loop", p1, REPO, kind="plan", depth=0)
# ★ 语义变了（2026-10-26 对齐 Claude 的 `Task(agent_type)`）：派活要**两个条件**，
#   `max_depth` 只是全局安全网，`spawn:`（这个类型能派谁）才是授权。
#   内置 plan 没声明 spawn ⇒ 只开 max_depth 也派不出去。这条判据跟着改，
#   但改的是"期望值"，不是把功能调回去。
chk("A2 max_depth=1 但类型没声明 spawn ⇒ 仍然拿不到 task（两个条件都要满足）",
    "task" not in p1.tools, p1.tools)

(REPO / ".harness" / "agents").mkdir(parents=True, exist_ok=True)
(REPO / ".harness" / "agents" / "lead.md").write_text(
    "---\nname: lead\ndescription: 带队\ntools: read_file\nspawn: explorer\n---\n分工。\n",
    encoding="utf-8")
p1b = Spy()
SUB.run("看看 loop", p1b, REPO, kind="lead", depth=0)
chk("A2b max_depth=1 + 声明了 spawn ⇒ 拿到了 task",
    "task" in p1b.tools, p1b.tools)

p2 = Spy()
SUB.run("看看 loop", p2, REPO, kind="plan", depth=1)
chk("A3 depth=1 的那层仍然拿不到（只能派一层，不是无限）",
    "task" not in p2.tools, p2.tools)

# ── B max_chars ──
use_cfg({"agents": {"max_chars": 50}})
long_txt = "结论：" + "很长的证据" * 40
p3 = Spy(long_txt)
r3 = SUB.run("说长一点", p3, REPO, kind="plan", depth=0)
chk("B max_chars=50 ⇒ 结论被截断（不是写死的 4000）",
    len(r3["text"]) < 90 and "截掉了" in r3["text"], len(r3["text"]))

# ── C sandbox.only ──
use_cfg({"sandbox": {"only": ["loop"]}})
SB.create(REPO, W / "ws")
chk("C only=['loop'] ⇒ 副本里只有 loop/，没有 bin/",
    (W / "ws" / "loop" / "a.py").exists() and not (W / "ws" / "bin").exists(),
    sorted(x.name for x in (W / "ws").iterdir()) if (W / "ws").exists() else "没有副本")
d = SB.diff(REPO, W / "ws")
chk("C2 只拷了 loop/ 时，diff 不会把 bin/ 误报成「删了」",
    d["stat"]["removed"] == 0 and d["stat"]["modified"] == 0, d["stat"])

# ── D 写错的配置 ──
use_cfg({"agents": {"max_turns": "八轮", "max_paralel": 9}})
cg = SET.load()
chk("D 类型写错 ⇒ 用默认值（不是把字符串当数字）",
    cg["agents"]["max_turns"] == SET.DEFAULT_AGENTS["max_turns"],
    cg["agents"]["max_turns"])
chk("D2 拼错的键 ⇒ 明确警告（不静默忽略）",
    any("max_paralel" in w for w in cg["warns"]), cg["warns"])

# ── E 子 agent 指定模型时，还留着父链当备用 ──
class Fake:
    def __init__(self, model, label=""):
        self.model = model
        self.label = label or model
        self.profile = "HARNESS"


from loop.provider import FallbackProvider          # noqa: E402
parent = FallbackProvider([Fake("main-model"), Fake("backup-a")], quiet=True)
spec = {"name": "x", "model": "cheap-model"}
got = AG.provider_for(spec, parent)
chk("E 指定便宜模型 ⇒ 它后面还接着父链的备用（不是单点故障）",
    isinstance(got, FallbackProvider) and len(got.chain) >= 2
    and got.chain[0].model == "cheap-model", getattr(got, "chain", None))

shutil.rmtree(W, ignore_errors=True)
print("\n结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
