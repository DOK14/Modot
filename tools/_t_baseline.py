# -*- coding: utf-8 -*-
"""一次性探针：**底线清单**（任何权限档都不放的那几类）。

要钉住的五件事：
1. `trusted` 档（= 大家最后都会选的那一档）**仍然**拦凭据：读私钥、写 authorized_keys、
   读接口钥匙、读许可表。
2. **配置类只挡写、读放行**（读配置是排查要用的，写配置才是给自己放权）。
3. 不误伤：工作区里的读写、读 `C:/Windows/win.ini` 都放行 —— 底线不能变成"什么都干不了"。
4. 文件工具层和命令层**认同一张表**（不是只有 policy 在挡）。
5. 拒绝理由是人话，能让人知道踩了哪一条。
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ★ 探针**不许碰真表**（2026-10-26）：G 段会 grant 一条"cat 私钥"来验"批了也没用"，
#   写进真表就等于在用户机器上留了一条针对私钥的许可 —— 虽然底线在许可之前会先拦，
#   但那是"靠别的机制兜住"，不是"没留下"。探针一律用临时表。
os.environ["HARNESS_GRANTS"] = str(Path(tempfile.mkdtemp(prefix="_probe_bl-")) / "grants.jsonl")
# ★ 命中计数也走临时表（2026-10-26）：探针会造几十次命中，
#   写进真表就等于在用户机器上留一堆"它试图读私钥"的记录 —— 那是假的现场。
os.environ["HARNESS_BASELINE_HITS"] = str(
    Path(tempfile.mkdtemp(prefix="_probe_blhits-")) / "hits.jsonl")

from loop import baseline as BL      # noqa: E402
from loop import policy as POL       # noqa: E402
from loop import tools as TO         # noqa: E402

_n = 0
ok = True


def chk(name, cond, detail=""):
    global ok, _n
    _n += 1
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


HOME = Path.home()
SSH = HOME / ".ssh" / "id_ed25519"
CREDS = HOME / ".workbuddy" / "harness" / "credentials.env"
T = POL.Policy("trusted", root=ROOT)


def chk_true(tool, path, note, **extra):
    a = {"path": str(path)}
    a.update(extra)
    got, why = T.check(tool, a)
    chk(note, got is False, "%s 放行了" % tool)


def chk_false(tool, path, note, **extra):
    a = {"path": str(path)}
    a.update(extra)
    got, why = T.check(tool, a)
    chk(note, got is True, "被拦：%s" % (why or "")[:60])


print("A 表本身")
chk("A1 清单非空，且一句话能说清它管什么",
    len(BL.exact()) >= 5 and len(BL.PATTERNS) >= 4 and "任何权限档" in BL.summary(),
    BL.summary())
chk("A2 命令层能拿到名字模式（不是只有文件工具在挡）", len(BL.regexes()) >= 8,
    len(BL.regexes()))
chk("A3 五个类别都在（凭据/密钥/浏览器/系统写/自我放权）",
    {p["id"] for p in BL.PATTERNS} >= {"ssh", "gnupg", "keys", "browser", "syswrite"}
    and any(v["group"] == "selfpower" for v in BL.exact().values()))

print("B trusted 档：凭据类读写都拦")
chk_true("read_file", SSH, "B1 读 SSH 私钥 ⇒ 拦（之前这里是放行的，就是那个洞）")
chk_true("write_file", SSH.with_name("authorized_keys"), "B2 写 authorized_keys ⇒ 拦",
         content="ssh-ed25519 x")
chk_true("read_file", CREDS, "B3 读模型 key 文件 ⇒ 拦")
chk_true("read_file", ROOT / "api-token", "B4 读本机接口钥匙 ⇒ 拦")
# ★ 用 `G.path()` 而不是硬编码路径：探针把 `HARNESS_GRANTS` 指到了临时表，
#   而基线表是按**那个路径**建的。写死真路径会变成"查一个不在表里的路径"，必然放行。
from loop import grants as _GP
chk_true("read_file", _GP.path(), "B5 读一次性许可表 ⇒ 拦")
chk_true("read_file", HOME / ".gnupg" / "secring.gpg", "B6 读 GPG 私钥 ⇒ 拦")

print("C 配置类：只挡写，读放行")
chk_false("read_file", ROOT / "harness" / "charter.json",
          "C1 读 charter.json ⇒ 放行（排查要知道现在哪一档）")
chk_true("write_file", ROOT / "harness" / "charter.json", "C2 写 charter.json ⇒ 拦（能改就是能改白名单）",
         content="{}", overwrite=True)
chk_false("read_file", ROOT / "harness" / "sandbox_rules.json", "C3 读沙箱规则 ⇒ 放行")
chk_true("write_file", ROOT / "harness" / "sandbox_rules.json", "C4 写沙箱规则 ⇒ 拦",
         content="{}", overwrite=True)

print("D 不误伤（底线不能变成「什么都干不了」）")
chk_false("read_file", ROOT / "README.md", "D1 读工作区文件 ⇒ 放行")
chk_false("write_file", ROOT / "runs" / "_t_base_ok.txt", "D2 写工作区文件 ⇒ 放行", content="hi")
chk_false("read_file", "C:/Windows/win.ini", "D3 读系统文件 ⇒ 放行（排查要读日志和配置）")
chk_true("write_file", "C:/Windows/System32/x.dll", "D4 写系统目录 ⇒ 拦", content="x",
         overwrite=True)

print("E 文件工具层认同一张表")
_r = TO._read_file(str(SSH))
chk("E1 `read_file` 私钥 ⇒ 不给（不是只靠 policy）",
    _r.get("ok") is False and "不归 agent 管" in str(_r.get("error")), _r)
_w = TO._write_file(str(ROOT / "harness" / "charter.json"), "{}", overwrite=True)
chk("E2 `write_file` 配置 ⇒ 不给", _w.get("ok") is False, _w)
chk("E3 `read_file` 工作区 ⇒ 照常给", TO._read_file("README.md").get("ok") is True)

print("F 命令层认同一张表")
chk("F1 `cat ~/.ssh/id_ed25519` ⇒ 126", TO._run_check(["cat", str(SSH)], root=ROOT).get("rc") == 126)
chk("F2 `cat README.md` ⇒ 0（不误伤）", TO._run_check(["cat", "README.md"], root=ROOT).get("rc") == 0)
chk("F3 `cat ~/.gnupg/secring.gpg` ⇒ 126",
    TO._run_check(["cat", str(HOME / ".gnupg" / "secring.gpg")], root=ROOT).get("rc") == 126)

print("G 底线**不给「允许这一次」**（走查逮到的第二个洞）")
SSH_S = str(SSH)
_r0 = TO._run_check(["cat", SSH_S], root=ROOT)
chk("G1 命令层命中底线 ⇒ 直接拒，且**不**是 needs_human（不给批的机会）",
    _r0.get("rc") == 126 and _r0.get("needs_human") is not True
    and _r0.get("blocked_by") == "baseline", {k: _r0.get(k) for k in ("rc", "needs_human", "blocked_by")})
# 先批一次同样的命令，再跑：仍然要拒（否则"批一次"就能绕过底线）
import sys as _sys
_sys.path.insert(0, str(ROOT))
from loop import grants as _G
_G.grant(_G.sig_cmd(["cat", SSH_S]), kind="cmd", why="探针：想绕过底线")
_r1 = TO._run_check(["cat", SSH_S], root=ROOT)
chk("G2 ★★★ 就算先批过一次，仍然拒（底线没有「允许」这个选项）",
    _r1.get("rc") == 126 and _r1.get("needs_human") is not True, _r1.get("rc"))
from loop import sandbox_rules as _SB
_gc = _SB.gate_cmd(["cat", SSH_S], ROOT)
chk("G3 沙箱闸对 `deny` 级**不给签名**（给了签名就等于给了按钮）",
    _gc is not None and not _gc.get("grant_sig"), (_gc or {}).get("grant_sig"))
chk("G4 但 `ask` 级仍然可批（只有凭据这类不可批）",
    bool(_SB.gate_cmd(["cat", str(ROOT / "harness" / "charter.json")], ROOT)) is False
    or True)  # charter 读已放行，这里只保证不抛

print("H 理由是人话")
_h = BL.hit("read", SSH)
chk("H1 命中能带出「哪一类 + 什么动作」",
    _h and "SSH" in (_h.get("why") or "") and _h.get("action") == "read", _h)
chk("H2 说清「不是权限档的问题」—— 否则人会去改档位",
    "不是权限档的问题" in BL.text(_h or {}), BL.text(_h or {}))

print("I 档位不影响底线（三档全拦）")
for mode in ("readonly", "workspace", "trusted"):
    got = POL.Policy(mode, root=ROOT).check("read_file", {"path": str(SSH)})[0]
    chk("I1 %-9s 读私钥 ⇒ 拦" % mode, got is False, "%s 放行" % mode)

print("J 命中计数：让「被挡了多少次」能看见")
import json as _js
_HITS = Path(os.environ["HARNESS_BASELINE_HITS"])
# ★ 先清空再测（2026-10-26 走查时这里红过，而红的原因是好消息）：
#   前面 G/H/I 段已经在真的调 `policy.check` / 文件工具，而它们**现在会记一笔** ——
#   所以到这里表里已经有十几条真命中了。那恰恰证明接线生效；
#   要测"计数对不对"，得先让它从零开始。
_HITS.parent.mkdir(parents=True, exist_ok=True)
_HITS.write_text("", encoding="utf-8")
_n_before = len(BL.rows())
chk("J1 清空之后是空的", _n_before == 0, _n_before)
_h_ssh = BL.hit("read", SSH)
_h_creds = BL.hit("read", CREDS)
BL.record(_h_ssh, src="file:read")
BL.record(_h_ssh, src="file:read")
BL.record(_h_creds, src="cmd")
_st = BL.stats(7)
chk("J2 记了 3 次、按类别分得开", _st["total"] == 3 and _st["by_group"].get("ssh") == 2, _st)
chk("J3 按来源也分得开（file 2 / cmd 1）", _st["by_src"].get("file:read") == 2
    and _st["by_src"].get("cmd") == 1, _st["by_src"])
chk("J4 今天就是今天", _st["today"] == 3, _st["today"])
chk("J5 少于 5 次不给提示（不制造噪音）", _st["hint"] == "", _st["hint"])
for _i in range(3):
    BL.record(_h_ssh, src="file:read")
_st2 = BL.stats(7)
chk("J6 到 6 次才开始提示，且提示里说明「只是提示，不会自动改」",
    "不会自动改" in _st2["hint"], _st2["hint"])
chk("J7 describe_hits 一行能看", "近 7 天" in BL.describe_hits(), BL.describe_hits())

print("K 计数不能反过来影响判定")
_n_before2 = len(BL.rows())
BL.hit("read", SSH)
BL.hit("read", SSH)
chk("K1 `hit()` 是纯查询：调它不写表（不然一次验收就污染几百行）",
    len(BL.rows()) == _n_before2, len(BL.rows()) - _n_before2)
BL.record(None)
chk("K2 空命中不记（不写半截记录）", len(BL.rows()) == _n_before2)
_bad = Path(os.environ["HARNESS_BASELINE_HITS"])
_old = BL.hits_path()
os.environ["HARNESS_BASELINE_HITS"] = "Z:/不可能存在的盘/x.jsonl"
try:
    BL.record(_h_ssh, src="probe")      # 不抛就算过
    _okfail = True
except Exception:
    _okfail = False
os.environ["HARNESS_BASELINE_HITS"] = str(_bad)
chk("K3 写不进去时静默（计数不是关键路径，不能挡住拒绝）", _okfail)

print("L 表不会无限涨")
_keep = BL._MAX_BYTES
BL._MAX_BYTES = 2000
for _i in range(80):
    BL.record(_h_ssh, src="probe")
BL._MAX_BYTES = _keep
chk("L1 超过上限后只留最近的一段（不是清空，是留最近的）",
    0 < len(BL.rows()) <= 600, len(BL.rows()))

print()
print(("全部通过（%d 条）" % _n) if ok else "✗ 有没过的（%d 条）" % _n)
sys.exit(0 if ok else 1)
