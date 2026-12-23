#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_t_index.py —— 代码库索引探针

验的不是"能不能搜到"，而是四件会咬人的事：
  A **找得到**：按词搜、多词是 AND、中文也认
  B **搜不到不该有的**：node_modules / 二进制 / 超大文件不进库；
    **入库前脱敏**（索引是文件的副本，不遮等于把 key 抄进另一个地方）
  C **增量**：改一个文件只重算一个；删了要清掉
  D **不写进项目目录**（索引落在数据根，绝不往别人的仓库里扔一个 .db）

★ 注意本文件的写法：字符串里的换行一律用 `NL`（`chr(10)`）拼，
  不写 `\\n` —— 上一次用 heredoc 写探针时，`\\n` 被传输层换成了 `/n`，
  于是 `ast.parse` 一直报 "invalid syntax"，查了半天才发现不是代码的错。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="_probe_index-"))
os.environ["HARNESS_INDEX_DIR"] = str(_TMP / "idx")
os.environ.setdefault("HARNESS_DATA", str(ROOT))

from loop import index as IX      # noqa: E402

NL = chr(10)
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


def w(p: Path, lines: list[str]):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(NL.join(lines) + NL, encoding="utf-8")


SRC = Path(tempfile.mkdtemp(prefix="_probe_index_src-"))
w(SRC / "a.py", ["def hello():", "    return 1", "", "class Foo:", "    pass"])
w(SRC / "sub" / "b.md", ["# 标题甲", "", "内容里有 黑板报 这个词"])
w(SRC / "sub" / "c.js", ["export function doThing() {", "  return 1", "}"])
w(SRC / "secret.txt", ['api_key: "abcdef0123456789abcdef"'])
w(SRC / "node_modules" / "x.js", ["var shouldNotIndex = 1"])
w(SRC / "big.bin", ["x"] * 10)
(SRC / "node_modules" / "y.js").exists() and None
(SRC / "raw.bin").write_bytes(b"\x00\x01\x02binary")
w(SRC / "huge.txt", ["a" * 100] * 6000)          # > 512KB

print("A 找得到")
_b = IX.build(SRC)
chk("A1 建得起来", _b.get("ok") is True and _b.get("files", 0) >= 4, _b)
chk("A2 用的是 FTS（有就用，没有也能跑）", "fts" in _b, _b)
_r = IX.search("黑板报", root=SRC)
chk("A3 中文也认", any(h["path"] == "sub/b.md" for h in _r["hits"]), _r["hits"])
chk("A4 命中带行号和片段", _r["hits"] and isinstance(_r["hits"][0]["line"], int)
    and _r["hits"][0]["snippet"], _r["hits"][:1])
_r2 = IX.search("def hello", root=SRC)
chk("A5 多个词是 AND（两个都在才算）",
    any(h["path"] == "a.py" for h in _r2["hits"]), _r2["hits"])
_r3 = IX.search("黑板报 不存在的词", root=SRC)
chk("A6 有一个词不匹配就不出（不是 OR）", _r3["hits"] == [], _r3["hits"])
chk("A7 空查询不炸", IX.search("   ", root=SRC).get("ok") is True)
chk("A8 FTS 语法字符不炸（引号/星号/OR）",
    IX.search('a" OR "*', root=SRC).get("ok") is True,
    IX.search('a" OR "*', root=SRC))

print("B 不该进的别进、进了的要遮")
_all = IX.search("shouldNotIndex", root=SRC)
chk("B1 node_modules 不索引", _all["hits"] == [], _all["hits"])
_bin = IX.search("binary", root=SRC)
chk("B2 二进制不进（读不出来就当没有）",
    all("raw.bin" not in h["path"] for h in (_bin["hits"] or [])), _bin["hits"])
_big = IX.search("aaaa", root=SRC)
chk("B3 超大文件跳过", all(not h["path"].endswith("huge.txt") for h in (_big["hits"] or [])),
    _big["hits"][:2])
# ★ 直接翻数据库，不看 search 的返回 —— 返回值里有 `query` 字段会把查询词回显，
#   拿它判"有没有泄漏"等于自己把自己测死（第一次就踩了）。
import sqlite3 as _sq
_c = _sq.connect(IX.db_path(SRC))
_dump = chr(10).join(r[0] or "" for r in _c.execute("SELECT text FROM chunks"))
_c.close()
chk("B4 索引里没有明文 key（入库前遮过）", "abcdef0123456789" not in _dump, _dump[:200])
chk("B5 但「这里有东西被遮了」能搜到（中文子串也认）",
    any(h["path"] == "secret.txt" for h in IX.search("已遮", root=SRC)["hits"]),
    IX.search("已遮", root=SRC)["hits"])

print("C 符号")
_o = IX.outline("a.py", root=SRC)
chk("C1 .py 的函数和类都取到",
    {x["name"] for x in _o["symbols"]} == {"hello", "Foo"}, _o["symbols"])
_m = IX.outline("sub/b.md", root=SRC)
chk("C2 .md 的标题取到", any(x["kind"].startswith("h") for x in _m["symbols"]), _m["symbols"])
_j = IX.outline("sub/c.js", root=SRC)
chk("C3 .js 的函数取到", any(x["name"] == "doThing" for x in _j["symbols"]), _j["symbols"])
_whole = IX.outline(root=SRC)
chk("C4 不给 path 就给「符号最多的文件」", _whole.get("files"), _whole)

print("D 增量")
w(SRC / "a.py", ["def hello():", "    return 2", "", "class Foo:", "    pass",
                 "", "def added_later():", "    pass"])
_b2 = IX.build(SRC)
chk("D1 只重算变过的那一个（不是全量）",
    _b2["changed"] == 1 and _b2["added"] == 0, _b2)
chk("D2 新加的函数马上能搜到",
    any(h["path"] == "a.py" for h in IX.search("added_later", root=SRC)["hits"]),
    IX.search("added_later", root=SRC)["hits"])
chk("D3 没变的文件不会反复重算", IX.build(SRC)["changed"] == 0, IX.build(SRC))
(SRC / "sub" / "b.md").unlink()
_b3 = IX.build(SRC)
chk("D4 删掉的文件从库里清掉", _b3["removed"] == 1, _b3)
chk("D5 删完就搜不到",
    all(h["path"] != "sub/b.md" for h in IX.search("黑板报", root=SRC)["hits"]))

print("E 落点")
_db = Path(IX.db_path(SRC)).resolve()
chk("E1 索引库在临时索引目录里（由 HARNESS_INDEX_DIR 指）",
    str(_db).startswith(str((_TMP / "idx").resolve())), _db)
chk("E2 **没有**在被索引的目录里生成任何 .db",
    not list(SRC.rglob("*.db")), [str(x) for x in SRC.rglob("*.db")])
chk("E3 stats 能报出来（文件数/行数/符号/大小）",
    IX.stats(SRC).get("files", 0) >= 3 and "bytes" in IX.stats(SRC), IX.stats(SRC))
chk("E4 describe 一行能看", "代码索引" in IX.describe(SRC), IX.describe(SRC))

print("F 边界")
chk("F1 目录不存在 ⇒ 说清，不抛", IX.build(_TMP / "nope").get("ok") is False)
_empty = Path(tempfile.mkdtemp(prefix="_probe_index_empty-"))
chk("F2 空目录也能建（0 个文件）", IX.build(_empty).get("files") == 0)
chk("F3 空目录搜出来是「没搜到」而不是崩",
    IX.search("任何词", root=_empty).get("ok") is True)
shutil.rmtree(str(_empty), ignore_errors=True)
shutil.rmtree(str(SRC), ignore_errors=True)
shutil.rmtree(str(_TMP), ignore_errors=True)

print()
print(("全部通过（%d 条）" % _n) if not _bad else "✗ 有没过的（%d 条）" % _n)
sys.exit(0 if not _bad else 1)
