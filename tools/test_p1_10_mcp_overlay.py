#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1-10 regression & concurrency suite: shared temporary MCP/settings JSON overlay coordination.

Covers:
- Disjoint and overlapping leases on shared config files (.mcp.json, .agents/mcp_config.json,
  .cursor/mcp.json, .gemini/settings.json, .qwen/settings.json)
- Same-engine, cross-engine (real GrokAdapter + QoderAdapter), same-process & 2-process
- Both A-first and B-first exit orders, originally-present (exact raw bytes) and originally-absent
- User edits existing field, adds new field, modifies injected field, deletes file, or replaces with malformed/non-JSON
- Crash recovery distinguishing live holder vs dead crashed child process without touching unrelated files
- Zero deadlocks across concurrent different directories and same-directory overlapping sessions
- Workspace diff filtering (ephemeral-only filtered; genuine user edits stay visible; no permanent exclude leak)
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loop.engines import agy as AGY
from loop.engines import cursor as CURSOR
from loop.engines import gemini as GEMINI
from loop.engines import grok as GROK
from loop.engines import qoder as QODER
from loop.engines import qwen as QWEN
from loop.engines import workspace_diff as WD


def _find_git_bin() -> str:
    env_git = os.environ.get("HARNESS_GIT")
    if env_git and Path(env_git).is_file():
        return env_git
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        bundled = (
            Path(local_app)
            / "Programs"
            / "Modot CLI Hub"
            / "resources"
            / "app.asar.unpacked"
            / "git"
            / "cmd"
            / "git.exe"
        )
        if bundled.is_file():
            return str(bundled)
    return shutil.which("git") or ""


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    git_bin = _find_git_bin()
    if not git_bin:
        raise unittest.SkipTest("git executable unavailable")
    return subprocess.run(
        [git_bin, "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_git_repo(root: Path) -> None:
    _run_git(root, "init")
    _run_git(root, "config", "user.name", "Test User")
    _run_git(root, "config", "user.email", "test@example.invalid")
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    _run_git(root, "add", "README.md")
    _run_git(root, "commit", "-m", "initial")


def _spawn_overlay_worker(
    cwd: Path,
    rel_path: str,
    patch: dict,
    *,
    ready_file: Path,
    release_file: Path,
    done_file: Path,
    adapter_mode: str = "raw",
    token: str = "fake-tok",
    env_extra: dict[str, str] | None = None,
) -> subprocess.Popen[str]:
    """Spawn an isolated child Python process that acquires an overlay, signals ready, waits for release, and cleans up."""
    worker_code = r"""
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from loop.engines.agy import prepare_workspace_json_overlay
from loop.engines.grok import GrokAdapter
from loop.engines.qoder import QoderAdapter

cfg = json.loads(sys.argv[2])
cwd = cfg["cwd"]
rel_path = cfg["rel_path"]
patch = cfg["patch"]
ready_file = Path(cfg["ready_file"])
release_file = Path(cfg["release_file"])
done_file = Path(cfg["done_file"])
adapter_mode = cfg["adapter_mode"]
token = cfg["token"]

ready_file.with_suffix(".attempt").touch()
hooks = []
if adapter_mode == "grok":
    GrokAdapter().build_command(
        "fake-grok",
        prompt="hi",
        cwd=cwd,
        mcp_bridge_cmd=["python", "-m", "loop.modot_mcp_server"],
        mcp_bridge_env={"MODOT_MCP_TOKEN": token},
        cleanup_hooks=hooks,
    )
elif adapter_mode == "qoder":
    QoderAdapter().build_command(
        "fake-qoder",
        prompt="hi",
        cwd=cwd,
        mcp_bridge_cmd=["python", "-m", "loop.modot_mcp_server"],
        mcp_bridge_env={"MODOT_MCP_TOKEN": token},
        cleanup_hooks=hooks,
    )
else:
    hk = prepare_workspace_json_overlay(cwd, rel_path, patch)
    if hk is not None:
        hooks.append(hk)

ready_file.write_text(str(os.getpid()), encoding="utf-8")
deadline = time.monotonic() + 30.0
while time.monotonic() < deadline:
    if release_file.exists():
        break
    time.sleep(0.02)
for hk in reversed(hooks):
    hk()
done_file.write_text("done", encoding="utf-8")
"""
    payload = json.dumps({
        "cwd": str(cwd),
        "rel_path": rel_path,
        "patch": patch,
        "ready_file": str(ready_file),
        "release_file": str(release_file),
        "done_file": str(done_file),
        "adapter_mode": adapter_mode,
        "token": token,
    })
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.Popen(
        [sys.executable, "-c", worker_code, str(ROOT_DIR), payload],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )


def _wait_file(path: Path, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            return True
        time.sleep(0.02)
    return False


class TestP110McpOverlay(unittest.TestCase):
    def setUp(self) -> None:
        self._state_td = tempfile.TemporaryDirectory(prefix="modot-p110-state-")
        self._old_state_env = os.environ.get("MODOT_OVERLAY_STATE_DIR")
        os.environ["MODOT_OVERLAY_STATE_DIR"] = self._state_td.name
        self._old_harness_git = os.environ.get("HARNESS_GIT")
        git_bin = _find_git_bin()
        if git_bin and not self._old_harness_git:
            os.environ["HARNESS_GIT"] = git_bin

    def tearDown(self) -> None:
        if self._old_state_env is None:
            os.environ.pop("MODOT_OVERLAY_STATE_DIR", None)
        else:
            os.environ["MODOT_OVERLAY_STATE_DIR"] = self._old_state_env
        if self._old_harness_git is None:
            os.environ.pop("HARNESS_GIT", None)
        else:
            os.environ["HARNESS_GIT"] = self._old_harness_git
        self._state_td.cleanup()

    def test_01_shared_mcp_disjoint_a_first_and_b_first_preserves_original_bytes(self) -> None:
        orig_text = (
            '{\n'
            '    "customKeep":   "orig-value",\n'
            '    "mcpServers": {\n'
            '        "userSrv": {"command": "echo", "args": ["hi"]}\n'
            '    }\n'
            '}\n'
        )
        orig_bytes = orig_text.encode("utf-8")

        # 1A: A exits first, then B exits
        with tempfile.TemporaryDirectory(prefix="modot-p110-afirst-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            cfg.write_bytes(orig_bytes)

            cleanup_a = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testA": "A"})
            cleanup_b = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testB": "B"})
            self.assertIsNotNone(cleanup_a)
            self.assertIsNotNone(cleanup_b)

            # T1: after A+B prepare
            t1 = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(t1["customKeep"], "orig-value")
            self.assertEqual(t1["testA"], "A")
            self.assertEqual(t1["testB"], "B")
            self.assertIn("userSrv", t1["mcpServers"])

            # T2: after cleanupA (B MUST remain intact, A MUST be gone)
            cleanup_a()
            t2 = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(t2["customKeep"], "orig-value")
            self.assertNotIn("testA", t2)
            self.assertEqual(t2["testB"], "B")
            self.assertIn("userSrv", t2["mcpServers"])

            # Idempotent second call to cleanupA must not touch B
            cleanup_a()
            t2_again = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(t2_again["testB"], "B")

            # T3: after cleanupB (exact original raw bytes restored verbatim)
            cleanup_b()
            self.assertEqual(cfg.read_bytes(), orig_bytes)
            cleanup_b()  # idempotent
            self.assertEqual(cfg.read_bytes(), orig_bytes)

        # 1B: B exits first, then A exits
        with tempfile.TemporaryDirectory(prefix="modot-p110-bfirst-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            cfg.write_bytes(orig_bytes)

            cleanup_a = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testA": "A"})
            cleanup_b = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testB": "B"})
            self.assertIsNotNone(cleanup_a)
            self.assertIsNotNone(cleanup_b)

            cleanup_b()
            t2 = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(t2["customKeep"], "orig-value")
            self.assertEqual(t2["testA"], "A")
            self.assertNotIn("testB", t2)

            cleanup_a()
            self.assertEqual(cfg.read_bytes(), orig_bytes)

    def test_02_originally_absent_file_and_nested_parent_dir(self) -> None:
        # Top-level .mcp.json absent initially: A exits first -> B survives -> B exits -> file deleted
        with tempfile.TemporaryDirectory(prefix="modot-p110-absent-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            cleanup_a = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testA": "A"})
            cleanup_b = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testB": "B"})
            self.assertTrue(cfg.is_file())

            cleanup_a()
            self.assertTrue(cfg.is_file(), "A exiting must not delete file while B is active")
            t2 = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(t2, {"testB": "B"})

            cleanup_b()
            self.assertFalse(cfg.exists(), "file must be removed when last lease ends")

        # Nested .cursor/mcp.json when .cursor did NOT exist
        with tempfile.TemporaryDirectory(prefix="modot-p110-nested-") as td:
            root = Path(td)
            cfg = root / ".cursor" / "mcp.json"
            cleanup_a = AGY.prepare_workspace_json_overlay(root, ".cursor/mcp.json", {"testA": "A"})
            cleanup_b = AGY.prepare_workspace_json_overlay(root, ".cursor/mcp.json", {"testB": "B"})
            cleanup_a()
            self.assertTrue(cfg.is_file())
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8")), {"testB": "B"})
            cleanup_b()
            self.assertFalse(cfg.exists())
            self.assertFalse((root / ".cursor").exists())

        # Nested .cursor/mcp.json when .cursor ALREADY existed with sibling file
        with tempfile.TemporaryDirectory(prefix="modot-p110-nested-keep-") as td:
            root = Path(td)
            (root / ".cursor").mkdir()
            sibling = root / ".cursor" / "rules.md"
            sibling.write_text("keep\n", encoding="utf-8")
            cleanup = AGY.prepare_workspace_json_overlay(root, ".cursor/mcp.json", {"testA": "A"})
            cleanup()
            self.assertFalse((root / ".cursor" / "mcp.json").exists())
            self.assertTrue(sibling.is_file())

    def test_03_cross_engine_and_same_engine_real_adapters(self) -> None:
        orig_bytes = b'{\n  "mcpServers": {\n    "userSrv": {"command": "echo"}\n  }\n}\n'

        cases = [
            (GROK.GrokAdapter, QODER.QoderAdapter, ".mcp.json"),
            (QODER.QoderAdapter, GROK.GrokAdapter, ".mcp.json"),
            (AGY.AgyAdapter, AGY.AgyAdapter, ".agents/mcp_config.json"),
            (CURSOR.CursorAdapter, CURSOR.CursorAdapter, ".cursor/mcp.json"),
            (GEMINI.GeminiAdapter, GEMINI.GeminiAdapter, ".gemini/settings.json"),
            (QWEN.QwenAdapter, QWEN.QwenAdapter, ".qwen/settings.json"),
        ]
        for first, second, rel in cases:
            with self.subTest(first=first, second=second), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                cfg = root / rel
                cfg.parent.mkdir(parents=True, exist_ok=True)
                cfg.write_bytes(orig_bytes)
                hooks_a, hooks_b, temps = [], [], []
                queued = threading.Event()
                def build(adapter, token, hooks):
                    adapter().build_command(
                        "fake", prompt="hello", cwd=str(root), effort="high",
                        mcp_bridge_cmd=["python", "-m", "loop.modot_mcp_server"],
                        mcp_bridge_env={"MODOT_MCP_TOKEN": "fake-" + token, "MODOT_CONVERSATION_ID": token},
                        cleanup_hooks=hooks, temp_files=temps,
                    )
                def read(expected):
                    obj = json.loads(cfg.read_text(encoding="utf-8"))
                    self.assertIn("userSrv", obj["mcpServers"])
                    env = obj["mcpServers"]["modot"]["env"]
                    self.assertEqual(env["MODOT_CONVERSATION_ID"], expected)
                    self.assertEqual(env["MODOT_MCP_TOKEN"], "fake-" + expected)
                def next_command():
                    with AGY.overlay_wait_controls(queued.set, time.monotonic() + 5):
                        build(second, "B", hooks_b)
                with ThreadPoolExecutor(1) as pool:
                    try:
                        build(first, "A", hooks_a)
                        task = pool.submit(next_command)
                        self.assertTrue(queued.wait(3))
                        read("A")  # A first loads its config after B tries to enter
                        time.sleep(0.12)
                        self.assertFalse(task.done())
                        read("A")  # and re-reads before release
                        for hook in reversed(hooks_a):
                            hook()
                        task.result(4)
                        read("B")
                        for hook in reversed(hooks_b):
                            hook()
                        self.assertEqual(cfg.read_bytes(), orig_bytes)
                    finally:
                        for hook in hooks_a + hooks_b:
                            hook()
                        for temp in temps:
                            temp.unlink(missing_ok=True)

    def test_cancel_wait_keeps_original_session(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / ".mcp.json"
            release = AGY.prepare_workspace_json_overlay(td, ".mcp.json", {"a": "first"})
            try:
                with self.assertRaisesRegex(RuntimeError, "租约"):
                    AGY.prepare_workspace_json_overlay(td, ".mcp.json", {"a": "second"})
                for deadline in (time.monotonic() + 1, None):
                    # Bound a broken no-deadline implementation without masking a second poll.
                    polls = mock.Mock(side_effect=[False, True])
                    with self.subTest(deadline=deadline), AGY.overlay_wait_controls(polls, deadline):
                        with self.assertRaisesRegex(RuntimeError, "租约"):
                            AGY.prepare_workspace_json_overlay(td, ".mcp.json", {"a": "second"})
                        self.assertEqual(polls.call_count, 1)

                waiting = threading.Event()
                cancel = threading.Event()
                def contender():
                    polls = 0

                    def stopped():
                        nonlocal polls
                        polls += 1
                        if polls > 1:
                            waiting.set()
                        return cancel.is_set()

                    with AGY.overlay_wait_controls(stopped, time.monotonic() + 5):
                        AGY.prepare_workspace_json_overlay(td, ".mcp.json", {"a": "second"})
                with ThreadPoolExecutor(1) as pool:
                    task = pool.submit(contender)
                    self.assertTrue(waiting.wait(3))
                    cancel.set()
                    with self.assertRaises(AGY.OverlayWaitStopped) as stopped:
                        task.result(3)
                    self.assertFalse(stopped.exception.timed_out)
                self.assertEqual(json.loads(config.read_text(encoding="utf-8")), {"a": "first"})
            finally:
                release()
            self.assertFalse(config.exists())

    def test_04_two_independent_processes_a_first_and_b_first(self) -> None:
        orig_bytes = b'{\n    "customKeep":   "two-proc-orig"\n}\n'
        for exit_order in ("A_first", "B_first"):
            with tempfile.TemporaryDirectory(prefix=f"modot-p110-2proc-{exit_order}-") as td:
                root = Path(td)
                sig_dir = Path(td) / "_signals"
                sig_dir.mkdir()
                cfg = root / ".mcp.json"
                cfg.write_bytes(orig_bytes)

                p_a = _spawn_overlay_worker(
                    root, ".mcp.json", {"testA": "from-proc-A"},
                    ready_file=sig_dir / "a.ready",
                    release_file=sig_dir / "a.go",
                    done_file=sig_dir / "a.done",
                )
                p_b = None
                try:
                    self.assertTrue(_wait_file(sig_dir / "a.ready"), "proc A did not become ready")
                    p_b = _spawn_overlay_worker(
                        root, ".mcp.json", {"testB": "from-proc-B"},
                        ready_file=sig_dir / "b.ready",
                        release_file=sig_dir / "b.go",
                        done_file=sig_dir / "b.done",
                    )
                    self.assertTrue(_wait_file(sig_dir / "b.ready"), "proc B did not become ready")

                    t1 = json.loads(cfg.read_text(encoding="utf-8"))
                    self.assertEqual(t1["testA"], "from-proc-A")
                    self.assertEqual(t1["testB"], "from-proc-B")

                    if exit_order == "A_first":
                        (sig_dir / "a.go").write_text("1", encoding="utf-8")
                        self.assertTrue(_wait_file(sig_dir / "a.done"))
                        p_a.wait(timeout=10)
                        t2 = json.loads(cfg.read_text(encoding="utf-8"))
                        self.assertNotIn("testA", t2)
                        self.assertEqual(t2["testB"], "from-proc-B")

                        (sig_dir / "b.go").write_text("1", encoding="utf-8")
                        self.assertTrue(_wait_file(sig_dir / "b.done"))
                        p_b.wait(timeout=10)
                    else:
                        (sig_dir / "b.go").write_text("1", encoding="utf-8")
                        self.assertTrue(_wait_file(sig_dir / "b.done"))
                        p_b.wait(timeout=10)
                        t2 = json.loads(cfg.read_text(encoding="utf-8"))
                        self.assertEqual(t2["testA"], "from-proc-A")
                        self.assertNotIn("testB", t2)

                        (sig_dir / "a.go").write_text("1", encoding="utf-8")
                        self.assertTrue(_wait_file(sig_dir / "a.done"))
                        p_a.wait(timeout=10)

                    self.assertEqual(cfg.read_bytes(), orig_bytes)
                finally:
                    for proc in (p_a, p_b):
                        if proc is not None and proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=5)

        # Cross-engine 2-process: Grok proc + Qoder proc on same dir
        with tempfile.TemporaryDirectory(prefix="modot-p110-2proc-gq-") as td:
            root = Path(td)
            sig_dir = Path(td) / "_signals"
            sig_dir.mkdir()
            cfg = root / ".mcp.json"
            cfg.write_bytes(orig_bytes)

            p_g = _spawn_overlay_worker(
                root, ".mcp.json", {},
                ready_file=sig_dir / "g.ready",
                release_file=sig_dir / "g.go",
                done_file=sig_dir / "g.done",
                adapter_mode="grok",
                token="fake-2proc-grok",
            )
            p_q = None
            try:
                self.assertTrue(_wait_file(sig_dir / "g.ready"))
                p_q = _spawn_overlay_worker(
                    root, ".mcp.json", {},
                    ready_file=sig_dir / "q.ready",
                    release_file=sig_dir / "q.go",
                    done_file=sig_dir / "q.done",
                    adapter_mode="qoder",
                    token="fake-2proc-qoder",
                )
                self.assertTrue(_wait_file(sig_dir / "q.attempt"))
                self.assertFalse(_wait_file(sig_dir / "q.ready", timeout=0.3))
                self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]["modot"]["env"]["MODOT_MCP_TOKEN"],
                                 "fake-2proc-grok")
                (sig_dir / "g.go").write_text("1", encoding="utf-8")
                self.assertTrue(_wait_file(sig_dir / "g.done"))
                self.assertTrue(_wait_file(sig_dir / "q.ready"))
                p_g.wait(timeout=10)
                t2 = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertEqual(t2["mcpServers"]["modot"]["env"]["MODOT_MCP_TOKEN"], "fake-2proc-qoder")

                (sig_dir / "q.go").write_text("1", encoding="utf-8")
                self.assertTrue(_wait_file(sig_dir / "q.done"))
                p_q.wait(timeout=10)
                self.assertEqual(cfg.read_bytes(), orig_bytes)
            finally:
                for proc in (p_g, p_q):
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)

    def test_05_user_edits_and_additions_preserved_on_cleanup(self) -> None:
        # 5A: User adds userAdded and modifies customKeep during single overlay
        with tempfile.TemporaryDirectory(prefix="modot-p110-useredit-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            cfg.write_text('{"customKeep": "orig"}\n', encoding="utf-8")

            cleanup = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testA": "A"})
            cur = json.loads(cfg.read_text(encoding="utf-8"))
            cur["userAdded"] = "keep-me"
            cur["customKeep"] = "user-edited"
            cfg.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")

            cleanup()
            after = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(after, {"customKeep": "user-edited", "userAdded": "keep-me"})

        # 5B: User edits between overlapping leases A and B
        with tempfile.TemporaryDirectory(prefix="modot-p110-useredit-overlap-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            cfg.write_text('{"customKeep": "orig"}\n', encoding="utf-8")

            cleanup_a = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testA": "A"})
            cur = json.loads(cfg.read_text(encoding="utf-8"))
            cur["userAdded"] = "v1"
            cfg.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")

            cleanup_b = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testB": "B"})
            cleanup_a()
            mid = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(mid["userAdded"], "v1")
            self.assertEqual(mid["testB"], "B")
            self.assertNotIn("testA", mid)

            # Second user edit while B is still active
            mid["customKeep"] = "v2"
            cfg.write_text(json.dumps(mid, indent=2) + "\n", encoding="utf-8")
            cleanup_b()
            final = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(final, {"customKeep": "v2", "userAdded": "v1"})

        # 5C: User modifies an injected key itself -> ownership ambiguous -> preserve user's value
        with tempfile.TemporaryDirectory(prefix="modot-p110-useroverride-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            cfg.write_text('{"customKeep": "orig"}\n', encoding="utf-8")

            cleanup = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testA": "A", "testB": "B"})
            cur = json.loads(cfg.read_text(encoding="utf-8"))
            cur["testA"] = "user-override"
            cfg.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")

            cleanup()
            after = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(after.get("testA"), "user-override")
            self.assertNotIn("testB", after)
            self.assertEqual(after.get("customKeep"), "orig")

        # 5D: Originally absent file, user adds userAdded while overlay active -> file MUST stay
        with tempfile.TemporaryDirectory(prefix="modot-p110-absent-useradd-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            cleanup = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testA": "A"})
            cur = json.loads(cfg.read_text(encoding="utf-8"))
            cur["userAdded"] = "mine"
            cfg.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")
            cleanup()
            self.assertTrue(cfg.is_file())
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8")), {"userAdded": "mine"})

        # 5E: Original file had user's own mcpServers.modot + user adds userAdded during overlay
        with tempfile.TemporaryDirectory(prefix="modot-p110-orig-modot-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            orig_modot = {"command": "my-custom-modot", "args": ["--mine"]}
            cfg.write_text(json.dumps({"mcpServers": {"modot": orig_modot}}, indent=2) + "\n", encoding="utf-8")
            cleanup = AGY.prepare_workspace_json_overlay(
                root, ".mcp.json",
                {"mcpServers": {"modot": {"command": "python", "args": ["-m", "loop.modot_mcp_server"], "env": {"MODOT_MCP_TOKEN": "fake-t"}}}},
            )
            cur = json.loads(cfg.read_text(encoding="utf-8"))
            cur["userAdded"] = "keep"
            cfg.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")
            cleanup()
            after = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(after["userAdded"], "keep")
            self.assertEqual(after["mcpServers"]["modot"], orig_modot)

    def test_06_user_deletes_file_no_resurrection(self) -> None:
        # Single lease
        with tempfile.TemporaryDirectory(prefix="modot-p110-del-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            cfg.write_text('{"customKeep": "orig"}\n', encoding="utf-8")

            cleanup = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testA": "A"})
            cfg.unlink()
            self.assertFalse(cfg.exists())

            cleanup()
            self.assertFalse(cfg.exists(), "cleanup MUST NOT resurrect a file deleted by user")

        # Overlapping leases A + B, user deletes while both active
        with tempfile.TemporaryDirectory(prefix="modot-p110-del-overlap-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            cfg.write_text('{"customKeep": "orig"}\n', encoding="utf-8")

            cleanup_a = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testA": "A"})
            cleanup_b = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testB": "B"})
            cfg.unlink()
            cleanup_a()
            self.assertFalse(cfg.exists())
            cleanup_b()
            self.assertFalse(cfg.exists())

        # User deletes and writes brand-new formatted JSON with no injected keys
        with tempfile.TemporaryDirectory(prefix="modot-p110-recreate-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            cfg.write_text('{"customKeep": "orig"}\n', encoding="utf-8")

            cleanup = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testA": "A"})
            brand_new = b'{\n    "brandNew":   123\n}\n'
            cfg.unlink()
            cfg.write_bytes(brand_new)
            cleanup()
            self.assertEqual(cfg.read_bytes(), brand_new)

    def test_07_external_replace_malformed_or_non_object_preserved_with_warning(self) -> None:
        # 7A: Replaced with malformed JSON during overlay
        with tempfile.TemporaryDirectory(prefix="modot-p110-malformed-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            cfg.write_text('{"customKeep": "orig"}\n', encoding="utf-8")

            cleanup = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testA": "A"})
            malformed_bytes = b"{ broken json ::: not valid !!!\n"
            cfg.write_bytes(malformed_bytes)

            cleanup()
            self.assertEqual(cfg.read_bytes(), malformed_bytes, "malformed user data must not be destroyed")
            if hasattr(AGY, "get_overlay_conflicts"):
                conflicts = AGY.get_overlay_conflicts(root, ".mcp.json")
                self.assertTrue(len(conflicts) >= 1, "expected recorded conflict warning for malformed replacement")

        # 7B: Replaced with valid non-object JSON (array) during overlay
        with tempfile.TemporaryDirectory(prefix="modot-p110-nonobj-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            cfg.write_text('{"customKeep": "orig"}\n', encoding="utf-8")

            cleanup = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testA": "A"})
            arr_bytes = b'[1, 2, 3]\n'
            cfg.write_bytes(arr_bytes)
            cleanup()
            self.assertEqual(cfg.read_bytes(), arr_bytes)

        # 7C: File ALREADY malformed BEFORE prepare -> must not overwrite
        with tempfile.TemporaryDirectory(prefix="modot-p110-pre-malformed-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            pre_malformed = b"// jsonc comment\n{ not strict json }\n"
            cfg.write_bytes(pre_malformed)
            cleanup = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"testA": "A"})
            self.assertEqual(cfg.read_bytes(), pre_malformed)
            if cleanup is not None:
                cleanup()
            self.assertEqual(cfg.read_bytes(), pre_malformed)

    def test_08_simulated_crash_recovery_distinguishes_live_vs_stale_lease(self) -> None:
        orig_bytes = b'{\n    "customKeep":   "crash-orig"\n}\n'

        # 8A: Crashed child C1 + Live child L2 + New task T3 + unrelated file
        with tempfile.TemporaryDirectory(prefix="modot-p110-crash-") as td:
            root = Path(td)
            sig_dir = Path(td) / "_signals"
            sig_dir.mkdir()
            cfg = root / ".mcp.json"
            cfg.write_bytes(orig_bytes)
            unrelated = root / "unrelated.json"
            unrelated.write_text('{"untouched": true}\n', encoding="utf-8")

            p_live = _spawn_overlay_worker(
                root, ".mcp.json", {"liveKey": "L2"},
                ready_file=sig_dir / "live.ready",
                release_file=sig_dir / "live.go",
                done_file=sig_dir / "live.done",
            )
            p_crash = None
            try:
                self.assertTrue(_wait_file(sig_dir / "live.ready"))
                p_crash = _spawn_overlay_worker(
                    root, ".mcp.json", {"crashedKey": "C1"},
                    ready_file=sig_dir / "crash.ready",
                    release_file=sig_dir / "crash.go",
                    done_file=sig_dir / "crash.done",
                )
                self.assertTrue(_wait_file(sig_dir / "crash.ready"))

                # Confirm both keys are present before killing our temp child
                before_kill = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertEqual(before_kill["liveKey"], "L2")
                self.assertEqual(before_kill["crashedKey"], "C1")

                # Terminate ONLY our temporary child C1 (simulating abrupt crash)
                p_crash.kill()
                p_crash.wait(timeout=10)

                # Launch a new task T3 on the same temp directory
                cleanup_t3 = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"newKey": "T3"})
                self.assertIsNotNone(cleanup_t3)
                after_t3_prep = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertNotIn("crashedKey", after_t3_prep, "stale crashed lease must be pruned")
                self.assertEqual(after_t3_prep["liveKey"], "L2", "live holder must NOT be harmed")
                self.assertEqual(after_t3_prep["newKey"], "T3")
                self.assertEqual(unrelated.read_text(encoding="utf-8"), '{"untouched": true}\n')

                # Release live holder L2, then finish T3
                (sig_dir / "live.go").write_text("1", encoding="utf-8")
                self.assertTrue(_wait_file(sig_dir / "live.done"))
                p_live.wait(timeout=10)

                mid = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertNotIn("liveKey", mid)
                self.assertEqual(mid["newKey"], "T3")

                cleanup_t3()
                self.assertEqual(cfg.read_bytes(), orig_bytes)
                self.assertEqual(unrelated.read_text(encoding="utf-8"), '{"untouched": true}\n')
            finally:
                for proc in (p_crash, p_live):
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)

        # 8B: Crash when file was originally absent + new task cleans up cleanly
        with tempfile.TemporaryDirectory(prefix="modot-p110-crash-absent-") as td:
            root = Path(td)
            sig_dir = Path(td) / "_signals"
            sig_dir.mkdir()
            cfg = root / ".mcp.json"

            p_crash = _spawn_overlay_worker(
                root, ".mcp.json", {"crashedKey": "C1"},
                ready_file=sig_dir / "crash.ready",
                release_file=sig_dir / "crash.go",
                done_file=sig_dir / "crash.done",
            )
            try:
                self.assertTrue(_wait_file(sig_dir / "crash.ready"))
                p_crash.kill()
                p_crash.wait(timeout=10)
            finally:
                if p_crash.poll() is None:
                    p_crash.kill()
                    p_crash.wait(timeout=5)

            cleanup_t2 = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"newKey": "T2"})
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8")), {"newKey": "T2"})
            cleanup_t2()
            self.assertFalse(cfg.exists())

        # 8C: Crash + user edits file after crash + new task preserves user edit while stripping crashedKey
        with tempfile.TemporaryDirectory(prefix="modot-p110-crash-useredit-") as td:
            root = Path(td)
            sig_dir = Path(td) / "_signals"
            sig_dir.mkdir()
            cfg = root / ".mcp.json"
            cfg.write_text('{"customKeep": "orig"}\n', encoding="utf-8")

            p_crash = _spawn_overlay_worker(
                root, ".mcp.json", {"crashedKey": "C1"},
                ready_file=sig_dir / "crash.ready",
                release_file=sig_dir / "crash.go",
                done_file=sig_dir / "crash.done",
            )
            try:
                self.assertTrue(_wait_file(sig_dir / "crash.ready"))
                p_crash.kill()
                p_crash.wait(timeout=10)
            finally:
                if p_crash.poll() is None:
                    p_crash.kill()
                    p_crash.wait(timeout=5)

            cur = json.loads(cfg.read_text(encoding="utf-8"))
            cur["userAfterCrash"] = "saved"
            cfg.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")

            cleanup_t2 = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"newKey": "T2"})
            mid = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertNotIn("crashedKey", mid)
            self.assertEqual(mid["userAfterCrash"], "saved")
            self.assertEqual(mid["newKey"], "T2")
            cleanup_t2()
            final = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(final, {"customKeep": "orig", "userAfterCrash": "saved"})

    def test_09_concurrent_different_dirs_and_same_dir_no_deadlock(self) -> None:
        # 9A: Holding _agy_workspace_lock on dir1 must NOT block dir2!
        with tempfile.TemporaryDirectory(prefix="modot-p110-dir1-") as td1, \
             tempfile.TemporaryDirectory(prefix="modot-p110-dir2-") as td2:
            root1, root2 = Path(td1), Path(td2)
            lock1 = AGY._agy_workspace_lock(root1)
            dir2_done = threading.Event()
            dir2_err: list[BaseException] = []

            def _run_dir2() -> None:
                try:
                    hk = AGY.prepare_workspace_json_overlay(root2, ".mcp.json", {"k2": "v2"})
                    self.assertIsNotNone(hk)
                    hk()
                except BaseException as exc:
                    dir2_err.append(exc)
                finally:
                    dir2_done.set()

            lock1.acquire()
            try:
                t = threading.Thread(target=_run_dir2, daemon=True)
                t.start()
                self.assertTrue(dir2_done.wait(timeout=3.0), "different directory must run concurrently without deadlock")
                self.assertEqual(dir2_err, [])
            finally:
                lock1.release()

        # 9B: Concurrent threads on the SAME directory (both prepare/cleanup overlapping) never deadlock
        with tempfile.TemporaryDirectory(prefix="modot-p110-samedir-conc-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            orig_bytes = b'{"base": true}\n'
            cfg.write_bytes(orig_bytes)

            barrier = threading.Barrier(4)
            errors: list[BaseException] = []

            def _worker(idx: int) -> None:
                try:
                    hk = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {f"w{idx}": idx})
                    self.assertIsNotNone(hk)
                    barrier.wait(timeout=5.0)
                    data = json.loads(cfg.read_text(encoding="utf-8"))
                    self.assertEqual(data.get(f"w{idx}"), idx)
                    barrier.wait(timeout=5.0)
                    hk()
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)
                self.assertFalse(t.is_alive(), "same-dir worker thread deadlocked")
            self.assertEqual(errors, [])
            self.assertEqual(cfg.read_bytes(), orig_bytes)

    def test_10_workspace_diff_filters_ephemeral_only_and_shows_genuine_user_edits(self) -> None:
        # 10A: Non-Git fs snapshot mode
        with tempfile.TemporaryDirectory(prefix="modot-p110-diff-fs-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            cfg.write_text('{"customKeep": "orig"}\n', encoding="utf-8")

            before = WD.snapshot_workspace_files(root)
            hk = GROK._prepare_grok_workspace_mcp(
                str(root),
                ["python", "-m", "loop.modot_mcp_server"],
                {"MODOT_MCP_TOKEN": "fake-diff-tok"},
            )
            after_eph = WD.snapshot_workspace_files(root)
            diff_eph = WD.diff_workspace_snapshots(before, after_eph, root)
            self.assertEqual(diff_eph["filesChanged"], 0, f"ephemeral-only overlay must be filtered: {diff_eph}")

            # Now user makes a genuine edit while overlay is STILL active
            cur = json.loads(cfg.read_text(encoding="utf-8"))
            cur["userAdded"] = "real-config"
            cfg.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")
            after_user = WD.snapshot_workspace_files(root)
            diff_user = WD.diff_workspace_snapshots(before, after_user, root)
            changed_paths = [f["path"] for f in diff_user["files"]]
            self.assertIn(".mcp.json", changed_paths, f"genuine user edit must stay visible: {diff_user}")

            # After cleanup, user edit remains visible
            hk()
            after_clean = WD.snapshot_workspace_files(root)
            diff_clean = WD.diff_workspace_snapshots(before, after_clean, root)
            self.assertIn(".mcp.json", [f["path"] for f in diff_clean["files"]])

        # 10B: Git mode (snapshot diff + collect_worktree_diff + no permanent .git/info/exclude leak)
        if _find_git_bin():
            with tempfile.TemporaryDirectory(prefix="modot-p110-diff-git-") as td:
                root = Path(td)
                _init_git_repo(root)
                cfg = root / ".mcp.json"

                # Ephemeral-only on originally-absent .mcp.json -> filtered
                hk = GROK._prepare_grok_workspace_mcp(
                    str(root),
                    ["python", "-m", "loop.modot_mcp_server"],
                    {"MODOT_MCP_TOKEN": "fake-git-tok"},
                )
                wdiff_eph = WD.collect_worktree_diff(root)
                self.assertEqual(wdiff_eph["filesChanged"], 0, wdiff_eph)
                hk()
                self.assertFalse(cfg.exists())

                # After cleanup, user creates genuine .mcp.json -> MUST NOT be permanently excluded!
                cfg.write_text('{"mcpServers": {"myLocal": {"command": "node"}}}\n', encoding="utf-8")
                wdiff_user_new = WD.collect_worktree_diff(root)
                self.assertIn(
                    ".mcp.json",
                    [f["path"] for f in wdiff_user_new["files"]],
                    f"genuine user .mcp.json must not be permanently hidden by .git/info/exclude: {wdiff_user_new}",
                )

                # Commit .mcp.json, then test overlay + user edit + user delete on tracked .mcp.json
                _run_git(root, "add", ".mcp.json")
                _run_git(root, "commit", "-m", "add mcp.json")

                before_g = WD.snapshot_workspace_files(root)
                hk2 = GROK._prepare_grok_workspace_mcp(
                    str(root),
                    ["python", "-m", "loop.modot_mcp_server"],
                    {"MODOT_MCP_TOKEN": "fake-git-tok-2"},
                )
                wdiff_tracked_eph = WD.collect_worktree_diff(root)
                self.assertEqual(wdiff_tracked_eph["filesChanged"], 0, wdiff_tracked_eph)

                # User edits tracked .mcp.json while overlay active
                cur = json.loads(cfg.read_text(encoding="utf-8"))
                cur["userAdded"] = "tracked-edit"
                cfg.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")
                wdiff_tracked_edit = WD.collect_worktree_diff(root)
                self.assertIn(
                    ".mcp.json",
                    [f["path"] for f in wdiff_tracked_edit["files"]],
                    f"genuine edit to tracked .mcp.json must stay visible: {wdiff_tracked_edit}",
                )
                after_g = WD.snapshot_workspace_files(root)
                sdiff_tracked_edit = WD.diff_workspace_snapshots(before_g, after_g, root)
                self.assertIn(".mcp.json", [f["path"] for f in sdiff_tracked_edit["files"]])

                hk2()
                self.assertEqual(
                    json.loads(cfg.read_text(encoding="utf-8")),
                    {"mcpServers": {"myLocal": {"command": "node"}}, "userAdded": "tracked-edit"},
                )

                # User deletes tracked .mcp.json while overlay active -> visible in diff & not resurrected!
                _run_git(root, "checkout", "--", ".mcp.json")
                before_del = WD.snapshot_workspace_files(root)
                hk3 = GROK._prepare_grok_workspace_mcp(
                    str(root),
                    ["python", "-m", "loop.modot_mcp_server"],
                    {"MODOT_MCP_TOKEN": "fake-git-tok-3"},
                )
                cfg.unlink()
                wdiff_del = WD.collect_worktree_diff(root)
                self.assertIn(".mcp.json", [f["path"] for f in wdiff_del["files"]], wdiff_del)
                after_del = WD.snapshot_workspace_files(root)
                sdiff_del = WD.diff_workspace_snapshots(before_del, after_del, root)
                self.assertIn(".mcp.json", [f["path"] for f in sdiff_del["files"]], sdiff_del)
                hk3()
                self.assertFalse(cfg.exists())

                # Pre-existing user entry in .git/info/exclude must NOT be removed on cleanup
                excl = root / ".git" / "info" / "exclude"
                excl.parent.mkdir(parents=True, exist_ok=True)
                excl.write_text("# user rules\n.mcp.json\n", encoding="utf-8")
                hk4 = GROK._prepare_grok_workspace_mcp(
                    str(root),
                    ["python", "-m", "loop.modot_mcp_server"],
                    {"MODOT_MCP_TOKEN": "fake-git-tok-4"},
                )
                hk4()
                self.assertIn(".mcp.json", excl.read_text(encoding="utf-8").splitlines())

        # 10C: Gemini & Qwen _modotEphemeral overlays (ephemeral-only filtered, genuine user edit visible)
        for label, cls, rel_cfg in (
            ("gemini", GEMINI.GeminiAdapter, ".gemini/settings.json"),
            ("qwen", QWEN.QwenAdapter, ".qwen/settings.json"),
        ):
            with tempfile.TemporaryDirectory(prefix=f"modot-p110-diff-{label}-") as td:
                root = Path(td)
                cfg = root / rel_cfg
                cfg.parent.mkdir(parents=True, exist_ok=True)
                cfg.write_text('{"theme": "dark"}\n', encoding="utf-8")
                before = WD.snapshot_workspace_files(root)
                hooks = []
                cls().build_command(
                    f"fake-{label}", prompt="hi", cwd=str(root), effort="high",
                    mcp_bridge_cmd=["python", "-m", "loop.modot_mcp_server"],
                    mcp_bridge_env={"MODOT_MCP_TOKEN": f"fake-{label}-tok"},
                    cleanup_hooks=hooks,
                )
                after_eph = WD.snapshot_workspace_files(root)
                diff_eph = WD.diff_workspace_snapshots(before, after_eph, root)
                self.assertEqual(diff_eph["filesChanged"], 0, f"{label} ephemeral-only must be filtered: {diff_eph}")

                cur = json.loads(cfg.read_text(encoding="utf-8"))
                cur["theme"] = "light"
                cfg.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")
                after_user = WD.snapshot_workspace_files(root)
                diff_user = WD.diff_workspace_snapshots(before, after_user, root)
                self.assertIn(rel_cfg, [f["path"] for f in diff_user["files"]], f"{label} genuine edit must stay visible")

                for h in reversed(hooks):
                    h()
                self.assertEqual(json.loads(cfg.read_text(encoding="utf-8")), {"theme": "light"})

    def test_11_pid_reuse_and_wrong_create_time_treated_as_stale(self) -> None:
        with tempfile.TemporaryDirectory(prefix="modot-p110-pidreuse-") as td:
            root = Path(td)
            cfg = root / ".mcp.json"
            orig_bytes = b'{"customKeep": "orig"}\n'
            cfg.write_bytes(orig_bytes)

            # Simulate a leftover state file whose PID equals our current PID (OS PID reuse!)
            # but with a different processToken and mismatched createTime -> MUST be treated as stale!
            state_dir = Path(os.environ["MODOT_OVERLAY_STATE_DIR"])
            target_key = AGY._overlay_target_key(cfg)
            stale_rendered = b'{\n  "customKeep": "orig",\n  "staleKey": "dead"\n}\n'
            cfg.write_bytes(stale_rendered)
            fake_state = {
                "version": 1,
                "targetPath": AGY._canonical_overlay_target(cfg),
                "orig": {
                    "dirExisted": True,
                    "fileExisted": True,
                    "rawBase64": "eyJjdXN0b21LZWVwIjogIm9yaWcifQo=",
                    "rawSha256": AGY._sha256_bytes(orig_bytes),
                },
                "baseObj": {"customKeep": "orig"},
                "userModified": False,
                "userDeleted": False,
                "leases": [
                    {
                        "leaseId": "stale-reused-pid-lease",
                        "createdAt": time.time() - 60,
                        "pid": os.getpid(),
                        "createTime": 1,  # impossible create time
                        "processToken": "different-dead-process-token",
                        "holdFile": "",
                        "patch": {"staleKey": "dead"},
                    }
                ],
                "lastRendered": {
                    "rawSha256": AGY._sha256_bytes(stale_rendered),
                    "baseObj": {"customKeep": "orig"},
                    "injected": {"staleKey": "dead"},
                },
            }
            (state_dir / f"{target_key}.state.json").write_text(json.dumps(fake_state), encoding="utf-8")

            hk = AGY.prepare_workspace_json_overlay(root, ".mcp.json", {"freshKey": "alive"})
            self.assertIsNotNone(hk)
            mid = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertNotIn("staleKey", mid, "PID-reused stale lease must be pruned")
            self.assertEqual(mid["freshKey"], "alive")
            hk()
            self.assertEqual(cfg.read_bytes(), orig_bytes)


class TestAgyWarmOverlay(unittest.TestCase):
    """Run a real local stream-json child, then send an ACP or single-shot request in its cwd."""

    def setUp(self):
        from loop import cli_engines as CE, cli_warm_pool as CWP
        from tools.test_p0_warm_turn_dedup import _make_py_shim

        self.ce = CE
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="modot-r2-")))
        self.work = tmp / "work"
        self.cfg = self.work / ".agents/mcp_config.json"
        self.cfg.parent.mkdir(parents=True)
        self.original = b'{"mine":  7}\n'
        self.cfg.write_bytes(self.original)
        self.enterContext(mock.patch.dict(os.environ, {
            "MODOT_OVERLAY_STATE_DIR": str(tmp / "state"),
            "HARNESS_CLI_ENGINES": str(tmp / "engines.json"),
            "MODOT_CLI_WARM_DISABLED": "0", "MODOT_AGY_WARM_DISABLED": "0",
            "MODOT_AGY_WARM": "1", "MODOT_CLI_ACP_ASK_DISABLED": "0",
        }))
        self.exe = str(_make_py_shim(tmp, "local_agy", r"""
import json, sys
from pathlib import Path

def read_run():
    cfg = json.loads(Path(".agents/mcp_config.json").read_text(encoding="utf-8"))
    return cfg["mcpServers"]["modot"]["env"]["MODOT_RUN_ID"]

def reply():
    print(json.dumps({"event": "result", "result": {
        "status": "SUCCESS", "response": read_run(), "conversation_id": "remote-A",
    }}), flush=True)

if "acp" in sys.argv:
    for raw in sys.stdin:
        req = json.loads(raw)
        result = {"protocolVersion": 1, "sessionId": "acp-A"}
        if req["method"] == "session/prompt":
            print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"text": read_run()}}
            }}), flush=True)
            result = {"stopReason": "end_turn"}
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}), flush=True)
elif "--input-format" in sys.argv:
    for raw in sys.stdin:
        reply()
else:
    reply()
"""))
        self.enterContext(mock.patch.object(CE, "detect_executable", return_value=(self.exe, True)))
        self.enterContext(mock.patch.object(CE.W, "registry", return_value={"threads": {"child": {"subtaskOf": "A"}}}))
        self.enterContext(mock.patch.object(CE.W, "home", return_value=tmp))
        self.enterContext(mock.patch.object(CE, "build_runtime_context_preamble", return_value=""))
        self.pool = CWP.StreamJsonWarmPool(CWP.AGY_WARM_SPEC)
        self.addCleanup(self.pool.shutdown_all)
        self.endpoint = "http://127.0.0.1:1/api/v2/cli-engines/mcp-call"

    def warm(self, run="run-A", resume=""):
        return self.pool.run_turn_stream(
            conversation_id="A", run_id=run, cwd=str(self.work), exe=self.exe,
            mcp_endpoint=self.endpoint, mcp_groups=["files"], prompt="test",
            resume_session_id=resume,
        )

    def next_turn(self, cid, mode):
        result = self.ce.run_cli_turn(
            engine_id="agy", prompt="local", cwd=self.work, conversation_id=cid, run_id="run-" + cid + "-next",
            permission_mode="ask" if mode == "acp" else "workspace",
            mcp_endpoint=self.endpoint, mcp_token="fake-" + cid, mcp_groups=["files"],
            timeout_sec=3, wait_timeout_sec=3, max_wall_sec=3,
        )
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["metrics"]["mode"], mode)
        self.assertEqual(result["text"], "run-" + cid + "-next")
        self.assertEqual(self.cfg.read_bytes(), self.original)

    def watch_conflict(self):
        conflict = threading.Event()
        original = AGY._patch_conflicts

        def observe(*args):
            found = original(*args)
            if found:
                conflict.set()
            return found

        self.enterContext(mock.patch.object(AGY, "_patch_conflicts", observe))
        return conflict

    def test_idle_warm_then_ask_or_subtask_then_reuse(self):
        first = [json.loads(frame) for frame in self.warm()]
        self.assertTrue(first[-1]["ok"], first)
        self.assertEqual(first[1]["result"]["response"], "run-A")
        for cid, mode in (("A", "acp"), ("child", "oneshot")):
            with self.subTest(cid=cid):
                self.next_turn(cid, mode)
        self.assertFalse(self.pool.owns_mcp_config(self.work))
        self.cfg.write_bytes(b'{"mine": 42}\n')
        again = self.warm("run-A2", "remote-A")
        self.addCleanup(again.close)
        ready = json.loads(next(again))
        self.assertTrue(ready["warmHit"])
        self.assertEqual(ready["pid"], first[0]["pid"])
        self.assertTrue(self.pool.owns_mcp_config(self.work))
        self.assertEqual(json.loads(next(again))["result"]["response"], "run-A2")
        edited = json.loads(self.cfg.read_bytes())
        edited["duringTurn"] = 1
        self.cfg.write_text(json.dumps(edited), encoding="utf-8")
        self.assertTrue(json.loads(list(again)[-1])["ok"])
        self.assertEqual(json.loads(self.cfg.read_bytes()), {"mine": 42, "duringTurn": 1})
        self.assertFalse(self.pool.owns_mcp_config(self.work))

    def test_busy_cwd_fallback_waits_only_for_running_turn(self):
        from loop import cli_warm_pool as CWP
        from tools.test_p0_warm_turn_dedup import _start_dispatch_http_server

        manager = CWP.WarmDispatchManager()
        self.addCleanup(manager.shutdown_all)
        srv, port, thread, telemetry = _start_dispatch_http_server(
            pools={"agy": self.pool}, dispatch_mgr=manager, exe_by_engine={"agy": self.exe},
        )
        self.addCleanup(thread.join, 2)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.endpoint = f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call"
        active = self.warm()
        self.addCleanup(active.close)
        self.assertTrue(json.loads(next(active))["submitted"])
        conflict = self.watch_conflict()
        with ThreadPoolExecutor(1) as pool:
            waiter = pool.submit(self.next_turn, "B", "oneshot")
            self.assertTrue(conflict.wait(2))
            self.assertFalse(waiter.done())
            cfg = json.loads(self.cfg.read_bytes())
            self.assertEqual(cfg["mcpServers"]["modot"]["env"]["MODOT_RUN_ID"], "run-A")
            self.assertTrue(json.loads(list(active)[-1])["ok"])
            waiter.result(5)
        self.assertEqual(len(telemetry["warm_turn_reqs"]), 1)

    def test_warm_reuse_waits_for_other_process_then_reacquires_same_token(self):
        first = self.warm()
        self.addCleanup(first.close)
        pid = json.loads(next(first))["pid"]
        token = json.loads(self.cfg.read_bytes())["mcpServers"]["modot"]["env"]["MODOT_MCP_TOKEN"]
        self.assertTrue(json.loads(list(first)[-1])["ok"])
        self.assertEqual(self.cfg.read_bytes(), self.original)
        ready, release, done = (self.work.parent / f for f in ("ready", "release", "done"))
        other = _spawn_overlay_worker(
            self.work, ".agents/mcp_config.json", {"mcpServers": {"modot": {"command": "local"}}},
            ready_file=ready, release_file=release, done_file=done,
        )
        try:
            self.assertTrue(_wait_file(ready))
            conflict = self.watch_conflict()
            again = self.warm("run-A2", "remote-A")
            self.addCleanup(again.close)
            with ThreadPoolExecutor(1) as pool:
                waiter = pool.submit(next, again)
                try:
                    self.assertTrue(conflict.wait(2))
                    self.assertFalse(waiter.done())
                    self.assertEqual(json.loads(self.cfg.read_bytes())["mcpServers"]["modot"], {"command": "local"})
                finally:
                    release.touch()
                resumed = json.loads(waiter.result(5))
                self.assertTrue(resumed["warmHit"])
                self.assertEqual(resumed["pid"], pid)
                env = json.loads(self.cfg.read_bytes())["mcpServers"]["modot"]["env"]
                self.assertEqual(env["MODOT_MCP_TOKEN"], token)
                self.assertEqual(env["MODOT_RUN_ID"], "run-A2")
                self.assertTrue(json.loads(pool.submit(list, again).result(5)[-1])["ok"])
            self.assertEqual(other.wait(timeout=5), 0)
            self.assertEqual(self.cfg.read_bytes(), self.original)
        finally:
            if other.poll() is None:
                other.kill()
                other.wait(timeout=5)

    def test_abort_waiting_reuse_does_not_submit_or_disturb_other_owner(self):
        self.assertTrue(json.loads(list(self.warm())[-1])["ok"])
        self.assertEqual(self.cfg.read_bytes(), self.original)
        release = AGY._prepare_agy_workspace_mcp(self.work, ["local"], {"MODOT_RUN_ID": "elsewhere"})
        self.addCleanup(release)
        other = self.cfg.read_bytes()
        conflict = self.watch_conflict()
        with ThreadPoolExecutor(1) as pool:
            waiter = pool.submit(list, self.warm("again", "remote-A"))
            try:
                self.assertTrue(conflict.wait(2))
                self.assertTrue(self.pool.abort_session("A"))
                self.assertEqual([json.loads(f) for f in waiter.result(3)], [
                    {"_modot_warm_end": True, "aborted": True}
                ])
                self.assertEqual(self.cfg.read_bytes(), other)
            finally:
                release()
        self.assertEqual(self.cfg.read_bytes(), self.original)


if __name__ == "__main__":
    unittest.main()
