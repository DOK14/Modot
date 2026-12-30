#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Shared acceptance harness helpers and state for bin/accept.py."""
from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent.parent
PY = sys.executable

# Group timing metrics for `python bin/accept.py --slow`.
_SLOW: list[tuple[float, str]] = []
_T0: list[float] = [time.time()]
_PREV: list[str] = [""]

ok = 0
tot = 0
skipped = 0  # Unverified items (⊘) — neither passed nor failed.

_TRASH = ROOT / "runs" / "_trash"
_real_rmtree = shutil.rmtree
_real_unlink = Path.unlink
_SAFE_DELETE_INSTALLED = False

_counter_sinks: list[Callable[[int, int, int], None]] = []


def ensure_repo_on_syspath() -> None:
    """Ensure the repository root is on sys.path for loop/ and bin/ imports."""
    root_str = str(ROOT)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)


def register_counter_sink(sink: Callable[[int, int, int], None]) -> None:
    """Register a callback notified whenever ok/tot/skipped change."""
    if sink not in _counter_sinks:
        _counter_sinks.append(sink)
    sink(ok, tot, skipped)


def _notify_counters() -> None:
    for sink in _counter_sinks:
        sink(ok, tot, skipped)


def reset_state() -> None:
    """Reset acceptance counters and timing buffers before a fresh run."""
    global ok, tot, skipped
    ok = 0
    tot = 0
    skipped = 0
    _SLOW.clear()
    _T0[0] = time.time()
    _PREV[0] = ""
    _notify_counters()


def group(title: str) -> None:
    now = time.time()
    if _PREV[0]:
        _SLOW.append((now - _T0[0], _PREV[0]))
    _m = re.match(r"^=+\s*d(\d+)\s*[·:：]?\s*(.*?)\s*=*$", title)
    if _m:
        title = (
            "=== 验收第 %s 项 · %s (d%s)"
            % (_m.group(1), _m.group(2), _m.group(1))
        )
    _PREV[0] = title
    _T0[0] = now
    print(title)


def _park(path, ignore_errors: bool = False):
    """Move a directory into the trash staging folder instead of hard deleting."""
    src = Path(path)
    if not src.exists():
        return
    _TRASH.mkdir(parents=True, exist_ok=True)
    dst = _TRASH / ("%s-%d" % (src.name, int(time.time() * 1000000) % 10 ** 9))
    try:
        src.rename(dst)
    except Exception:
        if not ignore_errors:
            raise


def _park_file(self, missing_ok: bool = False):
    try:
        if not self.exists():
            return
    except Exception:
        return
    _TRASH.mkdir(parents=True, exist_ok=True)
    dst = _TRASH / ("%s-%d" % (self.name, int(time.time() * 1000000) % 10 ** 9))
    try:
        self.rename(dst)
    except Exception:
        try:
            _real_unlink(self, missing_ok=True)
        except Exception:
            pass


def install_safe_delete() -> None:
    """Install safe-delete hooks for full acceptance runs (idempotent)."""
    global _SAFE_DELETE_INSTALLED
    _TRASH.mkdir(parents=True, exist_ok=True)
    if not _SAFE_DELETE_INSTALLED:
        shutil.rmtree = _park
        Path.unlink = _park_file
        _SAFE_DELETE_INSTALLED = True


def run(args, stdin_text=None):
    r = subprocess.run(
        [PY] + args,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(ROOT),
    )
    return r.returncode, r.stdout, r.stderr


def _from_contract_normalize(cmd):
    ensure_repo_on_syspath()
    bin_dir = str(ROOT / "bin")
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    from contract import normalize_cmd
    return normalize_cmd(cmd)


def _pick_shell():
    """Find a usable shell via the single source of truth in bin/contract.py."""
    ensure_repo_on_syspath()
    bin_dir = str(ROOT / "bin")
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    from contract import pick_shell
    return pick_shell()


def chk(name, cond, detail=""):
    global ok, tot
    tot += 1
    ok += 1 if cond else 0
    _notify_counters()
    tail = ("  ← %s" % (detail,)) if (detail and not cond) else ""
    print(("  ✓ " if cond else "  ✗ ") + name + tail)


def skip(name, why=""):
    """Record an unverified check without counting it as pass or fail."""
    global skipped
    skipped += 1
    _notify_counters()
    print("  ⊘ " + name + (("  ← %s" % why) if why else ""))


def txt(p):
    return (ROOT / p).read_text(encoding="utf-8", errors="replace")


def print_slow_report() -> None:
    if _PREV[0]:
        _SLOW.append((time.time() - _T0[0], _PREV[0]))
    _tot = sum(x[0] for x in _SLOW)
    print()
    print("最慢的 6 组（合计 %.1f 秒 / 共 %d 组）：" % (_tot, len(_SLOW)))
    for _s, _n in sorted(_SLOW, reverse=True)[:6]:
        print(
            "  %6.1fs  %5.1f%%  %s"
            % (_s, 100.0 * _s / _tot if _tot else 0, _n.strip("= "))
        )


def print_summary() -> int:
    """Print the final PASS/FAIL summary line and return exit code."""
    if skipped:
        print("===== %d/%d 通过 · %d 条没验（⊘）=====" % (ok, tot, skipped))
    else:
        print("===== %d/%d 通过 =====" % (ok, tot))
    return 0 if ok == tot else 1


__all__ = [
    "ast",
    "json",
    "re",
    "shutil",
    "subprocess",
    "sys",
    "time",
    "Path",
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
    "_real_unlink",
    "_park",
    "_park_file",
    "install_safe_delete",
    "ensure_repo_on_syspath",
    "register_counter_sink",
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
]
