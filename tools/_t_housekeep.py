# -*- coding: utf-8 -*-
"""一次性探针：留底与回收区清理（唯一动作是删除，所以每条都在验「不会乱删」）。

要钉住的七件事：
1. `plan()` **不删任何东西**；`apply(dry_run=True)` 也不删。
2. `keep` 是**保底**：最近 N 份永远留着（哪怕它排在第 N+1 位之后也轮不到它）。
3. `days` 是**门槛**：排在 keep 之后但还不够旧的，照样不删。
4. 只碰白名单里的三个目录：旁边新建的目录一个都不动。
5. 目标目录本身不被删（删的是里面的项）。
6. 路径越界（不在数据根下 / 不是表里那条）⇒ 直接跳过并报错，不硬来。
7. 目录不存在 / 空 ⇒ 不抛异常，报 0 项。

★ 一律用临时数据根（`HARNESS_DATA`）：这个探针造的是**待删的东西**，
  真跑到用户数据根上就是一场数据事故。
"""
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="_probe_hk-"))
os.environ["HARNESS_DATA"] = str(_TMP)

from loop import housekeep as HK      # noqa: E402

_n = 0
ok = True


def chk(name, cond, detail=""):
    global ok, _n
    _n += 1
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


def mk(target_id: str, n: int, age_days: float = 0.0):
    """在某个目标目录里造 n 个文件，mtime 依次往前推。"""
    t = [x for x in HK.TARGETS if x["id"] == target_id][0]
    d = HK._dir(t)
    d.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for i in range(n):
        p = d / ("f%03d.json" % i)
        p.write_text("x" * 100, encoding="utf-8")
        # i 越大越旧
        ts = now - (age_days * 86400) - (i * 60)
        os.utime(str(p), (ts, ts))
    return d


print("A `plan` 只算不删")
d_rule = mk("rule-backups", 25)
_p = HK.plan()
chk("A1 25 份、上限 20 ⇒ 该删 5 份", len(_p["rows"][0]["drop"]) == 5,
    len(_p["rows"][0]["drop"]))
chk("A2 plan 之后文件一个没少（只算不删）",
    len(list(d_rule.iterdir())) == 25, len(list(d_rule.iterdir())))
chk("A3 dry_run 也不删", HK.apply(dry_run=True)["dry_run"] is True
    and len(list(d_rule.iterdir())) == 25)

print("B keep 是保底：最近 20 份永远留着")
names = {x["name"] for x in HK.plan()["rows"][0]["drop"]}
chk("B1 删的是**最旧**的 5 个（f000 最新，f024 最旧）",
    names == {"f020.json", "f021.json", "f022.json", "f023.json", "f024.json"}, names)
_r = HK.apply()
chk("B2 真删了 5 个", len(_r["removed"]) == 5, _r["removed"])
_left = sorted(x.name for x in d_rule.iterdir())
chk("B3 剩下 20 个，且最新的那份还在", len(_left) == 20 and "f000.json" in _left, _left)
chk("B4 目标目录本身还在", d_rule.is_dir())

print("C days 是门槛：不够旧的不删（哪怕排在 keep 之后）")
d_mem = mk("mem-backups", 40)                # 全是今天写的，keep=30 / days=90
_p = HK.plan([ "mem-backups" ])
chk("C1 40 份、上限 30，但都不到 90 天 ⇒ 一份都不删",
    len(_p["rows"][0]["drop"]) == 0, len(_p["rows"][0]["drop"]))
# 再造一份「100 天前」的，它排在最后 ⇒ 该删
_old = d_mem / "ancient.json"
_old.write_text("old", encoding="utf-8")
_ts = time.time() - 100 * 86400
os.utime(str(_old), (_ts, _ts))
_p = HK.plan(["mem-backups"])
chk("C2 超过 90 天的那份才删（只删这一份）",
    [x["name"] for x in _p["rows"][0]["drop"]] == ["ancient.json"],
    _p["rows"][0]["drop"])

print("D 回收区：数量没超就不动")
d_tr = mk("trash", 10)
_p = HK.plan(["trash"])
chk("D1 10 项、上限 50 ⇒ 不动", len(_p["rows"][0]["drop"]) == 0)
for i in range(50):                            # 加到 60 项，全今天
    (d_tr / ("t%03d" % i)).write_text("y", encoding="utf-8")
_p = HK.plan(["trash"])
chk("D2 60 项、上限 50，但都不到 14 天 ⇒ 仍然不动（门槛优先）",
    len(_p["rows"][0]["drop"]) == 0, len(_p["rows"][0]["drop"]))

print("E 白名单：旁边的东西一个都不动")
_beside = _TMP / "runs" / "_keepme"
_beside.mkdir(parents=True, exist_ok=True)
(_beside / "important.txt").write_text("别删我", encoding="utf-8")
_other = _TMP / "runs" / "done.json"
_other.write_text("{}", encoding="utf-8")
HK.apply()
chk("E1 runs/_keepme 没被动", (_beside / "important.txt").exists())
chk("E2 runs/done.json 没被动", _other.exists())
# ★ 不写死具体是哪几处（2026-10-26）：加一个目标（诊断包）就让这条判据红，
#   而红的原因是「判据记着旧名单」，不是「行为错了」——
#   那种红最消耗人。改成对着 `HK.TARGETS` 本身比，判据永远问的是
#   「动的范围有没有超出白名单」，而不是「名单是不是我以为的那几条」。
chk("E3 动的范围正好是白名单那几处（多了或少了都算错）",
    {r["id"] for r in HK.report()["rows"]} == {t["id"] for t in HK.TARGETS},
    [r["id"] for r in HK.report()["rows"]])

print("F 越界路径直接跳过（不硬来）")
_bad = dict(HK.TARGETS[0])
_bad["rel"] = "../../../etc"
chk("F1 不在数据根下的路径判为不安全", HK._safe(_bad) is False)
_bad2 = dict(HK.TARGETS[0])
_bad2["rel"] = "."
chk("F2 指向数据根本身也判为不安全", HK._safe(_bad2) is False)
chk("F3 表里那条正常路径是安全的", HK._safe(HK.TARGETS[0]) is True)

print("G 边界：不存在的目录 / 空目录")
import shutil
shutil.rmtree(str(d_tr), ignore_errors=True)
_r = HK.plan(["trash"])
chk("G1 目录不存在 ⇒ 0 项、不抛异常", _r["rows"][0]["count"] == 0)
chk("G2 apply 也不抛", HK.apply(["trash"]).get("ok") is True)

print("H 一行话能看见")
chk("H1 describe() 有内容，且说清是「超了」还是「在上限内」",
    ("超了" in HK.describe()) or ("上限内" in HK.describe()), HK.describe())
chk("H2 命令行默认只算不删（`list` 是默认动作）",
    "default=\"list\"" in (ROOT / "bin" / "housekeep.py").read_text(encoding="utf-8"))

shutil.rmtree(str(_TMP), ignore_errors=True)
print()
print(("全部通过（%d 条）" % _n) if ok else "✗ 有没过的（%d 条）" % _n)
sys.exit(0 if ok else 1)
