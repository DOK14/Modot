#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""授权凭证（mandate）的行为验收

验六件事：
  1. 签发后能校验通过；
  2. 契约被改 ⇒ 授权失效；
  3. 范围扩大 ⇒ 授权失效；范围缩小 ⇒ 放行但有提示；
  4. 没有凭证的老委托会标 missing，补记后是 inferred；
  5. `contract.py lock` 真的会顺带签发 explicit 凭证。

导出物：末行「mandate 行为验收：全部通过」，`bin/accept.py` 认这一句。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from loop import mandate as MD  # noqa: E402

ok = 0
tot = 0
bad = []


def chk(name: str, cond, hint: str = "") -> None:
    global ok, tot
    tot += 1
    if cond:
        ok += 1
        print("✓ %s" % name)
    else:
        bad.append((name, hint))
        print("✗ %s%s" % (name, ("  ← " + hint) if hint else ""))


TMP = Path(tempfile.mkdtemp(prefix="_md_"))
(TMP / "contract").mkdir(parents=True)
CONTRACT = {"intent": "测试", "done": [
    {"claim": "接口可用", "check": "python -c \"print(1)\"", "pass": "rc=0"},
    {"claim": "页面能开", "check": "python -c \"print(1)\"", "pass": "rc=0"}]}
(TMP / "contract" / "done.json").write_text(json.dumps(CONTRACT, ensure_ascii=False),
                                            encoding="utf-8")
(TMP / "job.json").write_text(json.dumps({"crew": "l4", "scope": ["app/"]},
                                         ensure_ascii=False), encoding="utf-8")

r = MD.issue(TMP, strength="explicit", by="tester")
chk("1a 签发成功", r.get("ok") is True, str(r))
chk("1b 签发后校验通过", MD.check(TMP).get("ok") is True, str(MD.check(TMP)))
chk("1c 凭证强度是 explicit", MD.check(TMP)["mandate"].get("strength") == "explicit")

# 2. 契约被改 ⇒ 失效
CONTRACT2 = dict(CONTRACT)
CONTRACT2["done"] = CONTRACT["done"] + [
    {"claim": "文档补齐", "check": "python -c \"print(1)\"", "pass": "rc=0"}]
(TMP / "contract" / "done.json").write_text(json.dumps(CONTRACT2, ensure_ascii=False),
                                            encoding="utf-8")
c2 = MD.check(TMP)
chk("2 契约变了授权失效", c2.get("ok") is False and any("契约" in x for x in c2["reasons"]),
    str(c2["reasons"]))

# 还原，重新签发
(TMP / "contract" / "done.json").write_text(json.dumps(CONTRACT, ensure_ascii=False),
                                            encoding="utf-8")
MD.issue(TMP, strength="explicit", by="tester")

# 3. 范围扩大 / 缩小
(TMP / "job.json").write_text(json.dumps({"crew": "l4", "scope": ["app/", "docs/"]},
                                         ensure_ascii=False), encoding="utf-8")
c3 = MD.check(TMP)
chk("3a 范围扩大授权失效", c3.get("ok") is False and any("扩大" in x for x in c3["reasons"]),
    str(c3["reasons"]))
(TMP / "job.json").write_text(json.dumps({"crew": "l4", "scope": []}, ensure_ascii=False),
                              encoding="utf-8")
c4 = MD.check(TMP)
chk("3b 范围缩小放行", c4.get("ok") is True, str(c4))
chk("3c 范围缩小有提示", any("缩小" in x for x in c4["notes"]), str(c4["notes"]))

# 4. 老委托：没有凭证
(TMP / "contract" / "mandate.json").unlink()
c5 = MD.check(TMP)
chk("4a 没有凭证标 missing", c5.get("missing") is True, str(c5))
ir = MD.issue(TMP, strength="inferred", by="legacy")
chk("4b 补记成功", ir.get("ok") is True, str(ir))
chk("4c 补记的是 inferred，不冒充人当时批的",
    MD.check(TMP)["mandate"].get("strength") == "inferred")
chk("4d 补记后能过", MD.check(TMP).get("ok") is True)

# 5. contract.py lock 会顺带签发 explicit
(TMP / "contract" / "mandate.json").unlink()
pr = subprocess.run([sys.executable, str(ROOT / "bin" / "contract.py"), "lock",
                     "--dir", str(TMP / "contract"), "--allow-weak"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace")
chk("5a 锁契约成功", pr.returncode == 0, (pr.stderr or pr.stdout)[-300:])
m = MD.check(TMP)["mandate"]
chk("5b 锁契约顺带签发了 explicit 凭证", m.get("strength") == "explicit", str(m))

# 6. 真入口：契约被改之后，job.py run 必须拒绝续跑
(TMP / "task.md").write_text("做一个测试任务\n", encoding="utf-8")
(TMP / "contract" / "done.json").write_text(json.dumps(CONTRACT2, ensure_ascii=False),
                                            encoding="utf-8")
pr2 = subprocess.run([sys.executable, str(ROOT / "bin" / "job.py"), "run", "--job", str(TMP)],
                     cwd=str(ROOT), capture_output=True, text=True,
                     encoding="utf-8", errors="replace", timeout=60)
_err2 = (pr2.stderr or "") + (pr2.stdout or "")
chk("6a 契约被改后续跑被拒绝", pr2.returncode == 2, "rc=%s %s" % (pr2.returncode, _err2[-300:]))
chk("6b 拒绝理由说的是授权过期", "授权已过期" in _err2, _err2[-400:])

print("")
if bad:
    print("===== %d/%d 通过 · 失败 %d =====" % (ok, tot, len(bad)))
    for n, h in bad:
        print("  ✗ %s ← %s" % (n, h))
    sys.exit(1)
print("===== %d/%d 通过 =====" % (ok, tot))
print("mandate 行为验收：全部通过")
