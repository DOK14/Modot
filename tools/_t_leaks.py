#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_t_leaks.py —— 内容检测探针

验的不是"能不能认出 sk- 开头"，而是三件会咬人的事：

  A **认得出**：私钥整段 / sk- / AWS / GitHub / 配置里的密钥
  B **不误报**：会话 id、sha、哈希、`if x.startswith("sk-")` 这种代码——
    误报多了人会把这个功能关掉，关掉之后连真的也挡不住
  C **遮得住、也防得住写回**：读文件/命令输出的值被换掉；
    而被遮过的内容**不许写回文件**（那会把文件写坏，而且坏得很安静）
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("HARNESS_DATA", str(ROOT))
for _k in ("HARNESS_GRANTS", "HARNESS_BASELINE_HITS"):
    os.environ.pop(_k, None)

from loop import leaks as L      # noqa: E402
from loop import tools as T      # noqa: E402

_n = 0
_bad = 0


def chk(name, cond, detail=""):
    global _n, _bad
    _n += 1
    if not cond:
        _bad += 1
        print("  ✗ %s" % name)
        print("      %s" % str(detail)[:400])
    else:
        print("  ✓ %s" % name)
    return bool(cond)


_TMP = Path(tempfile.mkdtemp(prefix="_probe_leaks-"))

# ★ 这几个假 key **必须拼出来，不能写成字面量**（2026-10-26 验收逮到）：
#   仓库自带一条判据「没有明文 key 入库」扫的是 `sk-[A-Za-z0-9]{20,}`，
#   它把本文件里的 `sk-probeLEAK...` 判成了真 key —— 那条判据是对的，
#   错的是我图省事写了字面量。拆开拼，源码里就没有 key 的形状。
SK = "sk-" + "probe" + "LEAK" + "0123456789" + "abcdef"
GH = "ghp" + "_" + "abcdefghij" + "0123456789" + "abcdefghij" + "0123"
AWS = "AKIA" + "IOSFODNN7EXAMPLE"
PRIV = ("-----BEGIN OPENSSH PRIVATE KEY-----\n"
        "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ\n"
        "-----END OPENSSH PRIVATE KEY-----")

print("A 认得出")
for label, txt in (("私钥整段", PRIV), ("sk-", "k=" + SK), ("AWS", AWS),
                   ("GitHub", GH), ("配置里的密钥", 'api_key: "%s"' % ("a1b2c3d4e5f6a7b8" * 2))):
    hits = L.scan(txt)
    chk("A %s ⇒ 认出来" % label, len(hits) >= 1, hits)
chk("A 私钥只算一处（不是每一行一处）", len(L.scan(PRIV)) == 1, L.scan(PRIV))
chk("A 多处能数清（2 处）", len(L.scan("%s 和 %s" % (SK, GH))) == 2,
    L.scan("%s 和 %s" % (SK, GH)))

print("B 不误报")
for label, txt in (
    ("会话 id", "runs/app-20261025-233002 里的事"),
    ("sha 哈希", "sha 是 deadbeef0badc0de1234567890abcdef01234567"),
    ("代码里的字面量", 'if x.startswith("sk-"): pass'),
    ("占位符", 'api_key: "your_key_here_16chars"'),
    ("全 x 掩码", "secret: xxxxxxxxxxxxxxxxxxxx"),
    ("一句话", "这一轮我们把内容检测接上了，不是靠猜"),
):
    chk("B %s ⇒ 不动" % label, L.scan(txt) == [], L.scan(txt))

print("C 遮得住")
_s, _h = L.redact("key=" + SK)
chk("C1 值被换掉", SK not in _s and "«凭据已遮" in _s, _s)
chk("C2 名字留着（`API_KEY=` 还能看懂）",
    "«凭据已遮" in L.redact("HARNESS_API_KEY=" + SK)[0]
    and "HARNESS_API_KEY=" in L.redact("HARNESS_API_KEY=" + SK)[0],
    L.redact("HARNESS_API_KEY=" + SK)[0])
_s2, _h2 = L.redact('api_key: "%s"' % ("a1b2c3d4e5f6a7b8" * 2))
chk("C3 配置里的密钥只遮值，键名和引号都留着",
    "api_key:" in _s2 and "«凭据已遮" in _s2, _s2)
chk("C4 行号对得上", L.redact("a\nb\nkey=" + SK)[1][0]["line"] == 3,
    L.redact("a\nb\nkey=" + SK)[1])
chk("C5 has_mask 认得出自己的标记", L.has_mask(_s) and not L.has_mask("干净的"))
chk("C5b has_secret 判的是「有密钥」不是「有遮罩」"
    "（这两个意思共用一个名字，已经害得备份漏出去过一次）",
    L.has_secret(SK) and not L.has_secret("干净的"), (L.has_secret(SK), L.has_secret("干净的")))
chk("C6 scan 不回原文（结果里没有那个 key）",
    SK not in str(L.scan("key=" + SK)), L.scan("key=" + SK))

print("D 读文件：遮掉，但说清有几处、第几行")
_f = _TMP / "notes.txt"
_f.write_text("第一行普通\nkey = %s\n第三行\napi_key: \"%s\"\n" % (SK, "b" * 20),
              encoding="utf-8")
_r = T._read_file(str(_f), ledger={}, root=str(_TMP))
chk("D1 读得到（不是拒）", _r.get("ok") is True, _r)
chk("D2 内容里没有真 key", SK not in (_r.get("content") or ""), _r.get("content"))
chk("D3 带 leaks 字段（几处、什么类型、哪几行）",
    (_r.get("leaks") or {}).get("count", 0) >= 2
    and 2 in ((_r.get("leaks") or {}).get("lines") or []), _r.get("leaks"))
chk("D4 note 说清「遮掉的地方不能当 edit 的原文」",
    "不能用来当 edit 的原文" in (_r.get("note") or ""), _r.get("note"))
_plain = _TMP / "plain.txt"
_plain.write_text("普通内容，没有凭据\n", encoding="utf-8")
chk("D5 普通文件不带 leaks 字段（不制造噪音）",
    T._read_file(str(_plain), ledger={}, root=str(_TMP)).get("leaks") is None)

print("E 命令输出：也遮（输出会进模型上下文）")
_rc = T._run_check_inner([sys.executable, "-c",
                          "print(open(%r).read())" % str(_f)], 30)
chk("E1 跑成了", _rc.get("rc") == 0, _rc)
chk("E2 输出里没有真 key", SK not in (_rc.get("out") or ""), _rc.get("out"))
chk("E3 带 leaks 计数", (_rc.get("leaks") or {}).get("count", 0) >= 1, _rc.get("leaks"))

print("F 遮过的内容不许写回（这是这套做法的前提）")
_w = T._write_file(str(_TMP / "new.txt"),
                   "内容里有占位符 «凭据已遮:sk-key» 这样一段",
                   root=str(_TMP))
chk("F1 write_file 拒收带标记的内容", _w.get("ok") is False
    and _w.get("blocked_by") == "leaks", _w)
chk("F2 而且文件没被创建", not (_TMP / "new.txt").exists())
chk("F3 干净内容照常能写",
    T._write_file(str(_TMP / "ok.txt"), "干净内容", root=str(_TMP)).get("ok") is True)

print("G 跨行私钥整段遮掉（不是只遮第一行）")
_pk = _TMP / "id_test"
_pk.write_text("before\n" + PRIV + "\nafter\n", encoding="utf-8")
_s3, _h3 = L.redact(_pk.read_text(encoding="utf-8"))
chk("G1 正文行一起没了", "b3BlbnNzaC1rZXk" not in _s3, _s3)
chk("G2 前后文还在", "before" in _s3 and "after" in _s3, _s3)
chk("G3 只算一处", len(_h3) == 1, _h3)

print("H 一行里两个也能分开遮")
_two = "a=%s b=%s" % (SK, GH)
_s4, _h4 = L.redact(_two)
chk("H1 两个值都没了", SK not in _s4 and GH not in _s4, _s4)
chk("H2 两个都记上了", len(_h4) == 2, _h4)

shutil.rmtree(str(_TMP), ignore_errors=True)

print()
print(("全部通过（%d 条）" % _n) if not _bad else "✗ 有没过的（%d 条）" % _n)
sys.exit(0 if not _bad else 1)
