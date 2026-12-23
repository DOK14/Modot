"""一次性实验，不是常驻检查器。

问：验收锁的是「行为」，还是「我写下它那天的字面形状」？
做法：对同一份代码做两种**行为完全不变**的改动，各跑一遍验收，看红几条。
  变异 A：内部变量/私有函数改名（纯粹的实现形状）
  变异 B：一句给用户看的提示，换个说法（同样的信息，不同的字）

如果绿 —— 验收锁的是行为，317 条不是过拟合。
如果红 —— 红的那些条目锁的是字面，以后任何重构/改进文案都会被它们绊住。
"""
import ast
import pathlib
import shutil
import subprocess
import sys

PY = sys.executable
ROOT = pathlib.Path(__file__).resolve().parent.parent


def run_accept() -> tuple[int, int, list[str]]:
    r = subprocess.run([PY, "bin/accept.py"], cwd=str(ROOT), capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    out = (r.stdout or "") + (r.stderr or "")
    bad = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("✗")]
    last = [ln for ln in out.splitlines() if "=====" in ln]
    ok = bad == []
    return (0 if ok else 1), len(bad), bad[:6] + last[-1:]


def mutate(path: pathlib.Path, pairs: list[tuple[str, str]], note: str):
    """改代码 → 跑验收 → 还原。

    ★★ 三道闸，进写盘之前必须都过。原来是「找不到目标就打印一句，然后照样往下跑」——
       那等于拿一份**改了一半**的代码去跑验收，红出来的条目会被当成
       「验收锁了字面」，实际是变异根本没做全。当初那 6 条误判就是这么来的，
       症状是 NameError，病因是「没校验完整性就开跑」。同一个病换个形状还会再犯。
    """
    orig = path.read_text(encoding="utf-8")
    mut = orig
    for a, b in pairs:
        hits = orig.count(a)
        if hits == 0:
            raise SystemExit(
                "变异停手：找不到目标 %r。顺序反了，或者这段代码已经改过。\n"
                "  这时候跑出来的红不能当证据——那是变异没做成，不是验收锁了字面。" % a)
        if hits > 1:
            raise SystemExit(
                "变异停手：%r 在原文里命中 %d 处，不知道该改哪一个。\n"
                "  换一个更长的目标串，让它唯一。" % (a, hits))
        mut = mut.replace(a, b)
    if mut == orig:
        raise SystemExit("变异停手：改完跟原文一模一样，等于没变异。")
    try:
        ast.parse(mut)
    except SyntaxError as e:
        raise SystemExit(
            "变异停手：改完的源码第 %s 行不可解析（%s）。\n"
            "  这是变异写坏了，不是验收红了——当初那 6 条误判就是这么来的。"
            % (e.lineno, e.msg))
    backup = path.with_suffix(path.suffix + ".mutbak")
    shutil.copy2(path, backup)
    path.write_text(mut, encoding="utf-8")
    print("\n【%s】改 %d 处，行为不变" % (note, len(pairs)))
    try:
        rc, n, detail = run_accept()
        print("  验收：%s（红 %d 条）" % ("全绿" if rc == 0 else "变红了", n))
        for d in detail:
            print("    " + d[:110])
    finally:
        shutil.copy2(backup, path)
        backup.unlink()
        print("  已还原")


def main() -> int:
    print("基线：先确认动手之前是全绿的")
    rc, n, _ = run_accept()
    print("  %s（红 %d）" % ("全绿" if rc == 0 else "本来就有红的", n))
    if rc != 0:
        print("  基线不是绿的，这个实验没意义，停。")
        return 1

    # ── A：纯形状 ──
    # ★ 第一版写错了替换顺序：先把 raw_out 改名，再去匹配 "_dec(raw" 就匹配不到，
    #   于是 def 改了名、调用处没改 ⇒ NameError ⇒ 代码真的坏了。
    #   那 6 条红是"验收抓到真 bug"，不是"验收锁字面"。顺序必须从函数名开始。
    mutate(ROOT / "bin" / "contract.py", [
        ("_dec", "dec_"),
        ("raw_out", "o_"),
        ("raw_err", "e_"),
    ], "A 内部函数与变量改名")

    # ── B：文案换说法，信息一样 ──
    mutate(ROOT / "bin" / "swap.py", [
        ("把原器官塞回去", "还原原件"),
    ], "B 一句提示换个说法")

    print("\n结论看上面两段：绿 = 锁行为，红 = 锁字面。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
