"""Real filesystem/Git/PTY/DAP regressions. Uses fresh fixtures, no model calls."""

import importlib.util
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TEMP = ROOT / "runs" / "_workbench-tests"
TEMP.mkdir(parents=True, exist_ok=True)
from loop import workbench as W


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TEMP)
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.project = self.base / "project"
        self.project.mkdir()
        self.patch = patch.object(W.P, "data_root", return_value=self.base / "data")
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.w = W.register(str(self.project))
        self.sv = type("Server", (), {"APP": ROOT})

    def call(self, method, action="", body=None, query=None):
        return W.handle(
            method,
            "/api/v2/workspaces/" + self.w["id"] + "/" + action,
            query or {},
            body or {},
            self.sv,
        )

    def git(self, *args):
        return W.git(self.w, list(args)).stdout.decode("utf-8", "replace")

    def init_git(self):
        if not W.git_exe():
            self.skipTest("Git not installed")
        self.git("init", "-b", "agent/test")
        self.git("config", "user.name", "Native Test")
        self.git("config", "user.email", "native@example.invalid")
        (self.project / "a.py").write_text("value = 1\nprint(value)\n")
        self.git("add", "--", "a.py")
        self.git("commit", "-m", "initial")

    def wait(self, test, timeout=15):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = test()
            if value:
                return value
            time.sleep(0.05)
        self.fail("Timed out waiting for process/protocol")

    def allow_host_transport(self):
        from loop import permissions

        # The real terminal controller reads the same isolated profile in a subprocess.
        environment = patch.dict(os.environ, HARNESS_DATA=str(self.base / "data"))
        environment.start()
        self.addCleanup(environment.stop)
        permissions.change_preset(dict(mode="full", confirm=True, expectedRevision=1))

    def test_file_conflict_and_encoding_preserved(self):
        p = self.project / "a.py"
        p.write_bytes(b"\xef\xbb\xbfprint(1)\r\n")
        original = W.file_read(self.w, "a.py")
        self.assertEqual(original["eol"], "CRLF")
        status, result = self.call(
            "POST",
            "file",
            {
                "path": "a.py",
                "text": "print(2)\n",
                "expectedRevision": original["revision"],
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(p.read_bytes(), b"\xef\xbb\xbfprint(2)\r\n")
        p.write_text("human edit")
        status, _ = self.call(
            "POST",
            "file",
            {
                "path": "a.py",
                "text": "overwrite",
                "expectedRevision": result["revision"],
            },
        )
        self.assertEqual(status, 409)
        self.assertEqual(p.read_text(), "human edit")

    def test_workroom_page_rejects_same_size_edit_with_restored_mtime(self):
        path = self.project / 'large.txt'
        path.write_bytes(b'a' * (W.TEXT_PAGE_BYTES + 4))

        def page(**query):
            return self.call('GET', 'file', query={k: [str(v)] for k, v in
                dict(path=path.name, view='page', **query).items()})

        status, first = page()
        self.assertEqual(status, 200, first)
        cursor = dict(revision=first['revision'], after=first['nextOffset'])
        self.assertEqual(page(**cursor)[1]['text'], 'aaaa')
        before = path.stat()
        with path.open('r+b') as stream:
            stream.seek(first['nextOffset'])
            stream.write(b'bbbb')
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))
        status, stale = page(**cursor)
        self.assertEqual((status, stale.get('code')), (409, 'revision_conflict'))
        _, refreshed = page()
        self.assertNotEqual(refreshed['revision'], first['revision'])
        self.assertEqual(page(revision=refreshed['revision'], after=refreshed['nextOffset'])[1]['text'], 'bbbb')

    @unittest.skipUnless(os.name == "nt", "Windows exclusive save")
    def test_editor_save_rechecks_external_edit_under_exclusive_handle(self):
        from loop import exclusive_file

        path = self.project / "a.py"
        path.write_text("original")
        revision = W.file_read(self.w, "a.py")["revision"]
        write = exclusive_file.write

        def concurrent_edit(*args):
            path.write_text("external edit")
            return write(*args)

        with patch.object(exclusive_file, "write", side_effect=concurrent_edit):
            status, result = self.call("POST", "file", {
                "path": "a.py", "text": "editor edit", "expectedRevision": revision,
            })
        self.assertEqual((status, result["code"]), (409, "revision_conflict"))
        self.assertEqual(path.read_text(), "external edit")

    @unittest.skipUnless(os.name == "nt", "Windows directory junction")
    def test_git_status_skips_external_junction_and_reports_other_changes(self):
        self.init_git()
        outside = self.base / "external"
        outside.mkdir()
        (outside / "private.txt").write_text("outside")
        link = self.project / "linked"
        subprocess.run(
            [shutil.which("cmd.exe"), "/c", "mklink", "/J", str(link), str(outside)],
            check=True, capture_output=True,
        )
        self.addCleanup(link.rmdir)
        (self.project / "a.py").write_text("changed")
        self.assertIn("linked/private.txt", self.git("status", "--porcelain", "-uall"))
        status = W.git_status(self.w)
        self.assertEqual([item["path"] for item in status["files"]], ["a.py"])
        self.assertTrue(status["revision"])

    def test_path_boundary(self):
        for path in ["../outside", "/Windows", ".git/config"]:
            with self.assertRaises(W.Problem):
                W.file_path(self.w, path)

    def test_workroom_git_head_uses_only_checkout_metadata(self):
        self.init_git()
        with patch.object(W, "git_status", side_effect=AssertionError("read the full worktree")):
            status, head = self.call("GET", "git", query={"view": ["head"]})
        self.assertEqual(status, 200)
        self.assertTrue(head["available"])
        self.assertEqual(head["branch"], "agent/test")
        self.assertNotIn("files", head)

    def test_workroom_changes_page_uses_bounded_lists_and_detects_list_changes(self):
        self.init_git()
        for i in range(205):
            (self.project / f"file-{i:03}.txt").write_text(str(i))
        def page(**query):
            return self.call("GET", "git", query={name: [str(value)] for name, value in
                dict(view="changes", **query).items()})
        valid, ordinary = page()
        self.assertEqual(valid, 200)
        self.assertTrue(ordinary["git"]["revision"])
        with patch.object(W, "GIT_CHANGE_REVISION_MAX_BYTES", 512), \
                patch.object(Path, "read_bytes", side_effect=AssertionError("read file contents for a large list")):
            status, first = page()
            self.assertEqual(status, 200)
            self.assertEqual(first["changeCount"], 205)
            self.assertEqual(len(first["git"]["files"]), 200)
            self.assertIsNone(first["git"]["revision"])
            cursor = dict(after=first["nextOffset"], snapshot=first["snapshot"])
            status, second = page(**cursor)
            self.assertEqual(status, 200)
            self.assertEqual(len(second["git"]["files"]), 5)
            self.assertIsNone(second["nextOffset"])
            self.assertTrue({r["path"] for r in first["git"]["files"]}.isdisjoint(
                r["path"] for r in second["git"]["files"]))
            (self.project / "new-file.txt").write_text("changed")
            status, changed = page(**cursor)
        self.assertEqual((status, changed["code"]), (409, "git_changes_changed"))

    def test_workroom_small_change_list_preserves_exact_revision(self):
        self.init_git()
        (self.project / "a.py").write_text("value = 2\n")
        expected = W.git_status(self.w)
        status, page = self.call("GET", "git", query={"view": ["changes"]})
        self.assertEqual((status, page["git"]), (200, expected))
        self.assertIsNone(page["nextOffset"])

    def test_workroom_changes_pages_defer_revision_until_requested(self):
        self.init_git()
        if W._git_changes_token(self.w) is None:
            self.skipTest("continuous filesystem observation unavailable")
        for i in range(8):
            (self.project / f"count-{i:02}.txt").write_text(f"payload-{i}\n")
        query = {"view": ["changes"], "deferRevision": ["1"]}
        with patch.object(W, "GIT_CHANGE_PAGE_SIZE", 3), \
                patch.object(W, "_git_listing", wraps=W._git_listing) as listing, \
                patch.object(W, "_git_revision", wraps=W._git_revision) as revision:
            status, first = self.call("GET", "git", query=query)
            self.assertEqual((status, first["changeCount"], len(first["git"]["files"])), (200, 8, 3))
            self.assertIsNone(first["git"]["revision"])
            cursor = {**query, "after": [str(first["nextOffset"])], "snapshot": [first["snapshot"]]}
            status, second = self.call("GET", "git", query=cursor)
            self.assertEqual((status, len(second["git"]["files"])), (200, 3))
            self.assertEqual(second["writeSnapshot"], first["writeSnapshot"])
            self.assertTrue({row["path"] for row in first["git"]["files"]}.isdisjoint(
                row["path"] for row in second["git"]["files"]))
            listing.assert_called_once()
            revision.assert_not_called()

            status, prepared = self.call("GET", "git", query={
                "view": ["revision"], "snapshot": [first["writeSnapshot"]],
            })
            self.assertEqual(status, 200)
            revision.assert_called_once()
            self.assertTrue(prepared["revision"])
            self.assertEqual(prepared["files"], [])

            # Same status letters can keep the page cursor, but cannot authorize a write.
            (self.project / "count-00.txt").write_text("changed externally\n")
            status, stale = self.call("GET", "git", query={
                "view": ["revision"], "snapshot": [first["writeSnapshot"]],
            })
            self.assertEqual((status, stale["code"]), (409, "revision_conflict"))
            status, updated = self.call("GET", "git", query=cursor)
            self.assertEqual((status, updated["snapshot"]), (200, first["snapshot"]))
            self.assertNotEqual(updated["writeSnapshot"], first["writeSnapshot"])
            status, stale = self.call("POST", "git", {
                "action": "stage", "paths": ["count-00.txt"], "expectedRevision": prepared["revision"],
            })
            self.assertEqual((status, stale["code"]), (409, "revision_conflict"))
            self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

            (self.project / "added.txt").write_text("new\n")
            status, stale = self.call("GET", "git", query=cursor)
            self.assertEqual((status, stale["code"]), (409, "git_changes_changed"))

    def test_workroom_changes_do_not_certify_a_listing_raced_by_an_edit(self):
        self.init_git()
        if W._git_changes_token(self.w) is None:
            self.skipTest("continuous filesystem observation unavailable")
        real_listing = W._git_listing
        created = self.project / "concurrent.txt"

        def mutating_listing(ws):
            result = real_listing(ws)
            if not created.exists():
                created.write_text("raced\n")
            return result

        query = {"view": ["changes"], "deferRevision": ["1"]}
        with patch.object(W, "_git_listing", side_effect=mutating_listing) as listing:
            status, raced = self.call("GET", "git", query=query)
            self.assertEqual(status, 200)
            self.assertNotIn("writeSnapshot", raced)
            status, fresh = self.call("GET", "git", query=query)
            self.assertEqual(status, 200)
            self.assertEqual(listing.call_count, 2)
            self.assertIn(created.name, {row["path"] for row in fresh["git"]["files"]})

    def test_workroom_changes_page_invalidates_external_git_ignore(self):
        exclude = self.base / "global-excludes"
        exclude.write_text("")
        config = self.base / "gitconfig"
        query = {"view": ["changes"], "deferRevision": ["1"]}
        # 建仓和查询共用同一份 Git 配置，避免切换换行规则让 a.py 也显示为已修改。
        with patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1"):
            self.init_git()
            if W._git_changes_token(self.w) is None:
                self.skipTest("continuous filesystem observation unavailable")
            (self.project / "external-ignore.txt").write_text("visible\n")
            self.git("config", "--global", "core.excludesFile", str(exclude))
            status, listed = self.call("GET", "git", query=query)
            self.assertEqual((status, listed["changeCount"]), (200, 1))
            self.assertTrue(listed["writeSnapshot"])
            exclude.write_text("/external-ignore.txt\n")
            status, refreshed = self.call("GET", "git", query=query)
            self.assertEqual((status, refreshed["changeCount"]), (200, 0))
            self.assertNotEqual(refreshed["writeSnapshot"], listed["writeSnapshot"])

    def test_workroom_changes_page_invalidates_cache_after_git_stage_and_keeps_cas(self):
        self.init_git()
        (self.project / "a.py").write_text("value = 2\n")
        status, first = self.call("GET", "git", query={"view": ["changes"]})
        self.assertEqual(status, 200)
        rev1 = first["git"]["revision"]
        self.assertTrue(rev1)
        self.assertEqual(first["git"]["files"][0]["status"], " M")

        status, _ = self.call("POST", "git", {
            "action": "stage", "paths": ["a.py"], "expectedRevision": rev1,
        })
        self.assertEqual(status, 200)

        status, after_stage = self.call("GET", "git", query={"view": ["changes"]})
        self.assertEqual(status, 200)
        self.assertNotEqual(after_stage["git"]["revision"], rev1)
        self.assertEqual(after_stage["git"]["files"][0]["status"], "M ")

        status, conflict = self.call("POST", "git", {
            "action": "unstage", "paths": ["a.py"], "expectedRevision": rev1,
        })
        self.assertEqual((status, conflict["code"]), (409, "revision_conflict"))

    def test_workroom_reads_a_selected_diff_without_full_revision(self):
        self.init_git()
        (self.project / "a.py").write_text("value = 2\n")
        with patch.object(W, "current_revision", side_effect=AssertionError("read the full worktree")):
            status, page = self.call("GET", "diff", query={"path": ["a.py"], "view": ["preview"]})
        self.assertEqual(status, 200)
        self.assertIn("+value = 2", page["text"])
        self.assertIsNone(page["revision"])

    def test_git_revision_changes_when_content_changes_without_status_change(self):
        self.init_git()
        p = self.project / "a.py"
        p.write_text("first edit")
        first = W.git_status(self.w)
        p.write_text("second edit")
        second = W.git_status(self.w)
        self.assertEqual(first["files"], second["files"])
        self.assertNotEqual(first["revision"], second["revision"])
        status, _ = self.call(
            "POST",
            "git",
            {
                "action": "stage",
                "paths": ["a.py"],
                "expectedRevision": first["revision"],
            },
        )
        self.assertEqual(status, 409)
        self.assertFalse(self.git("diff", "--cached").strip())

    def test_stage_and_worktree_do_not_change_foreground(self):
        self.init_git()
        p = self.project / "a.py"
        p.write_text("local dirty")
        revision = W.current_revision(self.w)
        status, result = self.call(
            "POST",
            "worktree",
            {"branch": "agent/parallel", "expectedRevision": revision},
        )
        self.assertEqual(status, 200, result)
        self.assertEqual(p.read_text(), "local dirty")
        self.assertIn("agent/test", self.git("branch", "--show-current"))
        self.assertNotEqual(Path(result["path"]), (self.project))
        self.assertEqual(
            (Path(result["path"]) / "a.py").read_text(), "value = 1\nprint(value)\n"
        )
        self.git("worktree", "remove", result["path"])
        status, _ = self.call(
            "POST",
            "git",
            {"action": "stage", "paths": ["a.py"], "expectedRevision": revision},
        )
        self.assertEqual(status, 200)
        self.assertIn("local dirty", self.git("diff", "--cached"))

    def test_check_output_and_revision_evidence(self):
        self.init_git()
        r = W.launch(self.w, [sys.executable, "-c", 'print("CHECK_NATIVE_OK")'])
        result = self.wait(
            lambda: (
                out
                if (out := W.process_output(r["id"]))["process"]["state"] != "running"
                else None
            )
        )
        self.assertEqual(result["process"]["exitCode"], 0, result)
        if os.name == "posix":
            self.assertEqual(r["isolation"], "seatbelt-task-copy" if sys.platform == "darwin" else "bubblewrap-task-copy")
        self.assertIn("CHECK_NATIVE_OK", result["text"])
        (self.project / "a.py").write_text("changed after check")
        self.assertNotEqual(result["process"]["revision"], W.current_revision(self.w))

    def test_terminal_ctrl_c_keeps_the_shell_and_background_work_is_still_busy(self):
        self.allow_host_transport()
        target = self.project / "note.txt"
        target.write_text("old")
        (self.project / "wait.py").write_text(
            "import time\nfrom pathlib import Path\nPath('started').touch()\n"
            "while not Path('release').exists(): time.sleep(.05)\nPath('finished').touch()\n")
        status, term = self.call("POST", "terminals", {"confirm": True})
        self.assertEqual(status, 200, term)
        ident = term["id"]

        def send(text):
            status, result = W.handle("POST", "/api/v2/processes/" + ident + "/input", {}, {"text": text}, self.sv)
            self.assertEqual(status, 200, result)

        def save():
            return self.call("POST", "file", dict(path=target.name, text="new",
                expectedRevision=W.file_read(self.w, target.name)["revision"]))

        try:
            cmd = f'"{sys.executable}" -B wait.py\r'
            send(cmd)
            self.wait(lambda: (self.project / "started").exists())
            send("\x03")
            self.wait(lambda: W.process_record(ident).get("atPrompt") or ident not in W._processes)
            self.assertEqual(W.process_record(ident)["state"], "running")
            self.assertFalse((self.project / "finished").exists())
            (self.project / "started").unlink()
            send('start "" /b ' + cmd if os.name == "nt" else cmd.rstrip() + " &\r")
            self.wait(lambda: (self.project / "started").exists() and W.process_record(ident).get("atPrompt"))
            self.assertEqual(save()[1].get("code"), "writer_busy")
            self.assertEqual(target.read_text(), "old")
            (self.project / "release").touch()
            self.wait(lambda: (self.project / "finished").exists())
            self.wait(lambda: save()[0] == 200)
            self.assertEqual(target.read_text(), "new")
        finally:
            if ident in W._processes:
                W.stop_process(ident)
            self.wait(lambda: ident not in W._processes)

    def test_workroom_terminal_allows_idle_saves_and_protects_a_running_command(self):
        self.allow_host_transport()
        target = self.project / "note.txt"
        target.write_text("old")
        status, term = self.call("POST", "terminals", {"confirm": True})
        self.assertEqual(status, 200, term)
        ident = term["id"]

        def send(text):
            status, result = W.handle("POST", "/api/v2/processes/" + ident + "/input", {}, {"text": text}, self.sv)
            self.assertEqual(status, 200, result)

        def save(text, revision=None):
            return self.call("POST", "file", dict(path=target.name, text=text,
                expectedRevision=revision or W.file_read(self.w, target.name)["revision"]))

        try:
            self.assertEqual(save("idle")[0], 200)
            previous = W.file_read(self.w, target.name)["revision"]
            (self.project / "write.py").write_text(
                "from pathlib import Path\nPath('started').touch()\ninput()\n"
                "Path('note.txt').write_text('changed')\n")
            send(f'"{sys.executable}" -B write.py\r')
            self.wait(lambda: (self.project / "started").exists())
            self.assertEqual(save("race")[1]["code"], "writer_busy")
            self.assertEqual(target.read_text(), "idle")
            send("done\r")
            self.wait(lambda: target.read_text() == "changed")
            self.wait(lambda: W.process_record(ident).get("atPrompt"))
            self.assertEqual(save("stale", previous)[1]["code"], "revision_conflict")
            self.assertEqual(save("after")[0], 200)
            self.assertEqual(target.read_text(), "after")
        finally:
            W.stop_process(ident)
            self.wait(lambda: ident not in W._processes)

    def test_actual_conpty_input_and_resize(self):
        if os.name != "nt" or importlib.util.find_spec("winpty") is None:
            self.skipTest("Requires Windows pywinpty")
        self.allow_host_transport()
        r = W.launch(
            self.w,
            [
                sys.executable,
                "-c",
                'print("PTY_READY",flush=True);s=input();print("PTY_REPLY_"+s,flush=True);input()',
            ],
            "terminal",
        )
        self.wait(lambda: "PTY_READY" in W.process_output(r["id"])["text"])
        self.call("POST", "")  # unknown route must not affect the terminal
        p = W._processes[r["id"]]
        p.setwinsize(30, 120)
        p.write("hello\r\n")
        out = self.wait(
            lambda: (
                v
                if "PTY_REPLY_hello" in (v := W.process_output(r["id"]))["text"]
                else None
            )
        )
        self.assertIn("PTY_REPLY_hello", out["text"])
        p.write("done\r\n")
        finished = self.wait(
            lambda: receipt
            if (receipt := W.process_record(r["id"]))["state"] != "running"
            else None
        )
        self.assertEqual((finished["state"], finished["exitCode"]), ("completed", 0), finished)

    def test_actual_python_dap_breakpoint(self):
        if importlib.util.find_spec("debugpy") is None:
            self.skipTest("debugpy not installed")
        self.allow_host_transport()
        p = self.project / "debug.py"
        p.write_text("value = 41\nvalue += 1\nprint(value)\n")
        d = W.Debugger(self.w)
        self.addCleanup(d.close)
        d.send(
            "initialize",
            {
                "adapterID": "debugpy",
                "linesStartAt1": True,
                "columnsStartAt1": True,
                "pathFormat": "path",
            },
        )
        self.wait(lambda: any(m.get("command") == "initialize" for m in d.messages))
        d.send("launch", {"program": "debug.py", "justMyCode": True})
        self.wait(lambda: any(m.get("event") == "initialized" for m in d.messages))
        seq = d.send(
            "setBreakpoints",
            {"source": {"path": "debug.py"}, "breakpoints": [{"line": 2}]},
        )["seq"]
        self.wait(lambda: any(m.get("request_seq") == seq for m in d.messages))
        d.send("configurationDone", {})
        stopped = self.wait(
            lambda: next((m for m in d.messages if m.get("event") == "stopped"), None),
            25,
        )
        self.assertEqual(stopped["body"]["reason"], "breakpoint")
        seq = d.send("stackTrace", {"threadId": stopped["body"]["threadId"]})["seq"]
        frames = self.wait(
            lambda: next((m for m in d.messages if m.get("request_seq") == seq), None)
        )
        self.assertEqual(frames["body"]["stackFrames"][0]["line"], 2)
        d.send("disconnect", {"terminateDebuggee": True})

    def test_review_rejects_stale_revision(self):
        self.init_git()
        old = W.current_revision(self.w)
        (self.project / "a.py").write_text("new")
        code, result = self.call(
            "POST", "reviews", {"text": "review", "expectedRevision": old}
        )
        self.assertEqual(code, 409)

    def test_readonly_thread_cannot_inherit_trusted_policy(self):
        from types import SimpleNamespace

        d = self.base / "thread"
        d.mkdir()
        thread = {
            "id": "test-thread",
            "workspaceId": self.w["id"],
            "kind": "question",
            "taskId": "task",
            "title": "readonly",
        }
        W.change_registry(
            lambda data: data["threads"].__setitem__(thread["id"], thread)
        )
        calls = []
        sv = SimpleNamespace(
            POLICY="trusted",
            _resolve_sid=lambda sid: d,
            _continue=lambda *args, **kwargs: (
                calls.append(kwargs) or (200, {"ok": True})
            ),
        )
        code, _ = W.handle(
            "POST",
            "/api/v2/workspaces/" + self.w["id"] + "/threads/test-thread/send",
            {},
            {"text": "inspect"},
            sv,
        )
        self.assertEqual(code, 200)
        self.assertEqual(calls[0]["policy"], "readonly")

    def test_writer_exclusion(self):
        from types import SimpleNamespace

        outside = tempfile.TemporaryDirectory(prefix="modot-writer-")
        self.addCleanup(outside.cleanup)
        self.assertFalse(Path(outside.name).resolve().is_relative_to(ROOT))
        self.w = W.register(outside.name)
        first = self.base / "first"
        second = self.base / "second"
        first.mkdir()
        second.mkdir()
        for ident in ["first", "second"]:
            W.change_registry(
                lambda data, ident=ident: data["threads"].__setitem__(
                    ident,
                    {
                        "id": ident,
                        "workspaceId": self.w["id"],
                        "kind": "implementation",
                    },
                )
            )
        W.RT.register(first, os.getpid())
        sv = SimpleNamespace(
            POLICY="workspace",
            _resolve_sid=lambda sid: first if sid == "first" else second,
            _continue=lambda *args, **kwargs: self.fail("second writer launched"),
        )
        code, body = W.handle(
            "POST",
            "/api/v2/workspaces/" + self.w["id"] + "/threads/second/send",
            {},
            {"text": "change"},
            sv,
        )
        self.assertEqual(code, 409)
        self.assertEqual(body["code"], "writer_busy")

    def test_revert_backups_and_source_revision(self):
        self.init_git()
        (self.project / "a.py").write_text("human uncommitted")
        revision = W.current_revision(self.w)
        code, _ = self.call(
            "POST",
            "git",
            {
                "action": "revert",
                "paths": ["a.py"],
                "confirm": True,
                "expectedRevision": revision,
            },
        )
        self.assertEqual(code, 200)
        backups = list((W.home() / "revert-backups").glob("*/a.py"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "human uncommitted")
        self.assertIn("value = 1", (self.project / "a.py").read_text())

    def test_large_history_tail_and_backward_pages(self):
        from types import SimpleNamespace

        d = self.base / "large-session"
        d.mkdir()
        with (d / "events.jsonl").open("w", encoding="utf-8") as f:
            for seq in range(1, 50001):
                f.write(
                    json.dumps({"seq": seq, "act": "say", "text": "event " + str(seq)})
                    + "\n"
                )
        W.change_registry(
            lambda data: data["threads"].__setitem__(
                "large", {"id": "large", "workspaceId": self.w["id"], "kind": "review"}
            )
        )
        self.sv = SimpleNamespace(_resolve_sid=lambda _: d)
        code, page = self.call(
            "GET", "threads/large/events", query={"tail": ["1"], "limit": ["200"]}
        )
        self.assertEqual(code, 200, page)
        self.assertEqual(len(page["events"]), 200)
        self.assertEqual(page["events"][0]["seq"], 49801)
        self.assertEqual(page["total"], 50000)
        code, older = self.call(
            "GET",
            "threads/large/events",
            query={"tail": ["1"], "limit": ["200"], "before": ["49801"]},
        )
        self.assertEqual(code, 200, older)
        self.assertEqual(older["events"][-1]["seq"], 49800)
        self.assertEqual(len(older["events"]), 200)

    def test_approval_is_single_decision_without_automatic_resume(self):
        from types import SimpleNamespace
        from loop import grants

        d = self.base / "approval"
        d.mkdir()
        pending = {
            "seq": 1,
            "act": "needs_human",
            "sig": "test-signature",
            "label": "test command",
        }
        (d / "events.jsonl").write_text(json.dumps(pending) + "\n", encoding="utf-8")
        W.change_registry(
            lambda data: data["threads"].__setitem__(
                "approval",
                {
                    "id": "approval",
                    "workspaceId": self.w["id"],
                    "kind": "implementation",
                },
            )
        )
        self.sv = SimpleNamespace(
            _resolve_sid=lambda _: d,
            _continue=lambda *a, **kw: self.fail("approval resumed execution"),
            PENDING_CLAIMED="pending-claimed.json",
            PENDING_RESULT="pending-result.json",
        )
        with patch.object(grants, "grant", return_value={"ok": True}) as grant:
            code, result = self.call(
                "POST",
                "threads/approval/approval",
                {"sig": "test-signature", "decision": "allow"},
            )
            self.assertEqual(code, 200, result)
            code, _ = self.call(
                "POST",
                "threads/approval/approval",
                {"sig": "test-signature", "decision": "allow"},
            )
            self.assertEqual(code, 409)
            self.assertEqual(grant.call_count, 1)
        code, result = self.call("GET", "inbox")
        self.assertEqual(code, 200)
        self.assertFalse(result["items"])

    def test_unknown_resolution_needs_explicit_confirmation(self):
        from types import SimpleNamespace

        d = self.base / "unknown"
        d.mkdir()
        calls = []
        W.change_registry(
            lambda data: data["threads"].__setitem__(
                "unknown",
                {
                    "id": "unknown",
                    "workspaceId": self.w["id"],
                    "kind": "implementation",
                },
            )
        )
        self.sv = SimpleNamespace(
            _resolve_sid=lambda _: d,
            _acknowledge_pending=lambda d, *, wait_for_launch: (
                calls.append((d, wait_for_launch)) or (200, {"ok": True})
            ),
        )
        code, _ = self.call("POST", "threads/unknown/resolve")
        self.assertEqual(code, 400)
        self.assertFalse(calls)
        code, _ = self.call("POST", "threads/unknown/resolve", {"confirm": True})
        self.assertEqual(code, 200)
        self.assertEqual(calls, [(d, False)])

    def test_running_thread_steering_is_queued_at_step_boundary(self):
        from types import SimpleNamespace
        from loop import control

        d = self.base / "steering"
        d.mkdir()
        queued = []
        W.change_registry(
            lambda data: data["threads"].__setitem__(
                "steer",
                {"id": "steer", "workspaceId": self.w["id"], "kind": "implementation"},
            )
        )
        self.sv = SimpleNamespace(
            _resolve_sid=lambda _: d,
            _active_proc=lambda d: SimpleNamespace(pid=1234),
            _queue_pending=lambda *args: (queued.append(args) or True),
        )
        with patch.object(control, "request_stop") as stop:
            code, result = self.call(
                "POST",
                "threads/steer/send",
                {
                    "mode": "steer",
                    "text": "new requirement",
                    "_request_id": "steer-request",
                },
            )
            self.assertEqual(code, 200, result)
            self.assertTrue(result["queued"])
            self.assertEqual(queued[0][2], "interrupt")
            self.assertEqual(queued[0][3]["_request_id"], "steer-request")
            stop.assert_called_once()

    def test_continuation_guard_applies_after_queue_or_legacy_send(self):
        from types import SimpleNamespace

        self.init_git()
        d = self.base / "managed"
        d.mkdir()
        (d / "cwd.txt").write_text(str(self.project), encoding="utf-8")
        W.change_registry(
            lambda data: data["threads"].__setitem__(
                "managed",
                {"id": "managed", "workspaceId": self.w["id"], "kind": "question"},
            )
        )
        sv = SimpleNamespace(_resolve_sid=lambda _: d)
        self.assertEqual(W.guard_continuation(d, "trusted", sv), "readonly")
        W.change_registry(
            lambda data: data["threads"]["managed"].update(kind="implementation")
        )
        self.assertEqual(W.guard_continuation(d, "workspace", sv), "workspace")
        self.git("switch", "-c", "master")
        with self.assertRaises(W.Problem) as error:
            W.guard_continuation(d, "trusted", sv)
        self.assertEqual(error.exception.code, "protected_branch")

    def test_pr_creation_and_timeout_have_distinct_outcomes(self):
        self.init_git()
        self.git("remote", "add", "origin", str(self.project))
        head = W.git_status(self.w)["head"]
        self.git("update-ref", "refs/remotes/origin/agent/test", head)
        self.git("branch", "--set-upstream-to=origin/agent/test")
        original = subprocess.run

        def run(argv, *args, **kwargs):
            if argv[0] == "fixture-gh":
                return subprocess.CompletedProcess(
                    argv, 0, b"https://github.com/example/fixture/pull/1\n", b""
                )
            return original(argv, *args, **kwargs)

        request = {
            "title": "test change",
            "body": "validation",
            "base": "master",
            "confirm": True,
            "expectedRevision": W.current_revision(self.w),
        }
        with (
            patch.dict(os.environ, {"HARNESS_GH": "fixture-gh"}),
            patch.object(subprocess, "run", side_effect=run),
        ):
            code, result = self.call("POST", "pull-request", request)
            self.assertEqual(code, 200, result)
            self.assertTrue(result["url"].endswith("/1"))

        def timeout(argv, *args, **kwargs):
            if argv[0] == "fixture-gh":
                raise subprocess.TimeoutExpired(argv, 40)
            return original(argv, *args, **kwargs)

        with (
            patch.dict(os.environ, {"HARNESS_GH": "fixture-gh"}),
            patch.object(subprocess, "run", side_effect=timeout),
        ):
            code, result = self.call("POST", "pull-request", request)
            self.assertEqual(code, 202, result)
            self.assertEqual(result["state"], "unknown")

    def test_legacy_writer_and_l4_are_in_the_same_ownership_scope(self):
        from types import SimpleNamespace

        runs = self.base / "legacy-runs"
        runs.mkdir()
        d = runs / "old-session"
        d.mkdir()
        (d / "session.json").write_text(
            json.dumps({"cwd": str(self.project)}), encoding="utf-8"
        )
        sv = SimpleNamespace(
            RUNS=runs,
            APP=self.project,
            _is_visible=lambda _: True,
            _resolve_sid=lambda _: None,
        )
        W.RT.register(d, os.getpid(), policy="workspace")
        with self.assertRaises(W.Problem) as error:
            W.guard_workspace_writer(self.project, sv)
        self.assertEqual(error.exception.code, "writer_busy")
        W.RT.register(d, os.getpid(), policy="readonly")
        W.guard_workspace_writer(self.project, sv)
        jobs = self.base / "jobs"
        jobs.mkdir()
        j = jobs / "l4-task"
        j.mkdir()
        (j / "job.json").write_text(
            json.dumps({"cwd": str(self.project)}), encoding="utf-8"
        )
        sv.JOBS = jobs
        W.RT.register(j, os.getpid(), policy="workspace")
        with self.assertRaises(W.Problem):
            W.guard_workspace_writer(self.project, sv)
        W.guard_workspace_writer(self.project, sv, exclude_job=j.name)

    def test_slow_git_push_does_not_block_terminal_output(self):
        import threading

        self.init_git()
        directory = W.home() / "processes"
        directory.mkdir()
        ident = "b" * 32
        W.atomic_json(W.record_path(ident), {"id": ident, "state": "completed"})
        W.append_output(ident, "still responsive")
        entered = threading.Event()
        release = threading.Event()
        read_done = threading.Event()
        original = W.git
        results = []

        def git(w, args, *a, **kw):
            if args[0] == "push":
                entered.set()
                release.wait(10)
                return subprocess.CompletedProcess(args, 0, b"", b"")
            return original(w, args, *a, **kw)

        revision = W.current_revision(self.w)
        with patch.object(W, "git", side_effect=git):
            push = threading.Thread(
                target=lambda: self.call(
                    "POST",
                    "git",
                    {"action": "push", "confirm": True, "expectedRevision": revision},
                )
            )
            reader = threading.Thread(
                target=lambda: (
                    results.append(
                        W.handle("GET", "/api/v2/processes/" + ident, {}, {}, self.sv)
                    ),
                    read_done.set(),
                )
            )
            push.start()
            try:
                self.assertTrue(entered.wait(3))
                reader.start()
                self.assertTrue(
                    read_done.wait(2), "terminal read waited for blocked Git push"
                )
                self.assertIn("still responsive", results[0][1]["text"])
            finally:
                release.set()
                push.join(5)
                reader.join(5)

    def test_new_file_size_limit_precedes_creation(self):
        code, _ = self.call(
            "POST",
            "file",
            {"path": "new.txt", "text": "x" * (W.LIMIT + 1), "create": True},
        )
        self.assertEqual(code, 413)
        self.assertFalse((self.project / "new.txt").exists())

    def test_stage_one_hunk_leaves_other_unstaged(self):
        self.init_git()
        p = self.project / "a.py"
        p.write_text("\n".join("line" + str(i) for i in range(40)) + "\n")
        self.git("add", ".")
        self.git("commit", "-m", "hunk fixture")
        p.write_text(
            p.read_text()
            .replace("line2\n", "first change\n")
            .replace("line32\n", "second change\n")
        )
        diff = W.git_diff(self.w, "a.py")
        lines = diff["text"].splitlines(keepends=True)
        starts = [i for i, line in enumerate(lines) if line.startswith("@@ ")]
        self.assertEqual(len(starts), 2)
        patch = "".join(lines[: starts[1]])
        code, result = self.call(
            "POST",
            "git",
            {
                "action": "stagePatch",
                "patch": patch,
                "expectedRevision": diff["revision"],
            },
        )
        self.assertEqual(code, 200, result)
        self.assertIn("first change", self.git("diff", "--cached"))
        self.assertNotIn("second change", self.git("diff", "--cached"))
        self.assertIn("second change", self.git("diff"))

    def test_multi_commit_delivery_and_guarded_recycle(self):
        self.init_git()
        code, child = self.call(
            "POST",
            "worktree",
            {"branch": "agent/deliver", "expectedRevision": W.current_revision(self.w)},
        )
        self.assertEqual(code, 200, child)
        source = W.workspace(child["id"])
        for name in ["one.txt", "two.txt"]:
            (Path(source["path"]) / name).write_text(name)
            W.git(source, ["add", "."])
            W.git(source, ["commit", "-m", name])
        route = "/api/v2/workspaces/" + source["id"] + "/remove-worktree"
        code, result = W.handle(
            "POST",
            route,
            {},
            {"confirm": True, "expectedRevision": W.current_revision(source)},
            self.sv,
        )
        self.assertEqual(code, 409)
        self.assertEqual(result["code"], "undelivered")
        code, result = self.call(
            "POST",
            "git",
            {
                "action": "applyCommit",
                "sourceWorkspaceId": source["id"],
                "sourceCommit": W.git_status(source)["head"],
                "expectedRevision": W.current_revision(self.w),
            },
        )
        self.assertEqual(code, 200, result)
        self.assertTrue((self.project / "one.txt").exists())
        self.assertTrue((self.project / "two.txt").exists())
        code, result = W.handle(
            "POST",
            route,
            {},
            {"confirm": True, "expectedRevision": W.current_revision(source)},
            self.sv,
        )
        self.assertEqual(code, 200, result)
        self.assertFalse(Path(source["path"]).exists())
        self.assertIn("agent/deliver", self.git("branch", "--list"))

    def test_thread_acceptance_is_explicit_and_revision_bound(self):
        from types import SimpleNamespace

        self.init_git()
        d = self.base / "session"
        d.mkdir()
        W.change_registry(
            lambda data: data["threads"].__setitem__(
                "review",
                {"id": "review", "workspaceId": self.w["id"], "kind": "review"},
            )
        )
        self.sv = SimpleNamespace(_resolve_sid=lambda _: d)
        code, _ = self.call(
            "POST",
            "threads/review/accept",
            {"expectedRevision": W.current_revision(self.w), "reason": ""},
        )
        self.assertEqual(code, 400)
        revision = W.current_revision(self.w)
        code, result = self.call(
            "POST",
            "threads/review/accept",
            {"expectedRevision": revision, "reason": "tests and diff reviewed"},
        )
        self.assertEqual(code, 200, result)
        self.assertEqual(result["acceptedRevision"], revision)
        code, _ = self.call("POST", "threads/review/archive", {"archived": True})
        self.assertEqual(code, 200)
        self.assertTrue(W.registry()["threads"]["review"]["archived"])

    def test_output_utf8_cursor_never_splits_a_character(self):
        directory = W.home() / "processes"
        directory.mkdir()
        ident = "a" * 32
        W.atomic_json(W.record_path(ident), {"state": "completed", "id": ident})
        content = "a" * 65535 + "中" + "文"
        W.append_output(ident, content)
        first = W.process_output(ident)
        second = W.process_output(ident, first["next"])
        self.assertEqual(first["text"] + second["text"], content)


if __name__ == "__main__":
    unittest.main()
