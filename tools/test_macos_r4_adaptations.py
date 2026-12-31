"""Focused tests for macOS/POSIX R4 adaptations: Node/Homebrew & env leases,
POSIX process-family/hooks/debugging, language tools/extension host, FSEvents, and concurrent FUSE.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from loop import (
    darwin_fsevents,
    directory_changes,
    extension_host,
    hooks,
    native_language_tools as NLT,
    permissions,
    process_family,
    workbench as W,
)
from tools.test_conversations import ConversationFixture


class MacOsR4UnitTests(unittest.TestCase):
    def test_darwin_fsevents_event_journal_and_conservative_reset(self):
        with tempfile.TemporaryDirectory(prefix="modot-fsev-") as tmp:
            root = Path(tmp).resolve()
            root_posix = root.as_posix()
            a_file = root / "src" / "app.py"
            a_file.parent.mkdir(parents=True)
            a_file.write_text("x = 1\n", encoding="utf-8")
            watch = dict(
                key=root_posix,
                root_prefix=root_posix.rstrip("/") + "/",
                identity=(1, 2),
                serial=7,
                sequence=0,
                source_sequence=0,
                floor=0,
                entries=[],
            )
            # Non-reset root metadata event (e.g. macOS 27 FSEvents 0x28100 = ItemIsDir|ItemXattrMod|ItemCreated
            # delivered alongside .git writes) must NOT bump source_sequence.
            darwin_fsevents._record_events(
                watch,
                [(root_posix.encode("utf-8"), 0x28100)],
            )
            self.assertEqual(watch["sequence"], 1)
            self.assertEqual(watch["source_sequence"], 0)

            # .git-only change advances sequence, NOT source_sequence.
            darwin_fsevents._record_events(
                watch,
                [((root_posix + "/.git/index").encode("utf-8"), darwin_fsevents._FLAG_ITEM_CREATED)],
            )
            self.assertEqual(watch["sequence"], 2)
            self.assertEqual(watch["source_sequence"], 0)

            # Normal source edit advances both sequence and source_sequence.
            darwin_fsevents._record_events(
                watch,
                [(a_file.as_posix().encode("utf-8"), darwin_fsevents._FLAG_ITEM_CREATED)],
            )
            self.assertEqual(watch["sequence"], 3)
            self.assertEqual(watch["source_sequence"], 3)
            self.assertEqual(watch["entries"][-1], (3, "src/app.py", 1))

            with patch.object(darwin_fsevents, "_ensure_watch", return_value=watch):
                cur, delta = darwin_fsevents.observe(root, (7, 2), source_only=False)
                self.assertEqual(cur, (7, 3))
                self.assertEqual(delta, {"src/app.py"})
                src_gen, _ = darwin_fsevents.observe(
                    root, None, source_only=True, projector=directory_changes._projected_generation
                )
                self.assertEqual(src_gen, (7, 3))

            # MustScanSubDirs / KernelDropped must clear entries and invalidate old cursors.
            darwin_fsevents._record_events(
                watch,
                [(root_posix.encode("utf-8"), darwin_fsevents._FLAG_KERNEL_DROPPED)],
            )
            self.assertEqual(watch["floor"], 4)
            self.assertEqual(watch["entries"], [])
            with patch.object(darwin_fsevents, "_ensure_watch", return_value=watch):
                cur2, delta2 = darwin_fsevents.observe(root, (7, 3), source_only=False)
                self.assertEqual(cur2, (7, 4))
                self.assertIsNone(delta2)

    def test_native_language_tools_macos_targets_and_extension_host_bundle(self):
        with (
            patch.object(NLT.os, "name", "posix"),
            patch.object(NLT.sys, "platform", "darwin"),
            patch.object(NLT.platform, "machine", return_value="arm64"),
        ):
            self.assertEqual(NLT.rust_target(), "aarch64-apple-darwin")
            NLT.supported_download("rust")
            with self.assertRaises(W.Problem) as cpp_err:
                NLT.supported_download("cpp")
            self.assertEqual(cpp_err.exception.code, "language_platform")
            self.assertIn("Xcode Command Line Tools", cpp_err.exception.message)

        with tempfile.TemporaryDirectory(prefix="modot-theia-") as tmp:
            host_root = Path(tmp) / "theia-host"
            (host_root / "lib/backend").mkdir(parents=True)
            (host_root / "lib/backend/main.js").write_text("// backend", encoding="utf-8")
            (host_root / "driver.cjs").write_text("// driver", encoding="utf-8")
            mac_electron = host_root / "electron/Electron.app/Contents/MacOS/Electron"
            mac_electron.parent.mkdir(parents=True)
            mac_electron.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_node = Path(tmp) / "node"
            fake_node.write_text("#!/bin/sh\n", encoding="utf-8")
            with (
                patch.object(extension_host.sys, "platform", "darwin"),
                patch.dict(
                    os.environ,
                    {"MODOT_THEIA_TEST_HOST": str(host_root), "MODOT_TEST_NODE": str(fake_node)},
                    clear=False,
                ),
            ):
                os.environ.pop("MODOT_TEST_ELECTRON", None)
                found = extension_host.runtime()
                self.assertIsNotNone(found)
                self.assertEqual(Path(found[2]), mac_electron)

    def test_seatbelt_policy_allows_root_literal_read_for_dyld_startup(self):
        from loop import posix_sandbox as PS

        self.assertIn('(literal "/") (literal "/var") (literal "/etc")', PS._SEATBELT)
        self.assertIn('(subpath "/private/var/select")', PS._SEATBELT)
        self.assertIn('(literal "/private/etc/gitconfig")', PS._SEATBELT)
        self.assertNotIn('(subpath "/private/etc")', PS._SEATBELT)

    def test_signal_crash_blank_output_diagnostics_and_media_metadata(self):
        from loop import executor_core as EC, tool_results as TR

        raw = dict(
            ok=False,
            execution=dict(executed=True, state="failed", exitCode=134, timedOut=False, cancelled=False),
            diagnostics=dict(testReport=dict(state="not_reported")),
            process=dict(id="p1", state="failed", exitCode=134, isolation="seatbelt-task-copy"),
            output="",
        )
        view = TR.check_receipt(raw, {})
        self.assertIn("SIGABRT", view["summary"])
        self.assertIn("隔离沙箱", view["summary"])
        self.assertEqual(view["execution"]["signal"], "SIGABRT")
        self.assertTrue(view["execution"]["sandboxAbortLikely"])

        normal = dict(
            execution=dict(executed=True, state="completed", exitCode=0, timedOut=False, cancelled=False),
            diagnostics=dict(testReport=dict(state="not_reported")),
            process=dict(id="p2", state="completed", exitCode=0),
        )
        self.assertEqual(TR.command_summary(normal), "命令退出码 0。未报告测试用例。")

        hint_only_tx, guide_only_tx = EC._media_group_metadata({"transform_image"})
        self.assertIn("改图", hint_only_tx)
        self.assertNotIn("生图", hint_only_tx)
        self.assertNotIn("生视频", hint_only_tx)
        self.assertIn("当前未配置生图/生视频模型", guide_only_tx)

        hint_all, guide_all = EC._media_group_metadata({"generate_image", "generate_video", "transform_image"})
        self.assertIn("生图", hint_all)
        self.assertIn("生视频", hint_all)
        self.assertNotIn("未配置", guide_all)

    def test_subtask_snapshot_exposes_origin_resource_id_and_resolves_alias(self):
        from loop import projects

        fake_thread = {"id": "child-1", "subtaskOf": "parent-1", "resourceIds": ["derived-1"]}
        fake_scope = {
            "projectId": "subproj",
            "resources": [
                {"id": "derived-1", "originResourceId": "parent-res-1", "name": "demo", "kind": "code",
                 "permission": "read", "path": "/tmp/demo"},
            ],
        }
        with patch.object(projects, "_scope", return_value=fake_scope):
            self.assertEqual(projects.resolve_subtask_resource_id(fake_thread, "parent-res-1"), "derived-1")
            self.assertEqual(projects.resolve_subtask_resource_id(fake_thread, "derived-1"), "derived-1")
            self.assertEqual(projects.resolve_subtask_resource_id(fake_thread, "unrelated-id"), "unrelated-id")
            self.assertEqual(
                projects.resolve_subtask_resource_id({"id": "main-1", "resourceIds": ["a"]}, "parent-res-1"),
                "parent-res-1",
            )


@unittest.skipUnless(os.name == "posix", "POSIX R4 sandbox, process-family, hooks and concurrent FUSE tests")
class PosixR4RuntimeTests(ConversationFixture, unittest.TestCase):
    def test_seatbelt_policy_supports_multiple_deps_and_rw_env(self):
        from loop import posix_sandbox as sandbox

        base = self.root / "base"
        work = base / "workspace"
        brew = Path("/opt/homebrew")
        env_dir = self.root / "env"
        args = sandbox._isolate(
            ("seatbelt", "/usr/bin/sandbox-exec"),
            base,
            work,
            work,
            Path(sys.executable),
            ["/opt/homebrew/bin/node", "-e", "console.log(1)"],
            deps=(brew,),
            extra_rw=(env_dir,),
        )
        policy = args[args.index("-p") + 1]
        self.assertIn(f"-DDEPS={brew.resolve()}", args)
        self.assertIn(f"-DRW0={env_dir.resolve()}", args)
        self.assertIn('(allow file-read* file-write* (subpath (param "RW0")))', policy)

    def test_populate_workspace_and_optional_node_in_posix_sandbox(self):
        from loop import safe_executor as SX

        proj = self.root / "proj"
        proj.mkdir()
        (proj / "orig.txt").write_text("orig\n", encoding="utf-8")
        ws = W.register(str(proj))

        def populate(target):
            (target / "generated.txt").write_text("from-populate\n", encoding="utf-8")

        proc = SX.start(
            ["/bin/sh", "-c", "cat generated.txt"],
            cwd=proj,
            stage_git=True,
            defer_cleanup=True,
            populate_workspace=populate,
        )
        out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.decode("utf-8").strip(), "from-populate")
        self.assertFalse((proj / "generated.txt").exists())

        # If a Node binary is configured (e.g. via MODOT_NODE_BIN or PATH), verify it runs inside sandbox.
        node_bin = os.environ.get("MODOT_NODE_BIN") or W.shutil.which("node")
        if node_bin and Path(node_bin).is_file():
            run = W.launch(ws, ["node", "-e", "console.log(21 + 21)"])
            deadline = time.monotonic() + 15
            while W.process_record(run["id"])["state"] in {"starting", "running", "stopping"} and time.monotonic() < deadline:
                time.sleep(0.05)
            page = W.process_output(run["id"])
            self.assertEqual(page["process"]["exitCode"], 0, page)
            self.assertEqual(page["text"].strip(), "42")

    def test_posix_family_kills_session_and_background_grandchild(self):
        marker = self.root / "grandchild.pid"
        proc = subprocess.Popen(
            ["/bin/sh", "-c", f"sleep 60 & echo $! > {marker}; wait"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        family = process_family.Family(proc)
        deadline = time.monotonic() + 5
        while (not marker.exists() or not marker.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.05)
        child_pid = int(marker.read_text().strip())
        family.close()
        proc.wait(timeout=5)
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

    def test_posix_hooks_run_with_sh_and_kill_subtree_on_timeout(self):
        repo = self.root / "hook-repo"
        (repo / ".harness").mkdir(parents=True)
        marker = self.root / "hook-child.pid"
        (repo / ".harness" / "hooks.json").write_text(
            json.dumps({
                "hooks": {
                    "PostToolUse": [
                        {"matcher": "ok_tool", "command": "cat >/dev/null; echo HOOK_OK"},
                        {"matcher": "slow_tool", "command": f"sleep 60 & echo $! > {marker}; wait"},
                    ]
                }
            }),
            encoding="utf-8",
        )
        permissions.change_preset(dict(mode="full", confirm=True, expectedRevision=permissions.profile()["revision"]))
        ok_res = hooks.run("PostToolUse", {"tool": "ok_tool"}, repo, timeout=5.0)
        self.assertEqual(len(ok_res), 1)
        self.assertTrue(ok_res[0]["ok"], ok_res)
        self.assertEqual(ok_res[0]["out"], "HOOK_OK")

        started = time.monotonic()
        slow_res = hooks.run("PostToolUse", {"tool": "slow_tool"}, repo, timeout=0.4)
        elapsed = time.monotonic() - started
        self.assertTrue(slow_res[0]["timeout"], slow_res)
        self.assertLess(elapsed, 3.0)
        if marker.exists() and marker.read_text().strip().isdigit():
            child_pid = int(marker.read_text().strip())
            time.sleep(0.1)
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)

    def test_concurrent_fuse_mounts_in_same_process_isolate_cleanly(self):
        from loop import posix_mount, project_transaction as PT

        try:
            import mfusepy  # noqa: F401
        except (ImportError, OSError, RuntimeError):
            self.skipTest("mfusepy not installed")
        if not Path("/dev/fuse").exists() and sys.platform != "darwin":
            self.skipTest("/dev/fuse unavailable")

        proj1 = self.root / "proj-a"
        proj2 = self.root / "proj-b"
        proj1.mkdir()
        proj2.mkdir()
        (proj1 / "file.txt").write_text("alpha\n", encoding="utf-8")
        (proj2 / "file.txt").write_text("beta\n", encoding="utf-8")

        v1 = PT.View.create(self.root / "stage-a", proj1, ["chat-a", "run-a", "proj-a"])
        v2 = PT.View.create(self.root / "stage-b", proj2, ["chat-b", "run-b", "proj-b"])
        b1 = Path(tempfile.mkdtemp(prefix="harness-task-")).resolve()
        b2 = Path(tempfile.mkdtemp(prefix="harness-task-")).resolve()
        t1, t2 = b1 / "workspace", b2 / "workspace"
        t1.mkdir()
        t2.mkdir()
        m1 = m2 = None
        try:
            m1 = posix_mount.Mount(v1, t1, False, frozenset())
            m2 = posix_mount.Mount(v2, t2, False, frozenset())
            m1.wait_ready(lambda: None)
            m2.wait_ready(lambda: None)
            self.assertEqual((t1 / "file.txt").read_text(encoding="utf-8"), "alpha\n")
            self.assertEqual((t2 / "file.txt").read_text(encoding="utf-8"), "beta\n")
            (t1 / "out-a.txt").write_text("written-a\n", encoding="utf-8")
            (t2 / "out-b.txt").write_text("written-b\n", encoding="utf-8")
            self.assertEqual((t1 / "out-a.txt").read_text(encoding="utf-8"), "written-a\n")
            self.assertEqual((t2 / "out-b.txt").read_text(encoding="utf-8"), "written-b\n")
            self.assertFalse((t1 / "out-b.txt").exists())
            self.assertFalse((t2 / "out-a.txt").exists())
            self.assertFalse((proj1 / "out-a.txt").exists())
            self.assertFalse((proj2 / "out-b.txt").exists())
        finally:
            if m1 is not None:
                m1.close()
            if m2 is not None:
                m2.close()
            for base in (b1, b2):
                if base.exists():
                    W.shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
