#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_t_diagnose.py —— 诊断包探针

验的不是「包打得出来」，而是**这个包能不能发给别人**。
所以每条都围绕同一件事：真密钥、真内容、真路径，有没有漏进包里。

造的环境（全部在临时数据根里，跑完删掉）
    · 一把假接口钥匙（`api-token`）
    · 一份假 credentials.env（两个 KEY=VALUE）
    · 一个会话的 `run.log`，里面**故意**写了：钥匙、key、私钥整段、家目录路径
    · 一条记忆事实，带一个独一无二的标记词
    · 一份规则 / 例外的正常状态

判据
    A 包能打出来，结构对（summary / env / version / config / security / memory / sessions）
    B **产物里搜不到任何真密钥**（钥匙、credentials 的值、私钥形态）
    C 日志尾确实进包了，而且进的是**脱敏后**的
    D 记忆内容不进包（只进条数）
    E `--no-logs` 真的不带日志
    F 自查能抓到「有人把密钥写进了某一节」——它不是一个永远绿的摆设
    G 坏环境下不炸（数据根没有 runs、没有 memory，照样出一个包）
    H 终端那份摘要也是脱敏的（它最容易被粘进聊天窗口）
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ★ 必须在 import loop.* 之前换根：`paths` 的根是进程级单例，
#   晚了就写到真数据目录去了（这条纪律在别的探针里踩过）。
_TMP = Path(tempfile.mkdtemp(prefix="_probe_diag-"))
os.environ["HARNESS_DATA"] = str(_TMP)
os.environ["HARNESS_APP"] = str(ROOT)
for _k in ("HARNESS_BASELINE_HITS", "HARNESS_GRANTS", "HARNESS_PROPOSED",
           "HARNESS_FACTS", "HARNESS_HABITS", "HARNESS_MEM_AUDIT"):
    os.environ.pop(_k, None)

from loop import diagnose as DG     # noqa: E402

_n = 0
_bad = 0


def chk(name, cond, detail=""):
    global _n, _bad
    _n += 1
    ok = bool(cond)
    if not ok:
        _bad += 1
        print("  ✗ %s" % name)
        print("      %s" % str(detail)[:400])
    else:
        print("  ✓ %s" % name)
    return ok


# ── 造现场 ────────────────────────────────────────────────────────
TOKEN = "tok-9f3a2b7c1d8e4f6a5b0c9d2e7f1a3b8c"      # 假接口钥匙（36 字符）
K1 = ("HARNESS_API_KEY", "sk-probe-abcdef0123456789abcdef0123456789")   # 假模型 key
K2 = ("SOME_TOKEN", "probe-secret-value-0123456789abcdef")
PRIV = ("-----BEGIN OPENSSH PRIVATE KEY-----\n"
        "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gt\n"
        "PROBELINE0123456789abcdefghijklmnopqrstuvwxyz\n"
        "-----END OPENSSH PRIVATE KEY-----")
FACT_MARK = "FACT_MARKER_不应该出现在诊断包里_9f8e7d"

(_TMP / "api-token").write_text(TOKEN, encoding="utf-8")
(_TMP / ".harness").mkdir(parents=True, exist_ok=True)
(_TMP / ".harness" / "credentials.env").write_text(
    "%s=%s\n%s=%s\n" % (K1[0], K1[1], K2[0], K2[1]), encoding="utf-8")

# 一个会话目录 + 日志（日志里什么都写了）
_sess = _TMP / "runs" / "app-20260101-000000"
_sess.mkdir(parents=True, exist_ok=True)
(_sess / "run.log").write_text("\n".join([
    "[1] 开工",
    "读到钥匙：%s" % TOKEN,
    "模型 key 是 %s" % K1[1],
    "还有 %s=%s" % (K2[0], K2[1]),
    "Authorization: Bearer %s" % TOKEN,
    "家目录下的东西 %s\\x\\y" % Path.home(),
    PRIV,
    "[2] 收工",
]) + "\n", encoding="utf-8")
(_sess / "session.json").write_text(json.dumps(
    {"status": "done", "mode": "lean", "turns": 3}), encoding="utf-8")

# 一条事实（内容不该进包）
_f = _TMP / ".harness" / "agent-memory" / "main"
_f.mkdir(parents=True, exist_ok=True)
(_f / "MEMORY.md").write_text(
    "# 项目事实\n\n- 2026-01-01 这条里有一个标记：%s\n" % FACT_MARK, encoding="utf-8")

# 一层记忆树（内容也不该进包）
(_TMP / "memory" / "tree").mkdir(parents=True, exist_ok=True)
(_TMP / "memory" / "tree" / "L1.甲.md").write_text(
    "# 甲\n\n%s\n" % FACT_MARK, encoding="utf-8")

print("A 包能打出来，结构对")
_r = DG.build(out=_TMP / "out" / "bundle.zip", with_logs=True)
chk("A1 打成功", _r.get("ok") is True, _r.get("error"))
_zip = Path(_r.get("path") or "")
chk("A2 产物是个 zip，而且落在指定位置", _zip.suffix == ".zip" and _zip.exists(), _zip)
_names = []
if _zip.exists():
    with zipfile.ZipFile(str(_zip)) as z:
        _names = z.namelist()
_want = ("summary.txt", "env.json", "version.json", "config.json",
         "security.json", "memory.json", "sessions.json", "README.txt",
         "redaction.json")
for w in _want:
    chk("A3 包里有 %s" % w, any(n.endswith("/" + w) for n in _names),
        [n for n in _names][:6])
chk("A4 文件数是**包内条目数**，不是 1", int(_r.get("files") or 0) >= 9, _r.get("files"))

print("B 产物里搜不到任何真密钥（这条是全部判据里最重要的）")
_blob = ""
if _zip.exists():
    with zipfile.ZipFile(str(_zip)) as z:
        _blob = "\n".join(z.read(n).decode("utf-8", "replace")
                          for n in z.namelist() if n.endswith((".txt", ".json", ".log")))
chk("B1 接口钥匙不在包里", TOKEN not in _blob, "钥匙漏了")
chk("B2 模型 key 不在包里", K1[1] not in _blob, "key 漏了")
chk("B3 credentials.env 的另一个值也不在", K2[1] not in _blob, "token 漏了")
chk("B4 私钥形态不在包里（连形态都不该有）", "BEGIN OPENSSH PRIVATE KEY" not in _blob,
    "私钥形态还在")
chk("B5 私钥正文也不在", "PROBELINE0123456789" not in _blob, "私钥正文还在")
chk("B6 家目录路径换成了 ~（不暴露用户名）",
    "「家目录」" in _blob or "~" in _blob, "没替换")

print("C 日志进包了，而且进的是脱敏后的")
_have_log = [n for n in _names if n.endswith(".log")]
chk("C1 日志尾在包里", bool(_have_log), _names)
chk("C2 日志里确实有被盖掉的痕迹（说明它读了、也洗了）",
    "«已脱敏:" in _blob, "没看到脱敏占位符")
_red = {}
try:
    with zipfile.ZipFile(str(_zip)) as z:
        for n in z.namelist():
            if n.endswith("redaction.json"):
                _red = json.loads(z.read(n).decode("utf-8"))
except Exception:
    pass
chk("C3 脱敏计数大于 0，且按标签分开记", int(_red.get("masked") or 0) > 0
    and isinstance(_red.get("by_label"), dict), _red)
chk("C4 脱敏计数按**出现次数**算（钥匙在日志里出现两次，应 ≥ 2）",
    int((_red.get("by_label") or {}).get("api-token") or 0) >= 2, _red.get("by_label"))

print("D 记忆内容不进包（只进条数）")
chk("D1 事实正文不在包里", FACT_MARK not in _blob, "事实内容漏了")
chk("D2 记忆树正文也不在", FACT_MARK not in _blob, "树内容漏了")
_mem = {}
try:
    with zipfile.ZipFile(str(_zip)) as z:
        for n in z.namelist():
            if n.endswith("memory.json"):
                _mem = json.loads(z.read(n).decode("utf-8"))
except Exception:
    pass
chk("D3 但条数报出来了（1 条事实、1 层树）",
    int(_mem.get("facts") or 0) == 1 and int(_mem.get("tree_files") or 0) == 1, _mem)

print("E --no-logs 真的不带日志")
_r2 = DG.build(out=_TMP / "out" / "bare.zip", with_logs=False)
chk("E1 打成功", _r2.get("ok") is True, _r2.get("error"))
_n2 = []
if Path(_r2.get("path") or "").exists():
    with zipfile.ZipFile(str(_r2["path"])) as z:
        _n2 = z.namelist()
chk("E2 包里一个 .log 都没有", not [n for n in _n2 if n.endswith(".log")], _n2)

print("F 自查不是摆设：把密钥写进某一节，它必须红")
_w = _TMP / "plant"
_w.mkdir(parents=True, exist_ok=True)
(_w / "summary.txt").write_text("这里故意塞了钥匙 %s\n" % TOKEN, encoding="utf-8")
_bad1 = DG.verify(_w)
chk("F1 `verify()` 抓到包里的真钥匙", any("api-token" in x for x in _bad1), _bad1)
(_w / "summary.txt").write_text(PRIV + "\n", encoding="utf-8")
_bad2 = DG.verify(_w)
chk("F2 `verify()` 也抓私钥形态", any("私钥" in x for x in _bad2), _bad2)
(_w / "summary.txt").write_text("干净的一段话，什么都没有\n", encoding="utf-8")
chk("F3 干净内容它不误报", DG.verify(_w) == [], DG.verify(_w))

print("G 坏环境下不炸（缺 runs / 缺 memory 也要能出包）")
_BROKEN = Path(tempfile.mkdtemp(prefix="_probe_diag_broken-"))
os.environ["HARNESS_DATA"] = str(_BROKEN)
_r3 = DG.build(out=_BROKEN / "b.zip", with_logs=True)
chk("G1 空数据根也能打出一个包", _r3.get("ok") is True, _r3.get("error"))
chk("G2 而且摘要里说清了「会话 0 个」", "会话：0 个" in (_r3.get("summary") or ""),
    (_r3.get("summary") or "")[:200])
os.environ["HARNESS_DATA"] = str(_TMP)

print("H 终端那份摘要也是脱敏的")
_s = _r.get("summary") or ""
chk("H1 摘要里没有接口钥匙", TOKEN not in _s, "粘到聊天窗口就漏了")
chk("H2 摘要里没有模型 key", K1[1] not in _s, "漏了")
chk("H3 摘要里有版本（能对上哪一版）", "版本：" in _s, _s[:120])
chk("H4 摘要里有形态（两个根、能不能写）", "形态：" in _s and "可写=" in _s, _s[:120])

# ── 收拾干净 ──────────────────────────────────────────────────────
shutil.rmtree(str(_TMP), ignore_errors=True)
shutil.rmtree(str(_BROKEN), ignore_errors=True)

print()
print(("全部通过（%d 条）" % _n) if not _bad else "✗ 有没过的（%d 条）" % _n)
sys.exit(0 if not _bad else 1)
