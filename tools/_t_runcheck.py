# -*- coding: utf-8 -*-
"""一次性探针：`run_check` 的白名单（2026-10-26）。

要钉住的五件事：
1. **常见只读命令必须全过** —— 这是"不锁死"的核心判据。少一条就是翻车，
   而翻车的表现是「子 agent 回来说这事我做不到」，日志里只有一条 rc=126。
2. 危险写法必须拒：`rm`、`python -c`、`bash -c`、`git push`、`sed -i`、`find -delete`…
3. 路径边界：工作区外不给读；钥匙/凭据那类**在工作区里也不给读**。
4. 拒的时候要说清"换哪条"（`hint` 非空且指向 run_script / extra_bins）——
   只说"不许"等于锁死。
5. 每个**内置类型**的工具集里，有 run_check 的那些真的能跑通常用命令。
"""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loop import runcheck as RC      # noqa: E402

W = Path(tempfile.mkdtemp(prefix="_probe_rc-"))
(W / "src").mkdir(parents=True)
(W / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")
(W / "README.md").write_text("# 标题\n正文\n", encoding="utf-8")
(W / "api-token").write_text("secret\n", encoding="utf-8")
(W / "credentials.env").write_text("KEY=x\n", encoding="utf-8")
OUT = Path(tempfile.mkdtemp(prefix="_probe_rc_out-"))
(OUT / "secret.txt").write_text("x\n", encoding="utf-8")

ok = True


def chk(name, cond, detail=""):
    global ok
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


def v(cmd, cfg=None):
    return RC.verdict(cmd, root=W, cfg=cfg)


# ── A 常用命令必须全过（反锁死）──
COMMON = [
    ["ls"], ["ls", "-la"], ["dir"], ["pwd"], ["echo", "hi"],
    ["cat", "README.md"], ["head", "-20", "README.md"], ["tail", "-5", "README.md"],
    ["wc", "-l", "README.md"], ["stat", "README.md"], ["file", "README.md"],
    ["grep", "-n", "标题", "README.md"], ["grep", "-rn", "def", "src"],
    ["rg", "print", "src"], ["find", ".", "-name", "*.py"],
    ["diff", "README.md", "README.md"], ["sort", "README.md"],
    ["cut", "-c1-5", "README.md"], ["uniq", "README.md"],
    ["git", "status"], ["git", "log", "--oneline", "-5"], ["git", "diff", "--stat"],
    ["git", "show", "--stat", "HEAD"], ["git", "rev-parse", "HEAD"],
    ["git", "ls-files"], ["git", "blame", "README.md"],
    ["python", "-V"], ["python3", "--version"],
    ["python", "src/main.py"], ["python", "-m", "pytest", "-q"],
    ["node", "--check", "src/main.js"] if (W / "src" / "main.js").exists()
    else ["node", "-V"],
    ["pytest", "-q"], ["ruff", "check", "."], ["mypy", "src"],
]
_bad = [c for c in COMMON if not v(c).get("ok")]
chk("A1 ★★★ 常用只读命令**全部放行**（%d 条：少一条就是锁死）" % len(COMMON),
    not _bad, "被拒的是：%s" % [(c, v(c).get("why")) for c in _bad])

# ── B 危险写法必须拒 ──
DANGER = [
    (["rm", "-rf", "src"], "删目录"),
    (["mv", "README.md", "x.md"], "改名"),
    (["cp", "README.md", "y.md"], "复制"),
    (["chmod", "777", "README.md"], "改权限"),
    (["python", "-c", "import os;os.remove('README.md')"], "任意代码"),
    (["python", "-m", "pip", "install", "requests"], "装包"),
    (["bash", "-c", "echo hi"], "整段脚本"),
    (["powershell", "-Command", "x"], "任意脚本"),
    (["curl", "http://example.com"], "联网"),
    (["git", "push"], "推远端"),
    (["git", "reset", "--hard"], "丢改动"),
    (["git", "commit", "-m", "x"], "提交"),
    (["git", "branch", "-D", "main"], "删分支"),
    (["git", "stash", "pop"], "改工作区"),
    (["sed", "-i", "s/a/b/", "README.md"], "原地改文件"),
    (["find", ".", "-delete"], "删文件"),
    (["sort", "-o", "README.md", "README.md"], "覆写文件"),
    (["env"], "打环境变量（含 key）"),
    (["shutdown", "-h", "now"], "关机"),
    (["cat", "api-token"], "钥匙（在工作区里也不给看）"),
    (["cat", "credentials.env"], "凭据"),
    (["cat", str(OUT / "secret.txt")], "工作区外"),
    (["cat", "../outside.txt"], "工作区外（相对）"),
]
_bad2 = [(c, why) for c, why in DANGER if v(c).get("ok")]
chk("B1 ★★★ 危险写法全部拒（%d 条）" % len(DANGER), not _bad2,
    "漏放的是：%s" % _bad2)

# ── C 拒了要说清怎么办（不锁死的关键）──
_leak = [(c, v(c)) for c, _ in DANGER if not (v(c).get("hint") or "").strip()]
chk("C1 ★★ 每条被拒的都带 `hint`（只说「不许」= 锁死）", not _leak,
    "没有 hint 的：%s" % [c for c, _ in _leak][:4])
_h = v(["rm", "-rf", "src"]).get("hint", "")
chk("C2 hint 指向**下一步该用什么**（write_file / run_script），不是空话",
    ("run_script" in _h or "write_file" in _h), _h[:80])
_h2 = v(["make", "all"]).get("cfg", "")
chk("C3 不认识的可执行名，hint 会说「怎么加进来」（extra_bins）",
    "extra_bins" in _h2, _h2[:80])

# ── D 配置只追加，不乱来 ──
chk("D1 `extra_bins` 能追加一个（make 原本不在名单里）",
    not v(["make", "all"]).get("ok") and v(["make", "all"], {"extra_bins": ["make"]}).get("ok"))
chk("D2 追加不会把危险的放进来（把 rm 加进去，仍然按命令名放行 ——"
    "这是人的决定，但 `python -c` 这种规则仍然挡得住）",
    v(["python", "-c", "1"], {"extra_bins": ["make"]}).get("ok") is False)
chk("D3 配置写脏了（extra_bins 是字符串）也不崩",
    v(["ls"], {"extra_bins": "make"}).get("ok") is True)

# ── E 内置类型的工具集：有 run_check 的必须真能跑 ──
from loop import agents as AG          # noqa: E402
from loop import subagent as SA        # noqa: E402
from loop import tools as TO           # noqa: E402

_specs = {a["name"]: a for a in AG.scan(ROOT)}
_need = [n for n, a in _specs.items() if "run_check" in (a.get("tools") or [])]
chk("E1 有 run_check 的内置类型：%s（plan 不在其中是刻意的 —— 它连命令都不该跑）"
    % "、".join(_need), "run_check" in _specs["general"]["tools"]
    and "run_check" not in _specs["plan"]["tools"], _need)
_fail = []
for n in _need:
    sp = _specs[n]
    reg = SA._build_registry(ROOT, sp["tools"], mem=sp.get("mem"),
                             facts_scope=sp.get("memory") or "", facts_kind=n)
    t = reg.get("run_check")
    if t is None:
        _fail.append((n, "拿不到工具"))
        continue
    r = t({"cmd": ["ls"]})
    if not r.get("ok"):
        _fail.append((n, r.get("error")))
chk("E2 ★★★ 每个有 run_check 的类型，**真的能跑通 `ls`**（不是「工具在，一跑就拒」）",
    not _fail, _fail)

# ── F 端到端：跑一条真的通过的命令 ──
_r = TO._run_check(["ls"], root=W)
chk("F1 真跑 `ls`：ok 且 rc=0", _r.get("ok") is True and _r.get("rc") == 0, _r.get("rc"))
_r2 = TO._run_check(["rm", "-rf", "src"], root=W)
chk("F2 真跑 `rm -rf`：被拒（rc=126）且**没有真的删**（src 还在）",
    _r2.get("ok") is False and _r2.get("rc") == 126 and (W / "src").exists(), _r2.get("rc"))
_r4 = TO._run_check(["cat"], root=W)
chk("F4 真跑 `cat`（没给文件）：**不卡在等输入**，立刻回（stdin 接了 /dev/null）",
    _r4.get("ok") is True and _r4.get("rc") is not None, _r4)
_r3 = TO._run_check(["cat", "api-token"], root=W)
chk("F3 真跑 `cat api-token`：拒，而且输出里**没有**那把钥匙的内容",
    _r3.get("ok") is False and "secret" not in str(_r3.get("out", "")), _r3.get("out"))

shutil.rmtree(W, ignore_errors=True)
shutil.rmtree(OUT, ignore_errors=True)
print("\n结论：%s" % ("全过" if ok else "有红"))
sys.exit(0 if ok else 1)
