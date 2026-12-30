#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""accept.py —— 按 done.json 的 d1~d7 逐条验收，输出 PASS/FAIL。

为什么要有这个
    "我跑过了"不算证据。**能重跑、有分母、失败会红**才算。
    这也是 done.json 里每条都要带一条可重跑命令的原因。

结构说明
    所有验收域按执行顺序拆在 `bin/accept_checks/` 下，由本入口统一调度并
    完整重导出原有辅助符号与检查注册表（零行为变更）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin.accept_checks import (  # noqa: E402
    CHECK_GROUPS,
    CHECK_MODULES,
    CHECK_MODULE_MAP,
    CHECKS,
    CheckEntry,
    common,
    list_checks,
    run_all,
)
from bin.accept_checks.common import (  # noqa: E402
    PY,
    ROOT,
    _PREV,
    _SLOW,
    _T0,
    _TRASH,
    _from_contract_normalize,
    _park,
    _park_file,
    _pick_shell,
    _real_rmtree,
    _real_unlink,
    ast,
    chk,
    ensure_repo_on_syspath,
    group,
    install_safe_delete,
    json,
    print_slow_report,
    print_summary,
    re,
    reset_state,
    run,
    shutil,
    skip,
    subprocess,
    time,
    txt,
)

ok = common.ok
tot = common.tot
skipped = common.skipped


def _sync_counters(new_ok: int, new_tot: int, new_skipped: int) -> None:
    global ok, tot, skipped
    ok = new_ok
    tot = new_tot
    skipped = new_skipped


common.register_counter_sink(_sync_counters)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="accept.py",
        description="Modot offline acceptance suite (modularized under bin/accept_checks/).",
    )
    parser.add_argument(
        "--slow",
        action="store_true",
        help="Print the slowest acceptance groups report.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List all acceptance check groups in exact execution order and exit.",
    )
    parser.add_argument(
        "--list-modules",
        action="store_true",
        help="List all domain acceptance modules in execution order and exit.",
    )
    parser.add_argument(
        "--module",
        action="append",
        default=None,
        metavar="NAME",
        help="Run only the specified domain module(s) (repeatable).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.list_modules:
        for idx, mod in enumerate(CHECK_MODULES, 1):
            extra = f" (continues {mod.CONTINUES_GROUP})" if mod.CONTINUES_GROUP else ""
            print(f"{idx:2d}. {mod.MODULE_NAME} ({len(mod.GROUPS)} groups){extra}")
        print(f"Total: {len(CHECK_MODULES)} modules, {len(CHECKS)} check groups")
        return 0

    if args.list:
        for entry in CHECKS:
            print(f"{entry.index:3d}  [{entry.id}]  {entry.title}  ({entry.module})")
        print(f"Total: {len(CHECKS)} checks across {len(CHECK_MODULES)} modules")
        return 0

    try:
        return run_all(slow=args.slow, modules=args.module)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


__all__ = [
    "ROOT",
    "PY",
    "_SLOW",
    "_T0",
    "_PREV",
    "ok",
    "tot",
    "skipped",
    "_TRASH",
    "_real_rmtree",
    "_park",
    "_real_unlink",
    "_park_file",
    "install_safe_delete",
    "ensure_repo_on_syspath",
    "reset_state",
    "group",
    "run",
    "_from_contract_normalize",
    "_pick_shell",
    "chk",
    "skip",
    "txt",
    "print_slow_report",
    "print_summary",
    "CHECK_MODULES",
    "CHECK_MODULE_MAP",
    "CHECK_GROUPS",
    "CHECKS",
    "CheckEntry",
    "list_checks",
    "run_all",
    "build_arg_parser",
    "main",
    "ast",
    "json",
    "re",
    "shutil",
    "subprocess",
    "sys",
    "time",
    "Path",
]


if __name__ == "__main__":
    sys.exit(main())
