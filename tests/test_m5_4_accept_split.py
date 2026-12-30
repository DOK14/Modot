#!/usr/bin/env python3
"""M5-4 structural regression tests for modularized bin/accept.py."""
from __future__ import annotations

import ast
import builtins
import dis
import importlib
import importlib.util
import io
import os
import py_compile
import shutil
import subprocess
import symtable
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ACCEPT_PATH = REPO_ROOT / "bin" / "accept.py"
CHECKS_DIR = REPO_ROOT / "bin" / "accept_checks"
MAX_LINES = 1450

EXPECTED_MODULE_ORDER: tuple[str, ...] = (
    "core_loop_and_review",
    "staging_tools_and_bench",
    "session_runtime_and_compact",
    "interview_ui_and_desktop",
    "contract_and_tester_loop",
    "snapshots_slash_and_subagents",
    "memory_security_and_sandbox",
    "workbench_models_and_switching",
    "benni_sandbox_and_jobs",
    "l4_planning_and_verdicts",
    "realdata_and_release_gaps",
)

EXPECTED_GROUP_COUNT = 181
EXPECTED_CHK_CALL_COUNT = 1515

REQUIRED_REEXPORTS: tuple[str, ...] = (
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
    "group",
    "run",
    "_from_contract_normalize",
    "_pick_shell",
    "chk",
    "skip",
    "txt",
    "CHECK_MODULES",
    "CHECK_MODULE_MAP",
    "CHECK_GROUPS",
    "CHECKS",
    "list_checks",
    "run_all",
    "build_arg_parser",
    "main",
    "install_safe_delete",
    "reset_state",
    "print_slow_report",
    "print_summary",
)


def _ast_groups_and_chk_count(path: Path) -> tuple[list[str], int]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    groups: list[str] = []
    chk_count = 0
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id == "group" and node.args:
            arg0 = node.args[0]
            if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                groups.append((node.lineno, arg0.value))
        elif node.func.id == "chk":
            chk_count += 1
    groups.sort(key=lambda item: item[0])
    return [title for _, title in groups], chk_count


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


class TestAcceptSplit(unittest.TestCase):
    def test_all_files_strictly_within_line_limit(self) -> None:
        self.assertTrue(ACCEPT_PATH.is_file(), "Missing bin/accept.py")
        self.assertTrue(CHECKS_DIR.is_dir(), "Missing bin/accept_checks/")

        py_files = [ACCEPT_PATH] + sorted(CHECKS_DIR.glob("*.py")) + [Path(__file__).resolve()]
        self.assertGreaterEqual(len(py_files), len(EXPECTED_MODULE_ORDER) + 3)

        with tempfile.TemporaryDirectory(prefix="accept-split-pyc-") as td:
            for idx, path in enumerate(py_files):
                line_count = len(path.read_bytes().splitlines())
                self.assertLessEqual(
                    line_count,
                    MAX_LINES,
                    f"{path.relative_to(REPO_ROOT).as_posix()} has {line_count} lines (limit {MAX_LINES})",
                )
                py_compile.compile(str(path), cfile=os.path.join(td, f"m{idx}.pyc"), doraise=True)

    def test_module_order_check_count_uniqueness_and_ast_parity(self) -> None:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        import bin.accept as accept_mod

        actual_mod_names = tuple(m.MODULE_NAME for m in accept_mod.CHECK_MODULES)
        self.assertEqual(actual_mod_names, EXPECTED_MODULE_ORDER)

        checks = accept_mod.list_checks()
        self.assertEqual(len(checks), EXPECTED_GROUP_COUNT)
        self.assertEqual(len(accept_mod.CHECKS), EXPECTED_GROUP_COUNT)
        self.assertEqual(len(accept_mod.CHECK_GROUPS), EXPECTED_GROUP_COUNT)

        titles = [entry.title for entry in checks]
        self.assertEqual(tuple(titles), accept_mod.CHECK_GROUPS)
        self.assertEqual(len(set(titles)), EXPECTED_GROUP_COUNT, "Duplicate check group titles found")

        # Verify indices are strictly sequential 1..N and every runner is callable.
        for expected_idx, entry in enumerate(checks, 1):
            self.assertEqual(entry.index, expected_idx)
            self.assertTrue(entry.id, f"Empty check id at index {expected_idx}")
            self.assertIn(entry.module, accept_mod.CHECK_MODULE_MAP)
            self.assertTrue(callable(entry.runner), f"Non-callable runner for {entry.title}")

        # Verify declared GROUPS & AST group()/chk() calls match 100% in exact order.
        ast_groups: list[str] = []
        total_chk_calls = 0
        for mod_name in EXPECTED_MODULE_ORDER:
            mod = importlib.import_module(f"bin.accept_checks.{mod_name}")
            self.assertTrue(callable(mod.run_checks))
            mod_path = CHECKS_DIR / f"{mod_name}.py"
            mod_ast_groups, mod_chk_count = _ast_groups_and_chk_count(mod_path)
            self.assertEqual(
                tuple(mod_ast_groups),
                mod.GROUPS,
                f"GROUPS declaration mismatch in {mod_name}.py",
            )
            ast_groups.extend(mod_ast_groups)
            total_chk_calls += mod_chk_count

        self.assertEqual(tuple(ast_groups), accept_mod.CHECK_GROUPS)
        self.assertEqual(ast_groups[0], "=== d1 Bash 载荷 ===")
        self.assertEqual(
            ast_groups[-1],
            "=== d217 发布缺口：服务复用 / 队列恢复 / L4 / 注入防护 ===",
        )
        self.assertEqual(total_chk_calls, EXPECTED_CHK_CALL_COUNT)

    def test_reexports_import_safety_and_counter_sync(self) -> None:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        import bin.accept as accept_mod
        from bin.accept_checks import common

        for sym in REQUIRED_REEXPORTS:
            self.assertTrue(hasattr(accept_mod, sym), f"bin.accept missing re-export: {sym}")

        self.assertEqual(accept_mod.ROOT.resolve(), REPO_ROOT.resolve())
        # Importing bin.accept must NOT patch global shutil.rmtree / Path.unlink.
        self.assertIs(shutil.rmtree, common._real_rmtree)
        self.assertIs(Path.unlink, common._real_unlink)

        # Verify chk/skip/reset_state keep bin.accept counters live-synced.
        saved_state = (common.ok, common.tot, common.skipped, list(common._SLOW), common._PREV[0])
        try:
            accept_mod.reset_state()
            self.assertEqual((accept_mod.ok, accept_mod.tot, accept_mod.skipped), (0, 0, 0))
            buf = io.StringIO()
            with redirect_stdout(buf):
                accept_mod.chk("sample pass", True)
                accept_mod.chk("sample fail", False, "detail")
                accept_mod.skip("sample skip", "offline")
            self.assertEqual((accept_mod.ok, accept_mod.tot, accept_mod.skipped), (1, 2, 1))
            self.assertEqual((common.ok, common.tot, common.skipped), (1, 2, 1))
            out = buf.getvalue()
            self.assertIn("✓ sample pass", out)
            self.assertIn("✗ sample fail", out)
            self.assertIn("⊘ sample skip", out)
        finally:
            common.ok, common.tot, common.skipped = saved_state[0], saved_state[1], saved_state[2]
            common._SLOW[:] = saved_state[3]
            common._PREV[0] = saved_state[4]
            common._notify_counters()

    def test_spec_from_file_location_and_isolated_imports(self) -> None:
        spec = importlib.util.spec_from_file_location("_accept_probe_mod", str(ACCEPT_PATH))
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(len(mod.CHECKS), EXPECTED_GROUP_COUNT)
        self.assertEqual(len(mod.CHECK_MODULES), len(EXPECTED_MODULE_ORDER))

        # Isolated Python -I -B import probe for bin.accept and all bin.accept_checks.*
        probe_code = "\n".join([
            "import importlib, sys",
            f"sys.path.insert(0, {str(REPO_ROOT)!r})",
            "import bin.accept as acc",
            "from bin.accept_checks import common",
            f"assert len(acc.CHECKS) == {EXPECTED_GROUP_COUNT}",
            "for m in acc.CHECK_MODULES:",
            "    loaded = importlib.import_module('bin.accept_checks.' + m.MODULE_NAME)",
            "    assert callable(loaded.run_checks)",
            "print('ISOLATED_OK', len(acc.CHECKS), len(acc.CHECK_MODULES))",
        ])
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", probe_code],
            cwd=tempfile.gettempdir(),
            env=_subprocess_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn(f"ISOLATED_OK {EXPECTED_GROUP_COUNT} {len(EXPECTED_MODULE_ORDER)}", proc.stdout)

    def test_cli_help_list_and_external_cwd(self) -> None:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        import bin.accept as accept_mod

        for cwd in (str(REPO_ROOT), tempfile.gettempdir()):
            help_proc = subprocess.run(
                [sys.executable, "-B", str(ACCEPT_PATH), "--help"],
                cwd=cwd,
                env=_subprocess_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
            self.assertIn("--slow", help_proc.stdout)
            self.assertIn("--list", help_proc.stdout)

            list_proc = subprocess.run(
                [sys.executable, "-B", str(ACCEPT_PATH), "--list"],
                cwd=cwd,
                env=_subprocess_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(list_proc.returncode, 0, list_proc.stderr)
            lines = [ln for ln in list_proc.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(lines), EXPECTED_GROUP_COUNT + 1)
            self.assertIn(f"Total: {EXPECTED_GROUP_COUNT} checks", lines[-1])
            for idx, expected_title in enumerate(accept_mod.CHECK_GROUPS):
                self.assertIn(expected_title, lines[idx])

        # Unknown --module returns non-zero cleanly without crashing.
        bad_proc = subprocess.run(
            [sys.executable, "-B", str(ACCEPT_PATH), "--module", "nonexistent_domain"],
            cwd=str(REPO_ROOT),
            env=_subprocess_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(bad_proc.returncode, 2)
        self.assertIn("Unknown acceptance module", bad_proc.stderr)

    def test_no_unresolved_globals_in_bytecode_or_symtable(self) -> None:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        import bin.accept as accept_mod

        builtin_names = set(dir(builtins))
        # Pre-existing guarded lookup: `_SES181(_s181) if "_SES181" in dir() else None`.
        guarded_allowlist: dict[str, set[str]] = {
            "snapshots_slash_and_subagents": {"_SES181"},
        }

        def _walk_code_globals(code: types.CodeType, prefix: str = "") -> list[tuple[str, str]]:
            qual = f"{prefix}.{code.co_name}" if prefix else code.co_name
            found: list[tuple[str, str]] = []
            for instr in dis.get_instructions(code):
                if instr.opname == "LOAD_GLOBAL" and isinstance(instr.argval, str):
                    found.append((qual, instr.argval))
            for const in code.co_consts:
                if isinstance(const, types.CodeType):
                    found.extend(_walk_code_globals(const, qual))
            return found

        def _walk_symtable_globals(tbl: symtable.SymbolTable, prefix: str = "") -> list[tuple[str, str]]:
            qual = f"{prefix}.{tbl.get_name()}" if prefix else tbl.get_name()
            found: list[tuple[str, str]] = []
            for sym in tbl.get_symbols():
                if sym.is_global() and not sym.is_local() and sym.is_referenced():
                    found.append((qual, sym.get_name()))
            for child in tbl.get_children():
                found.extend(_walk_symtable_globals(child, qual))
            return found

        for mod in accept_mod.CHECK_MODULES:
            mod_name = mod.MODULE_NAME
            allowed = set(mod.__dict__.keys()) | builtin_names | guarded_allowlist.get(mod_name, set())

            bytecode_missing = sorted({
                f"{qual}:{name}"
                for qual, name in _walk_code_globals(mod.run_checks.__code__)
                if name not in allowed
            })
            self.assertEqual(
                bytecode_missing,
                [],
                f"Unresolved LOAD_GLOBAL in {mod_name}.py: {bytecode_missing}",
            )

            mod_path = CHECKS_DIR / f"{mod_name}.py"
            st = symtable.symtable(mod_path.read_text(encoding="utf-8"), str(mod_path), "exec")
            run_tbls = [c for c in st.get_children() if c.get_name() == "run_checks"]
            self.assertEqual(len(run_tbls), 1, f"Expected single run_checks in {mod_name}.py")
            sym_missing = sorted({
                f"{qual}:{name}"
                for qual, name in _walk_symtable_globals(run_tbls[0])
                if name not in allowed
            })
            self.assertEqual(
                sym_missing,
                [],
                f"Unresolved symtable global in {mod_name}.py: {sym_missing}",
            )


if __name__ == "__main__":
    unittest.main()
