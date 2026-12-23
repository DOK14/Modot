#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_t_backup.py —— 备份包的探针

验的不是"能不能导出"，而是三件更要紧的事：

  A **清单点的是真东西**：会话目录按"里面有什么"认，不按名字认
    （按名字认那次，`runs/app-*` 被当临时目录排除，用户的全部会话被漏掉）
  B **自检不是装饰**：包被改过一个字节，`verify` 必须红
  C **包是人给的**：`../` 、绝对路径、往 `~/.ssh` 写 —— 一条都不许落地

全部在临时数据根里做，不碰真会话。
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

from loop import backup as B          # noqa: E402

fails: list = []


def chk(name, cond, detail=""):
    if cond:
        print("  ✓ " + name)
    else:
        print("  ✗ %s%s" % (name, ("  ← %s" % (detail,)) if detail else ""))
        fails.append(name)


def write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


# 假 key 一律运行时拼：仓库里出现字面量 key 会被 d18 那条判据逮住（踩过一次）
FAKE = "sk" + "-" + ("Ab3_" * 9)

tmp = Path(tempfile.mkdtemp(prefix="bk-"))
A, Broot = tmp / "A", tmp / "B"
_environ_backup = {k: os.environ.get(k) for k in ("HARNESS_DATA",)}

try:
    # ── 造一份"像这台机器"的现场 ──
    write(A / "memory/tree/L1.判据.md", "# 判据\n一个事实只存一处。\n")
    write(A / "harness/charter.json", '{"mode":"trusted"}')
    write(A / "harness/sandbox_rules.json", '{"rules":[]}')
    write(A / ".harness/policy.json", '{"tools":{}}')
    write(A / ".harness/rule-backups/r1.json", '{"old":1}')
    write(A / "runs/app-20261027-000000/events.jsonl",
          '{"i":1,"say":"随手贴了个 key：%s"}\n' % FAKE)
    write(A / "runs/app-20261027-000000/task.md", "做点事\n")
    write(A / "runs/_probe/events.jsonl", '{"i":1}\n')      # 夹具，不该进包
    # ★ 命令行走的会话在**深一级**（`runs/sessions/<id>/`），界面走的是 `runs/app-*/`。
    #   只扫一层的话，命令行起的会话会整片漏掉 —— 2026-10-27 就是这么漏的。
    write(A / "runs/sessions/s1/events.jsonl", '{"i":1}\n')
    write(A / "runs/_trash/old.txt", "已删的\n")             # 回收区，不该进包
    write(A / "runs/locks/x.json", "{}")                     # 租约，不该进包
    write(A / ".harness/code-index/a.db", "x" * 100)         # 索引，不该进包
    write(A / "api-token", "tok-" + "9" * 20)

    os.environ["HARNESS_DATA"] = str(A)

    # ── A、清单点的是真东西 ──
    dirs = [d.name for d in B._run_dirs(A / "runs")]
    chk("★★ 会话目录按「里面有什么」认：app-* 是真会话", "app-20261027-000000" in dirs, dirs)
    chk("★★ 下划线开头的是夹具，不算会话", "_probe" not in dirs, dirs)
    pl = B.plan()
    rels = {f["rel"] for f in pl["files"]}
    chk("★★ 反例回归：`runs/app-*/events.jsonl` 必须在清单里"
        "（名字像临时的，其实是用户的会话）",
        "runs/app-20261027-000000/events.jsonl" in rels,
        sorted(r for r in rels if r.startswith("runs/"))[:4])
    chk("★★★ 命令行的会话（`runs/sessions/<id>/`，深一级）也必须在清单里"
        "（只扫一层 = 那一种落法整片漏掉）",
        "runs/sessions/s1/events.jsonl" in rels,
        sorted(r for r in rels if "sessions" in r)[:3])
    chk("★ 回收区 / 租约 / 索引不进清单",
        not any(r.startswith(("runs/_trash", "runs/locks", ".harness/code-index"))
                for r in rels),
        [r for r in rels if "_trash" in r or "code-index" in r])
    chk("★★ 默认**不带钥匙**（api-token 不在清单里）",
        "api-token" not in rels, "默认就把钥匙装进去了")
    chk("★ 明说要带才带（with_secrets=True 时在）",
        "api-token" in {f["rel"] for f in B.plan(with_secrets=True)["files"]})

    # ── B、导出 + 自检 ──
    out = tmp / "b1.zip"
    rep = B.export(out=out)
    chk("★★ 导出成功且自检通过", rep["ok"], rep.get("error"))
    chk("★★ 会话里那个假 key 被**打码**，不是漏出去",
        rep["redacted"] == 1, rep["redacted"])
    chk("★ 原文件一个字没动（打码只发生在往外走的那一份上）",
        FAKE in (A / "runs/app-20261027-000000/events.jsonl").read_text(encoding="utf-8"),
        "原文件被改了")

    with zipfile.ZipFile(out) as z:
        man = json.loads(z.read("manifest.json").decode("utf-8"))
        names = z.namelist()
        body = z.read("data/runs/app-20261027-000000/events.jsonl").decode("utf-8")
    chk("★★ 包里那份已经不含明文 key", FAKE not in body, body[:60])
    chk("★★ manifest 把「没导的」连原因写进去了（少一样不说不等于没少）",
        any(s["path"] == "runs/locks" for s in man["skipped"]),
        [s["path"] for s in man["skipped"]][:3])
    chk("★ manifest 记了来源数据根（换机器时能对上这是哪台）",
        man["source"]["data_root"] == str(A), man["source"])
    chk("★★ manifest 里的条目数 = 包里实际文件数（manifest 自己不算）",
        man["counts"]["files"] == len(names) - 1, (man["counts"], len(names)))

    ver = B.verify(out)
    chk("★★ 自检通过", ver["ok"] and not ver["bad"], ver)

    # 反例：改一个字节，自检必须红
    bad = tmp / "bad.zip"
    raw = bytearray(out.read_bytes())
    idx = raw.find(b"charter")
    raw[idx + 8] = raw[idx + 8] ^ 0xFF if idx > 0 else raw[0] ^ 0xFF
    bad.write_bytes(bytes(raw))
    vbad = B.verify(bad)
    chk("★★★ 包被改过就必须红 —— 自检不是装饰",
        not vbad["ok"] and bool(vbad["bad"] or vbad["error"]), vbad)

    # 反例：某个文件读不到时，**清单要自己说**（只在那屏输出里说等于没说）
    import pathlib as _pl
    _orig_rb = _pl.Path.read_bytes
    _target = str(A / "memory/tree/L1.判据.md")

    def _flaky(self):
        if str(self) == _target:
            raise OSError("模拟：文件被别的进程占着")
        return _orig_rb(self)

    _pl.Path.read_bytes = _flaky
    try:
        out2 = tmp / "b2.zip"
        B.export(out=out2)
    finally:
        _pl.Path.read_bytes = _orig_rb
    with zipfile.ZipFile(out2) as z:
        _m2 = json.loads(z.read("manifest.json").decode("utf-8"))
    chk("★★★ 想导却读不到的文件，manifest 里必须自己说"
        "（包会到别人手上，那屏输出不会）",
        len(_m2.get("failed") or []) == 1, _m2.get("failed"))

    # ── C、还原 ──
    os.environ["HARNESS_DATA"] = str(Broot)
    r1 = B.restore(out)
    chk("★★ 还原到空目录成功", r1["ok"], r1.get("error"))
    same = (Broot / "memory/tree/L1.判据.md").read_text(encoding="utf-8") == \
           (A / "memory/tree/L1.判据.md").read_text(encoding="utf-8")
    chk("★★ 还原出来的内容一字不差", same, "内容不一致")
    chk("★★ 默认不往用户目录写（home 那几条明说被跳过）",
        any("home/" in s for s in r1["skipped"]), r1["skipped"][:2])
    chk("★ 包里打码过的那份还原出来也是打码的（这是设计，不是 bug）",
        not (Broot / "runs/app-20261027-000000/events.jsonl").read_text(
            encoding="utf-8").count(FAKE),
        "还原出了明文")

    r2 = B.restore(out)
    chk("★★ 会盖掉东西时必须停下来问（没 --force 就不动）",
        not r2["ok"] and "--force" in r2["error"], r2)
    r3 = B.restore(out, force=True)
    chk("★★ --force 才覆盖，而且**先留底**",
        r3["ok"] and "pre-restore" in r3["backup"], r3)
    chk("★★ 留底里真有原来那份文件（不是只建了个空目录）",
        len([p for p in (Broot / ".harness").glob("pre-restore-*/**/*") if p.is_file()]) > 0,
        r3["backup"])

    # ── C2、包是人给的：越界路径一条都不许落地 ──
    def craft(path: Path, members: dict) -> Path:
        """手造一个**自检能过**的包（sha 都算对），只为测落点校验。"""
        import hashlib
        path.parent.mkdir(parents=True, exist_ok=True)
        ents = []
        with zipfile.ZipFile(path, "w") as z:
            for name, data in members.items():
                raw = data.encode("utf-8") if isinstance(data, str) else data
                z.writestr(name, raw)
                ents.append({"name": name, "size": len(raw),
                             "sha256": hashlib.sha256(raw).hexdigest(),
                             "tier": "core", "redacted": False})
            z.writestr("manifest.json", json.dumps(
                {"kind": "harness-backup", "version": B.VERSION,
                 "entries": ents, "absent": [], "skipped": [], "counts": {}},
                ensure_ascii=False))
        return path

    evil_dir = tmp / "evil"
    z1 = craft(evil_dir / "up.zip", {"data/../../evil.txt": "x"})
    chk("★★★ 自检**过得了**这种包（它只核对内容对不对，不认识路径）",
        B.verify(z1)["ok"], B.verify(z1))
    r4 = B.restore(z1)
    chk("★★★ `../` 上跳一律拒收，文件不许落到包外面",
        not r4["ok"] and not (tmp / "evil.txt").exists(), r4)

    z2 = craft(evil_dir / "abs.zip", {"data/C:/Windows/x.txt": "x"})
    chk("★★★ 绝对路径/盘符拒收", not B.restore(z2)["ok"], B.restore(z2))

    z3 = craft(evil_dir / "ssh.zip", {"home/.ssh/authorized_keys": "x"})
    r6 = B.restore(z3, with_home=True)
    chk("★★★ 用户目录只认 `.harness` 和 `.workbuddy/harness`："
        "往 `~/.ssh` 写必须拒（这是包能带毒的地方）",
        (not r6["ok"]) and ".ssh" in (r6["error"] or "")
        and not (Path.home() / ".ssh/authorized_keys").exists(),
        r6)

    z4 = craft(evil_dir / "ver.zip", {"data/a.txt": "x"})
    with zipfile.ZipFile(z4) as z:
        man4 = json.loads(z.read("manifest.json"))
        body4 = z.read("data/a.txt")
    man4["version"] = 999
    z5 = evil_dir / "v999.zip"
    with zipfile.ZipFile(z5, "w") as z:
        z.writestr("data/a.txt", body4)
        z.writestr("manifest.json", json.dumps(man4))
    chk("★★ 格式版本不认识就拒绝，不猜着还原",
        not B.restore(z5)["ok"], B.restore(z5))

    # ── describe ──
    d = B.describe()
    chk("★ describe 报得出目录与份数", "dir" in d and "copies" in d, d)

finally:
    for k, v in _environ_backup.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    shutil.rmtree(tmp, ignore_errors=True)

if fails:
    print("有 %d 条没过" % len(fails))
    sys.exit(1)
print("全部通过")
