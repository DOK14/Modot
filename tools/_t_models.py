#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_t_models.py —— 模型档案探针

验的不是「能存一条 JSON」，而是四件会咬人的事：
  A 增 / 改 / 删；改的时候 key 留空**不能**把已存的 key 洗掉
  B 选角色、一键互换（**两个角色都换**，不是只换模型名）
  C 取值顺序：显式传参 > 环境变量 > 档案 > credentials.env，且"被盖住"要能看见
  D 明文 key 不出现在任何回给界面的结构里
另外验：坏文件不抛、删掉在用的那份要清选择、导入当前配置能成。

★ 全程用临时 models.json + 临时 credentials.env，不碰真文件。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="_probe_models-"))
os.environ["HARNESS_MODELS"] = str(_TMP / "models.json")
os.environ["HARNESS_CREDS"] = str(_TMP / "credentials.env")
# ★ 环境变量优先级最高，所以先把它们清干净 —— 不清的话这一条测的就不是档案。
for _k in ("BASE_URL", "API_KEY", "MODEL"):
    for _p in ("HARNESS_", "HARNESS_REVIEW_"):
        os.environ.pop(_p + _k, None)

from loop import models as M     # noqa: E402
from loop.provider import OpenAICompatProvider as P   # noqa: E402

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


K1 = "sk-primary-0123456789abcdef"
K2 = "sk-review-9876543210fedcba"

print("A 增 / 改 / 删")
_a = M.upsert(name="甲", base_url="https://a.example.com/v1", api_key=K1, model="m-a")
chk("A1 存得进去，回 id", _a.get("ok") and _a.get("id"), _a)
chk("A2 文件真的落在 HARNESS_MODELS 指的位置", Path(os.environ["HARNESS_MODELS"]).exists())
_b = M.upsert(name="乙", base_url="https://b.example.com/v1", api_key=K2, model="m-b")
chk("A3 第二份也在（不是覆盖第一份）", _b.get("ok") and len(M.public()["profiles"]) == 2,
    M.public()["profiles"])
_r = M.upsert(pid=_a["id"], model="m-a2")
chk("A4 改模型名成功", _r.get("ok") and M.public()["profiles"][0]["model"] == "m-a2", _r)
chk("A5 改的时候 key 留空 ⇒ **原来的 key 还在**（洗掉就等于让人重填一遍）",
    M.resolve("main").get("api_key") == K1 if M.public()["main"] == _a["id"] else True,
    M.resolve("main"))
_d = M.upsert(name="新", base_url="https://c.example.com", api_key="", model="m-c")
chk("A6 新建不给 key ⇒ 拒（存一份空壳只会让人选了不生效）",
    _d.get("ok") is False, _d)
chk("A7 端点不是 http(s) ⇒ 拒", M.upsert(name="x", base_url="ftp://x", api_key="k" * 12,
                                       model="m").get("ok") is False)
chk("A8 名字留空自动取（不让「先想名字」挡住第一次使用）",
    "example.com" in (M.upsert(base_url="https://d.example.com", api_key="k" * 12,
                               model="m-d").get("note") or ""), M.public()["profiles"])

print("B 选角色 / 互换")
M.select("main", _a["id"])
M.select("review", _b["id"])
_st = M.public()
chk("B1 两个角色分开选", _st["main"] == _a["id"] and _st["review"] == _b["id"], _st)
chk("B2 生效的是各自那一份", _st["effective"]["main"]["model"] == "m-a2"
    and _st["effective"]["review"]["model"] == "m-b", _st["effective"])
M.swap()
_st = M.public()
chk("B3 互换之后**两个 id 都换了**（只换模型名的话端点/key 留在原地，两份都不成立）",
    _st["main"] == _b["id"] and _st["review"] == _a["id"], _st)
chk("B4 互换后生效模型也跟着换", _st["effective"]["main"]["model"] == "m-b"
    and _st["effective"]["review"]["model"] == "m-a2", _st["effective"])
# ★★ B5 反过来了（2026-10-27 用户报「模型切换按钮依旧有问题」）：
#   上一版要求"只选了一份时互换也能用"。但那个动作的**承诺**是「自我 ⇄ 本我」，
#   而实际效果是把唯一那份档案挪走、另一边仍然是空的 ——
#   人看到的是"换成功了"，世界里只少了一份配置。
#   ⇒ 现在只对"两边各有档案"才互换；其余情况如实拒绝并给出下一步。
M.select("main", _a["id"])
M.select("review", "")
_r5 = M.swap()
_st = M.public()
chk("B5 只选了一份 ⇒ **拒绝**，而且不许把那一份挪走",
    _r5.get("ok") is False and _st["main"] == _a["id"] and _st["review"] == "",
    (_r5, _st.get("main"), _st.get("review")))
chk("B5b 拒绝的时候要说下一步怎么做（只说「不行」等于把人晾在那儿）",
    bool(_r5.get("hint")) and "档案" in str(_r5.get("hint")), _r5)
# 两边都空（都走 credentials.env）⇒ 更是空手互换：这是用户实际踩到的那个情形，
# 原来它返回 ok=True，界面弹「换过来了」，而两个值一个都没动。
M.select("main", "")
M.select("review", "")
_r5c = M.swap()
chk("B5c 两边都没选档案（都走凭据文件）⇒ 拒绝，不许报「换过来了」",
    _r5c.get("ok") is False and bool(_r5c.get("error")), _r5c)
M.select("main", _a["id"])
# ★ 先清掉（上面互换之后 review 还指着甲）—— 不先清，这条测的是"没清的时候对不对"，
#   而它想测的是"清了之后会不会回落"。探针自己也怕这种"状态从上一段带过来"。
M.select("review", "")
chk("B6 清掉一个角色 ⇒ 回落到环境/凭据",
    M.public()["effective"]["review"]["source"] in ("env", "creds", "none"),
    M.public()["effective"]["review"])
M.select("review", _a["id"])

print("C 取值顺序")
Path(os.environ["HARNESS_CREDS"]).write_text(
    "HARNESS_BASE_URL=https://creds.example.com/v1\n"
    "HARNESS_API_KEY=sk-from-creds-file\n"
    "HARNESS_MODEL=m-creds\n", encoding="utf-8")
# ★ 显式把自我指到乙，再断言 —— 不依赖上一段留下来的状态。
M.select("main", _b["id"])
_p = P()
chk("C1 有档案时，**档案赢过 credentials.env**（不然界面上选了等于没选）",
    _p.model == "m-b" and _p.api_key == K2, (_p.model, _p.base_url))
os.environ["HARNESS_MODEL"] = "m-from-env"
_p = P()
chk("C2 环境变量赢过档案（命令行当场指定的决定）", _p.model == "m-from-env", _p.model)
chk("C3 「被盖住」要能看见（否则就是沉默失败：我选了它不认）",
    "model" in (M.resolve("main").get("overridden") or []), M.resolve("main"))
os.environ.pop("HARNESS_MODEL", None)
chk("C4 去掉环境变量之后又回到档案", P().model == "m-b", P().model)
_p2 = P(model="m-explicit")
chk("C5 显式传参最高", _p2.model == "m-explicit", _p2.model)
_p3 = P(profile="HARNESS_REVIEW")
chk("C6 本我走另一份（profile 决定角色，不是全局一个）", _p3.model == "m-a2", _p3.model)

print("D 明文不出门")
_pub = json.dumps(M.public(), ensure_ascii=False)
chk("D1 界面上拿不到第一把 key 的明文", K1 not in _pub)
chk("D2 也拿不到第二把", K2 not in _pub)
chk("D3 但有掩码（能区分是哪一把）",
    any("…" in (x["key_masked"] or "") for x in M.public()["profiles"]), _pub[:300])

print("E 坏文件不炸")
Path(os.environ["HARNESS_MODELS"]).write_text("{ 这不是 json", encoding="utf-8")
_l = M.load()
chk("E1 读坏文件不抛，返回空表", _l.get("profiles") == [], _l)
chk("E2 但留下原因（让人知道是文件坏了，不是「没配过」）", bool(_l.get("error")), _l)
chk("E3 坏文件下 public() 照样能出（界面不能白屏）",
    M.public().get("ok") is True and bool(M.public().get("error")))
chk("E4 坏配置不能被新档案覆盖", M.upsert(name="不得覆盖", base_url="https://e.example.com", api_key="k"*14, model="m").get("ok") is False)

print("F 删掉在用的那份")
Path(os.environ["HARNESS_MODELS"]).write_text(json.dumps({"version":1,"profiles":[],"main":"","review":"","plan":""}), encoding="utf-8")
_x = M.upsert(name="丙", base_url="https://e.example.com", api_key="k" * 14, model="m-e")
M.select("main", _x["id"])
_r = M.remove(_x["id"])
_st = M.public()
chk("F1 删得掉", _r.get("ok"), _r)
chk("F2 删掉之后那个角色**空着**，不留一个指向不存在档案的选择",
    _st["main"] == "", _st)
chk("F3 删不存在的 ⇒ 说清，不静默成功", M.remove("nope").get("ok") is False)

print("G 导入当前配置")
Path(os.environ["HARNESS_CREDS"]).write_text(
    "HARNESS_BASE_URL=https://import.example.com/v1\n"
    "HARNESS_API_KEY=sk-import-1234567890\n"
    "HARNESS_MODEL=m-import\n"
    "HARNESS_REVIEW_BASE_URL=https://import-r.example.com/v1\n"
    "HARNESS_REVIEW_API_KEY=sk-import-r-1234567890\n"
    "HARNESS_REVIEW_MODEL=m-import-r\n", encoding="utf-8")
_imp = M.import_env()
chk("G1 两个角色都导进来了", _imp.get("ok") and len(_imp.get("ids") or []) == 2, _imp)
_st = M.public()
chk("G2 导完直接选中（不用再点一次）",
    bool(_st["main"]) and bool(_st["review"]), _st)
chk("G3 生效的模型就是导入的那套",
    _st["effective"]["main"]["model"] == "m-import"
    and _st["effective"]["review"]["model"] == "m-import-r", _st["effective"])

print("H 档案文件本身")
_txt = Path(os.environ["HARNESS_MODELS"]).read_text(encoding="utf-8")
chk("H1 存的是明文（本机文件，跑起来总得能读到）", "sk-import-1234567890" in _txt)
# ★ 这里被 `HARNESS_MODELS` 指到临时目录了，所以要看**默认**路径。
#   要验的是"打包会不会带走它" —— 那问的是默认落点，不是这一次跑在哪。
_env_saved = os.environ.pop("HARNESS_MODELS")
_default = M.path()
os.environ["HARNESS_MODELS"] = _env_saved
chk("H2 默认落在仓库外（家目录下的 .workbuddy），打包不会带走",
    ".workbuddy" in str(_default) and str(ROOT) not in str(_default), _default)

import shutil
shutil.rmtree(str(_TMP), ignore_errors=True)

print()
print(("全部通过（%d 条）" % _n) if not _bad else "✗ 有没过的（%d 条）" % _n)
sys.exit(0 if not _bad else 1)

