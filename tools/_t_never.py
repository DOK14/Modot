# -*- coding: utf-8 -*-
"""一次性探针：「以后这类都别问」（免问例外）。

要钉住的八件事（每一条都对应一个"点了按钮之后会变坏"的方式）：
1. 例外**只盖 ask，盖不住 deny** —— 凭据那类不能因为一次点击就变成"可以"。
2. 底线清单挡在最前面：连"提一条 ssh 的例外"都不许，何况生效。
3. 范围由**命中的规则**算出来，不许全局（`**/x`、盘根、家目录根都不给）。
4. `delete` 没有例外（不可逆的东西不该有"以后都别问"）。
5. 脚本的免问是「**这份内容**」（带哈希）：改一个字就自动失效、重新问。
6. MCP 的免问只对**那一个工具**生效，别的工具照旧问。
7. 采纳才生效：提案进表时规则文件**一个字都不变**；采纳之后才多出一条。
8. 随时能撤：撤掉就回到问人（不能撤的例外，用一周就成既成事实）。
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ★ 三条临时根（2026-10-26 的教训：探针不许碰真表/真规则文件）。
#   这个探针会**真的写**规则文件（那是它的被测对象），所以必须先把数据根换掉 ——
#   否则跑一次验收就给用户的机器上留下一条"以后不问"的例外。
_TMP = Path(tempfile.mkdtemp(prefix="_probe_never-"))
# ★ 侧目录**不能**放在 Temp 里：真规则里 `~/AppData/Local/Temp/**` 本来就是 allow，
#   那样测出来的"ask"根本不是被测规则给的。放在家目录下 —— 那儿只有 `**/*.env` 管着，
#   正好是我们要的那条 ask。
_SIDE = Path(tempfile.mkdtemp(prefix="_probe_never_side-", dir=str(Path.home())))
_OTHER = Path.home() / "_probe_never_other"
os.environ["HARNESS_DATA"] = str(_TMP)
os.environ["HARNESS_PROPOSED"] = str(_TMP / "proposed.json")
os.environ["HARNESS_GRANTS"] = str(_TMP / "grants.jsonl")
(_TMP / "harness").mkdir(parents=True, exist_ok=True)

# 起点 = 真规则文件（这样测的是**真实规则**下的行为，不是一份理想化的假规则）
_SRC = Path(__file__).resolve().parent.parent / "harness" / "sandbox_rules.json"
_RULES = _TMP / "harness" / "sandbox_rules.json"
_RULES.write_text(_SRC.read_text(encoding="utf-8"), encoding="utf-8")

from loop import proposals as PR        # noqa: E402
from loop import ruleedit as RE         # noqa: E402
from loop import sandbox_rules as SB    # noqa: E402

_n = 0
ok = True


def chk(name, cond, detail=""):
    global ok, _n
    _n += 1
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  ← %s" % (detail,)))
    ok = ok and bool(cond)


def D(action, p):
    return SB.decide_file(action, p, ROOT)["action"]


def dump():
    return json.loads(_RULES.read_text(encoding="utf-8"))


ENVF = _SIDE / ".env"          # 工作区外的 .env（真规则里 `**/*.env` 是 read=ask）
SSH = Path.home() / ".ssh" / "id_rsa"

print("A 起点：规则说的是「要问」")
chk("A1 工作区外的 .env 读 ⇒ ask（这是真规则，不是造出来的）", D("read", ENVF) == "ask", D("read", ENVF))
chk("A2 凭据 ⇒ deny", D("read", SSH) == "deny", D("read", SSH))

print("B 例外把 ask 变成不问")
_r = RE.add_file("read", str(_SIDE / "*.env"), why="探针", src="probe")
chk("B1 加一条文件例外成功", _r.get("ok") is True, _r.get("error"))
chk("B2 同一条路径现在 allow（不再问人）", D("read", ENVF) == "allow", D("read", ENVF))
_d = SB.decide_file("read", ENVF, ROOT)
chk("B3 结果里能看出是「例外」放行的（排查时要分得清）",
    _d.get("by_exception") is True and _d.get("allow_id"), _d)
chk("B4 **只盖 read**：同一个文件 write 仍然问（范围里写了动作）",
    D("write", ENVF) != "allow", D("write", ENVF))
chk("B5 范围只在这个目录：别处的 .env 仍然问",
    D("read", _OTHER / ".env") == "ask", D("read", _OTHER / ".env"))

print("C 例外盖不住 deny（这条最关键）")
_w = dump()
_w.setdefault("allow_rules", {}).setdefault("file", []).append(
    {"id": "deadbeef", "action": "read", "path": SB.norm_path(Path.home() / ".ssh") + "/**",
     "why": "探针硬塞", "src": "probe"})
_RULES.write_text(json.dumps(_w, ensure_ascii=False, indent=2), encoding="utf-8")
SB._cache.update(mtime=None, rules=None)
chk("C1 手塞一条 ssh 的例外，decide 仍然 deny（顺序：deny 先判）",
    D("read", SSH) == "deny", D("read", SSH))
chk("C2 所以「点了按钮就把凭据放开」这条路不存在",
    D("write", SSH) == "deny", D("write", SSH))

print("D 底线与形状校验：不许提不出来的例外")
for note, act, pat in (
    ("D1 私钥目录（底线）", "read", str(Path.home() / ".ssh" / "**")),
    ("D2 `**` 开头（等于全盘）", "read", "**/*.env"),
    ("D3 盘根", "read", "C:/**"),
    ("D4 家目录根", "read", str(Path.home()) + "/**"),
    ("D5 delete（不可逆，没有例外）", "delete", str(_SIDE / "**")),
    ("D6 不是一段目录下的东西", "read", "no-slash-pattern"),
):
    rr = RE.add_file(act, pat, why="探针")
    chk("%s ⇒ 拒" % note, rr.get("ok") is False, rr)

print("E 上限（不是判断该不该提，是队列长度）")
_w = dump()
_w.setdefault("allow_rules", {})["file"] = [
    {"id": "x%03d" % i, "action": "read", "path": "%s/d%03d/**" % (_SIDE, i)} for i in range(RE.MAX_FILE)]
_RULES.write_text(json.dumps(_w, ensure_ascii=False, indent=2), encoding="utf-8")
SB._cache.update(mtime=None, rules=None)
chk("E1 满了以后拒收，并说清先处理几条", RE.add_file("read", str(_SIDE / "new/**")).get("ok") is False)
_w = dump()
_w["allow_rules"]["file"] = [x for x in _w["allow_rules"]["file"] if x["id"] == "deadbeef"]
_RULES.write_text(json.dumps(_w, ensure_ascii=False, indent=2), encoding="utf-8")
SB._cache.update(mtime=None, rules=None)

print("F 脚本：免问 = 这一份内容（改一个字就失效）")
_scr = _SIDE / "net.py"
_scr.write_text("import requests\nprint(requests.get('http://x').status_code)\n", encoding="utf-8")
_g1 = SB.gate_script(_scr, ROOT)
chk("F1 带联网调用的脚本 ⇒ 停下来问人", bool(_g1) and _g1.get("needs_human") is True, _g1)
chk("F2 拦的时候带「这类」的范围（界面靠它给第三个按钮）",
    isinstance(_g1.get("grant_scope"), dict)
    and _g1["grant_scope"].get("domain") == "script", (_g1 or {}).get("grant_scope"))
_r = RE.add_script(_scr, why="探针", src="probe")
chk("F3 签进免扫名单，并且顺手放开它所在位置（不然下一次照样被路径规则拦）",
    _r.get("ok") is True and len(_r.get("sha256") or "") >= 8
    and "所在位置" in (_r.get("note") or ""), _r)
chk("F4 现在放行", SB.gate_script(_scr, ROOT) is None, SB.gate_script(_scr, ROOT))
_scr.write_text("import requests\nprint(requests.get('http://x').status_code)  # 改一个字\n",
                encoding="utf-8")
_g2 = SB.gate_script(_scr, ROOT)
chk("F5 内容改了一个字 ⇒ 自动失效、重新问（不靠谁记得去重签）",
    bool(_g2) and _g2.get("needs_human") is True
    and "不一样" in json.dumps(_g2, ensure_ascii=False), (_g2 or {}).get("error"))

print("G MCP：只对那一个工具生效")
_gm = SB.gate_mcp("fs", "read_file", {"path": str(ENVF)}, ROOT)
chk("G1 参数里带要问的路径 ⇒ 拦，并且范围是这台 server 的这个工具",
    bool(_gm) and (_gm.get("grant_scope") or {}).get("tool") == "read_file", _gm)
_rm = RE.add_mcp("fs", "read_file", "read", why="探针", src="probe")
chk("G2 记下例外", _rm.get("ok") is True, _rm)
chk("G3 同一个工具的读 ⇒ 放行", SB.gate_mcp("fs", "read_file", {"path": str(ENVF)}, ROOT) is None)
chk("G4 换一个工具照旧问（只放这一个）",
    bool(SB.gate_mcp("fs", "write_file", {"path": str(ENVF)}, ROOT)))

print("H 提案：不采纳就一个字都不变；采纳才生效")
_before = _RULES.read_text(encoding="utf-8")
_SIDE2 = Path(tempfile.mkdtemp(prefix="_probe_never_s2-", dir=str(Path.home())))
_p = PR.add(ROOT, None, "", "以后「读 %s」不问" % _SIDE2,
            "探针造的一条免问提案，正文要够长才能过校验。",
            why="探针", src="probe",
            allow={"domain": "file", "action": "read", "path": _SIDE2.as_posix() + "/**"})
chk("H1 提案记下了，带 kind=allow", _p.get("ok") is True and _p.get("allow"), _p)
chk("H2 **规则文件一个字没变**（采纳之前它不存在）",
    _RULES.read_text(encoding="utf-8") == _before)
_it = PR.get(ROOT, _p["id"])
chk("H3 存盘/读回来 `allow` 没丢（丢了就等于采纳一条没有范围的东西）",
    _it and (_it.get("allow") or {}).get("path") == _SIDE2.as_posix() + "/**", _it)
chk("H4 还是问（提案不参与任何判定）",
    D("read", _SIDE2 / "a.txt") == "ask", D("read", _SIDE2 / "a.txt"))
_ad = PR.adopt(ROOT, ROOT, _p["id"])
chk("H5 采纳成功，落点是规则文件的例外", _ad.get("ok") is True and _ad.get("kind") == "allow", _ad)
chk("H6 采纳之后才不问", D("read", _SIDE2 / "a.txt") == "allow", D("read", _SIDE2 / "a.txt"))
chk("H7 采纳后提案从表里消失（不会一直在待采纳区躺着）",
    PR.get(ROOT, _p["id"]) is None)

print("I 随时能撤")
_id = None
for it in dump().get("allow_rules", {}).get("file") or []:
    if it.get("path") in (str(_SIDE2) + "/**", _SIDE2.as_posix() + "/**"):
        _id = it.get("id")
_rv = RE.revoke(rid=_id or "")
chk("I1 撤掉", _rv.get("ok") is True, _rv)
chk("I2 撤掉就回到问人（唯一的安全阀）",
    D("read", _SIDE2 / "a.txt") == "ask", D("read", _SIDE2 / "a.txt"))
chk("I3 撤不存在的 ⇒ 说清没找到，不静默成功", RE.revoke(rid="nope").get("ok") is False)

print("J 可见性")
_l = RE.listing()
chk("J1 例外能列出来（界面上那个「免问例外」列表的数据源）",
    _l.get("count", 0) >= 2 and any(x.get("domain") == "mcp" for x in _l["items"]), _l)
chk("J2 我们自己的免扫清单**不算**例外（否则九条 bin/*.py 会淹掉真正要看的）",
    not any(x.get("domain") == "script" and "accept.py" in str(x.get("key"))
            for x in _l["items"]), _l)
chk("J3 `explain()` 里能看见例外条数（不然它就是隐形的）",
    "免问例外" in SB.explain(), SB.explain())
chk("J4 改规则文件会留底（能退回去）",
    len(list((_TMP / ".harness" / "rule-backups").glob("sandbox_rules.*.json"))) >= 1)

print("K 那些「本来就没有允许选项」的地方：不给这个按钮")
_gc = SB.gate_cmd(["cat", str(SSH)], ROOT)
chk("K1 deny 级：没有「允许这一次」，也没有「以后这类都别问」",
    bool(_gc) and not _gc.get("grant_sig") and not _gc.get("grant_scope"), _gc)
_gs = SB.gate_script(Path.home() / ".ssh" / "x.py", ROOT)
chk("K2 脚本路径在 deny 级：同样两样都不给",
    _gs is None or (not _gs.get("grant_sig") and not _gs.get("grant_scope")), _gs)
_gc2 = SB.gate_cmd(["cat", str(ENVF)], ROOT)
chk("K3 ask 级：两样都给（一次性 + 以后这类）",
    bool(_gc2) and _gc2.get("grant_sig") and (_gc2.get("grant_scope") or {}).get("domain") == "file",
    _gc2)
# ★ 这条是防回归的（2026-10-26 命令行探针逮到过）：闸里给界面的范围，
#   动作字段必须是 read/write —— 曾经错传成判定结果（ask），于是点按钮永远提不了案。
chk("K4 闸给的范围里「动作」是 read/write，不是 ask/deny（同名不同义会在这里红）",
    (_gc2.get("grant_scope") or {}).get("action") in ("read", "write"),
    (_gc2.get("grant_scope") or {}).get("action"))

print("L 提案正文")
_lb = RE.describe_scope({"domain": "file", "action": "read", "path": "/x/**"})["body"]
chk("L6 提案正文不带 markdown 强调（界面 esc 之后会原样显示成星号，像出 bug）",
    "**例外**" not in _lb and "**按内容**" not in _lb, _lb)

print("M 命令行也能做到（不能只有起了界面才算有这个功能）")
import subprocess

from loop import grants as G      # noqa: E402  （M 段才用到：算签名、看许可活着没有）


def _cli(args):
    """跑一次真的命令行入口（子进程），继承探针的临时数据根。"""
    r = subprocess.run([sys.executable] + args, cwd=str(ROOT),
                       env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                       capture_output=True)
    return (r.returncode,
            (r.stdout or b"").decode("utf-8", "replace"),
            (r.stderr or b"").decode("utf-8", "replace"))


_MSIDE = _SIDE / "cli"
_MSIDE.mkdir(parents=True, exist_ok=True)
_mp = _MSIDE.as_posix() + "/**"

_rc, _o, _e = _cli(["bin/rules.py", "allow", "file", "read", _mp, "--why", "探针要的"])
chk("M1 `rules.py allow file read <范围>` 直接生效", _rc == 0, (_rc, _o, _e))
chk("M2 ……真的改判了（不是只回了一句 ok）",
    SB.decide_file("read", _MSIDE / "a.txt", ROOT)["action"] == "allow",
    SB.decide_file("read", _MSIDE / "a.txt", ROOT))
chk("M3 那条例外的 `why` 是命令行传的（日后回看靠它）",
    any(x.get("why") == "探针要的" for x in (dump().get("allow_rules") or {}).get("file") or []))

_rc, _o, _e = _cli(["bin/rules.py", "allow", "file", "read",
                    (Path.home() / ".ssh").as_posix() + "/**", "--why", "探针要的"])
chk("M4 命令行也过底线：私钥范围拒收，并说清是底线",
    _rc != 0 and "底线" in (_o + _e), (_rc, _o, _e))

_rc, _o, _e = _cli(["bin/rules.py", "allow", "mcp", "fs", "read_file", "--why", "探针要的"])
chk("M5 `rules.py allow mcp <server> <tool>` 也能加", _rc == 0
    and SB.mcp_allow_exc("fs", "read_file", "read") is not None, (_rc, _o, _e))

_MSIDE2 = _SIDE / "cli2"
_MSIDE2.mkdir(parents=True, exist_ok=True)
_cmd = ["cat", str(_MSIDE2 / "y.bin")]
_rc, _o, _e = _cli(["bin/grant.py", "never", "--cmd"] + _cmd + ["--why", "探针要的"])
chk("M6 `grant.py never --cmd ...` = 界面第三个按钮（这一步放行 + 记提案）",
    _rc == 0 and G.live(G.sig_cmd(_cmd)) is not None, (_rc, _o, _e))
chk("M7 ……提案进的是待采纳表，不是规则文件",
    bool([x for x in PR.load(ROOT) if x.get("kind") == "allow"]), PR.load(ROOT))
chk("M8 输出里明确说「现在还没生效」", "还没生效" in _o, _o)

_rc, _o, _e = _cli(["bin/grant.py", "never", "--sig", "deadbeef", "--why", "探针要的"])
chk("M9 只给 --sig 时拒绝并说清为什么（哈希反推不回路径）",
    _rc != 0 and "范围" in (_o + _e), (_rc, _o, _e))

_id = ""
for _it in (dump().get("allow_rules") or {}).get("file") or []:
    if _it.get("path") == _mp:
        _id = _it.get("id") or ""
_rc, _o, _e = _cli(["bin/rules.py", "revoke", _id])
chk("M10 命令行撤掉之后回到问人", _rc == 0
    and SB.decide_file("read", _MSIDE / "a.txt", ROOT)["action"] == "ask", (_rc, _o, _e))

print("N 打包后规则不会丢（播种清单里有它）")
from loop import paths as _P
chk("N1 `paths.SEED` 里有 `harness/sandbox_rules.json`",
    any(x[0] == "harness/sandbox_rules.json" for x in _P.SEED), _P.SEED)
_seed_tmp = Path(tempfile.mkdtemp(prefix="_probe_seed-"))
_r = subprocess.run(
    [sys.executable, "-c",
     "import sys;sys.path.insert(0,%r);from loop import paths as P;P.seed();"
     "from loop import sandbox_rules as S;print(S.explain())" % str(ROOT)],
    env={**os.environ, "HARNESS_DATA": str(_seed_tmp), "HARNESS_APP": str(ROOT),
         "PYTHONIOENCODING": "utf-8"}, capture_output=True)
_out = (_r.stdout or b"").decode("utf-8", "replace")
chk("N2 真跑一次播种：规则不是空的（打包后第一条就撞这个）",
    _r.returncode == 0 and "条文件规则" in _out and "0 条文件规则" not in _out, _out[-200:])
shutil_rm = __import__("shutil").rmtree
shutil_rm(str(_seed_tmp), ignore_errors=True)

# ★ 收拾干净：这个探针在**家目录**下建了两个侧目录（放在 Temp 里测不出 ask）。
#   不删的话，跑几次验收就在家目录里留下几个 `_probe_never_*` —— 那正好是
#   我们平时要求 agent 别干的事（在别人的地方留垃圾）。
import shutil
for _d in (_SIDE, _SIDE2, _TMP):
    try:
        shutil.rmtree(str(_d), ignore_errors=True)
    except Exception:
        pass

print()
print(("全部通过（%d 条）" % _n) if ok else "✗ 有没过的（%d 条）" % _n)
sys.exit(0 if ok else 1)
