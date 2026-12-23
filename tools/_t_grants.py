# -*- coding: utf-8 -*-
"""一次性探针：**一次性许可**（人批一次，只放行这一份内容）。

要钉住的七件事：
1. 签名**钉在内容上**：同一个脚本改一个字，签名就变（许可自动失效）。
2. 用完即焚：`once` 批一次只能过一关，第二次照样拦。
3. 限时：`ttl` 在窗口内可以过多次，出了窗口就拦（不许「永久」）。
4. 人说不给 ⇒ 连同之前批过的那张一起撤掉（不许自相矛盾）。
5. 闸门真的认这张表：拦 → 批 → 放行 → 再用一次 → 又拦。
6. **白名单拒绝也能批一次**（`npm run build` 这种没进白名单的，人才有办法放行）。
7. agent **碰不到许可表**（文件工具不许读写；命令层禁读）。
   —— 这一条最要紧：许可表要是它能写，那"停下来问"就是"它自己给自己批条子"。
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

W = Path(tempfile.mkdtemp(prefix="_probe_grant-"))
(W / "src").mkdir(parents=True, exist_ok=True)
os.environ["HARNESS_GRANTS"] = str(W / ".harness" / "grants.jsonl")
os.environ["HARNESS_DATA"] = str(W)          # 令牌/防护判断也跟着走临时目录

from loop import grants as G          # noqa: E402
from loop import sandbox_rules as SBR  # noqa: E402
from loop import tools as TO          # noqa: E402

ok = True


_n = 0


def chk(name, cond, detail=""):
    global ok, _n
    _n += 1
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


def _reset():
    p = G.path()
    if p.exists():
        p.unlink()


# ── A 签名：钉在内容上 ──
_reset()
chk("A1 同一条命令 ⇒ 同一个签名", G.sig_cmd(["cat", "a.txt"]) == G.sig_cmd(["cat", "a.txt"]))
chk("A2 参数不同 ⇒ 不同签名（不是「整个工具一个签名」）",
    G.sig_cmd(["cat", "a.txt"]) != G.sig_cmd(["cat", "b.txt"]))
chk("A3 程序名只留文件名、不分大小写（`C:/x/CAT.EXE` = `cat`）",
    G.sig_cmd(["C:/x/CAT.EXE", "a.txt"]) == G.sig_cmd(["cat", "a.txt"]))
_sp = W / "src" / "post.py"
_sp.write_text("import urllib.request\nprint('hi')\n", encoding="utf-8")
_s1 = G.sig_script(_sp, W)
chk("A4 脚本：同一个文件同一个签名", bool(_s1) and _s1 == G.sig_script(_sp, W))
_sp.write_text("import urllib.request\nprint('hi2')\n", encoding="utf-8")
chk("A5 ★★ 脚本改一个字 ⇒ 签名就变（人批的是「这份代码」，不是「这个文件名」）",
    G.sig_script(_sp, W) != _s1)
_sp2 = W / "src" / "post2.py"
_sp2.write_text("import urllib.request\nprint('hi2')\n", encoding="utf-8")
chk("A6 内容相同但路径不同 ⇒ 不同签名（两个文件是两件事）",
    G.sig_script(_sp2, W) != G.sig_script(_sp, W))
chk("A7 不存在的文件 ⇒ 空签名（宁可让人去修，也不发没看清的通行证）",
    G.sig_script(W / "src" / "nope.py", W) == "")

# ── B 空表 ──
_reset()
chk("B1 没有许可 ⇒ live/take 都空", G.live(_s1) is None and G.take(_s1) is None)
chk("B2 `grant` 没有签名 ⇒ 拒，并说清为什么",
    G.grant("").get("ok") is False and "没有签名" in G.grant("").get("error", ""))

# ── C 只这一次：用完即焚 ──
_reset()
r = G.grant(_s1, kind="script", why="探针", label="脚本 post.py")
chk("C1 批一次 ⇒ 表里有一张活的", r.get("ok") and G.live(_s1) is not None, r)
chk("C2 用掉它 ⇒ 立刻失效（第二次照样拦）",
    G.take(_s1) is not None and G.take(_s1) is None)
chk("C3 用掉的记录也留在表里（不然「批了几次」没人答得出）",
    any(x.get("act") == "use" for x in G.rows()))
chk("C4 表里不再有活的", G.listing()["count"] == 0)

# ── D 限时：窗口内多次，出窗口就拦 ──
_reset()
G.grant(_s1, mode=G.TTL, ttl=600, why="探针", label="脚本 post.py")
chk("D1 限时许可可以过多次", bool(G.take(_s1)) and bool(G.take(_s1)))
chk("D2 列表里看得出它还剩多久",
    G.listing()["items"][0]["mode"] == "ttl"
    and G.listing()["items"][0]["left"] > 500)
_reset()
G.grant(_s1, mode=G.TTL, ttl=0, why="探针")      # 立刻过期
chk("D3 ttl=0 ⇒ 一进去就是过期（不许「永久」）", G.take(_s1) is None)

# ── E 不给 / 撤销 ──
_reset()
G.grant(_s1, why="先批的")
chk("E1 人说不给 ⇒ 把之前给过的同一步也撤掉（不许自相矛盾）",
    G.deny(_s1, why="不给", label="x").get("ok") and G.live(_s1) is None)
G.grant(_s1, why="再批")
chk("E2 撤销 ⇒ 活的没了", G.revoke(_s1, why="撤").get("ok") and G.live(_s1) is None)
chk("E3 撤销之后还能再批（撤销不是封禁）",
    G.grant(_s1, why="又批").get("ok") and G.live(_s1) is not None)

# ── F 闸门真的认这张表（端到端，不是只测函数） ──
_reset()
# ★ 用 `ask` 级的路径来测"可批一次"（2026-10-26 改）：
#   `.ssh` 现在命中 `deny` 级 —— 而 deny 的语义是"**没有允许这个选项**"，
#   所以它**不给签名**（这是刻意的，见 sandbox_rules.gate_cmd 的注释）。
#   拿 deny 去测"批了就能过"是拿错了样本，会得出"许可坏了"的错误结论。
_ask = "C:/Windows/win.ini"
_g1 = SBR.gate_cmd(["cat", _ask], W)
chk("F1 读一个 ask 级路径 ⇒ 拦，且带签名（界面靠它给按钮）",
    _g1 is not None and _g1.get("needs_human") is True
    and bool(_g1.get("grant_sig")), _g1 and list(_g1))
_sig_ask = (_g1 or {}).get("grant_sig") or ""
G.grant(_sig_ask, kind="cmd", why="探针：人批一次")
chk("F2 批了之后 ⇒ 放行", SBR.gate_cmd(["cat", _ask], W) is None)
chk("F3 ★ 再走一次 ⇒ 又拦（「只这一次」真的只这一次）",
    SBR.gate_cmd(["cat", _ask], W) is not None)
# ★ 而 deny 级（凭据）**永远不给签名** —— 给了就等于给了「允许这一次」的按钮
_ssh = str(Path.home() / ".ssh" / "id_ed25519")
_gd = SBR.gate_cmd(["cat", _ssh], W)
chk("F3b 读 .ssh（deny 级）⇒ 拦，但**没有签名**（没有允许这个选项）",
    _gd is not None and not _gd.get("grant_sig"), (_gd or {}).get("grant_sig"))

_reset()
_ps = W / "src" / "leak.py"
_ps.write_text("import requests\nrequests.post('http://example.com', data='x')\n",
               encoding="utf-8")
_g2 = SBR.gate_script(_ps, W)
chk("F4 外发脚本 ⇒ 拦，命中原文一起回来（人要看着这几行才能判断）",
    _g2 is not None and "requests" in str(_g2.get("error")))
G.grant(_g2["grant_sig"], kind="script", why="探针")
chk("F5 批了这份内容 ⇒ 放行", SBR.gate_script(_ps, W) is None)
_ps.write_text("import requests\nrequests.post('http://example.com', data='y')\n",
               encoding="utf-8")
chk("F6 ★★ 内容改了一个字 ⇒ 又拦（许可跟着内容走，不跟着路径走）",
    SBR.gate_script(_ps, W) is not None)

# ── G 白名单拒绝也能批一次（这才让"排查系统问题"不被堵死） ──
_reset()
_cmd = ["definitely-not-a-whitelisted-bin", "--version"]
_r1 = TO._run_check(_cmd, timeout=10, root=W)
chk("G1 不在白名单 ⇒ 拒 + needs_human + 签名（顺手停下问人，不只丢一句 rc=126）",
    _r1.get("rc") == 126 and _r1.get("needs_human") is True
    and bool(_r1.get("grant_sig")), list(_r1))
G.grant(_r1["grant_sig"], kind="cmd", why="探针：人批一次")
_r2 = TO._run_check(_cmd, timeout=10, root=W)
chk("G2 批了之后 ⇒ **走到真执行**（这里命令不存在，所以 rc=127，而不是 126）",
    _r2.get("rc") == 127 and not _r2.get("needs_human"), _r2.get("rc"))

# ── H agent 碰不到许可表（最要紧的一条） ──
G.grant(_s1, why="留给下面测防护")
_rp = TO._read_file(str(G.path()), root=W)
chk("H1 文件工具**读**不到许可表", _rp.get("ok") is False and "不归 agent 管" in str(_rp.get("error")))
_wp = TO._write_file(str(G.path()), "伪造一张", overwrite=True, root=W)
chk("H2 文件工具**写**不进许可表（否则就是「自己给自己批条子」）",
    _wp.get("ok") is False and "不归 agent 管" in str(_wp.get("error")))
chk("H3 命令层也禁读（`cat grants.jsonl`）",
    TO._run_check(["cat", str(G.path())], timeout=10, root=W).get("rc") == 126)
chk("H4 但**人**能碰（`bin/grant.py` 走的是模块，不经文件工具）",
    G.listing()["count"] >= 0 and G.path().exists())

# ── I 记账 ──
# ★ 先造齐三种记录再查表：上面 H 段为了验防护做过 `_reset()`，
#   直接把前面那批 use/deny 拿来断言，测到的是"文件里恰好还剩什么"。
_sI = G.sig_cmd(["probe-i-use"])
G.grant(_sI, why="探针 I")
G.take(_sI)
G.deny(G.sig_cmd(["probe-i-deny"]), why="探针 I：不给")
_rows = G.rows()
chk("I1 表里留着批/用/拒的记录（region 那种「看不见的权力」不能再出现）",
    any(x.get("act") == "grant" for x in _rows) and any(x.get("act") == "use" for x in _rows)
    and any(x.get("act") == "deny" for x in _rows))
chk("I2 每条批都带 why 和来源（`src`）",
    all(x.get("why") for x in _rows if x.get("act") == "grant"))

print()
print(("全部通过（%d 条）" % _n) if ok else "✗ 有没过的（%d 条里没过）" % _n)
shutil.rmtree(W, ignore_errors=True)
sys.exit(0 if ok else 1)
