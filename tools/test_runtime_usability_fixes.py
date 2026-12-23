"""Regression tests for v1.1.3 runtime usability fixes.

Covers:
1. `read_action_evidence` reading same-conversation `run_project_shell` / `search_project_code` /
   `read_local_file` history (including omitted `resource_id` and host-cwd actions), while still
   blocking downgraded permissions, revoked project resources, and cross-conversation reads.
2. `project_process` polling when `resource_id` is omitted, while still rejecting mismatched
   explicit `resource_id`.
3. `--resume` (`bind_intent` with `user_text=None` and `verified=True`) preserving `humanInput`
   so `conversation_access.live_guard` (`read_local_file`, etc.) works after pause/resume,
   while keeping model-forked runs without `humanInput`.
4. Windows `owned-process.py` resolving `.cmd`/`.bat` shims on PATH (without CWD hijacking)
   and returning clean exit code 127 on genuinely missing commands.
"""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from loop import (
    code_service,
    conversation_access,
    evidence,
    permissions,
    project_processes,
    projects,
    workbench as W,
)
from loop.tools import reset_call, set_call
from tools import test_evidence_questions as Q
from tools.test_conversations import ConversationFixture


def _load_owned_process_module():
    path = Path(__file__).resolve().parents[1] / "bin" / "owned-process.py"
    spec = importlib.util.spec_from_file_location("owned_process_mod", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RuntimeUsabilityFixesTests(ConversationFixture, unittest.TestCase):
    source = Q.EvidenceQuestionTests.source

    def _make_evidence_fixture(self, *, tool, args, impact=None, permission_mode="full", extra_resources=None):
        thread, aid = self.source({"ok": True, "output": "retained shell output"})
        ident = thread["id"]
        if permission_mode == "full":
            permissions.change_preset(
                {"mode": "full", "confirm": True, "expectedRevision": permissions.profile(ident)["revision"]},
                session=ident,
            )
        directory = self.root / ident
        path = directory / "events.jsonl"
        row = json.loads(path.read_text(encoding="utf8"))
        row.update(tool=tool, args=args)
        if impact is not None:
            row["impact"] = impact
        path.write_text(json.dumps(row) + "\n", encoding="utf8")
        requests = directory / "context-requests"
        requests.mkdir(exist_ok=True)
        refs = list(extra_resources or [])
        (requests / "run-action.json").write_text(
            json.dumps(dict(runId="run", role="executor", resourceScope=dict(resources=refs))),
            encoding="utf8",
        )
        root = W.workspace(projects.conversation(ident)["workspaceId"])["path"]
        token = set_call(dict(sessionId=ident, runId="current", actionId="reader"))
        self.addCleanup(reset_call, token)
        patcher = patch("loop.code_service.RuntimeView._resolve_sid", side_effect=self.sv._resolve_sid)
        patcher.start()
        self.addCleanup(patcher.stop)
        return thread, aid, root

    def test_read_action_evidence_allows_same_chat_host_shell_under_full_access_and_blocks_downgrade(self):
        thread, aid, root = self._make_evidence_fixture(
            tool="run_project_shell",
            args={"argv": ["where.exe", "node"], "cwd": str(self.root)},
            impact={"operationId": "a" * 32, "processId": "b" * 32},
            permission_mode="full",
        )
        ident = thread["id"]

        # Same conversation under danger-full-access: succeeds cleanly.
        page = evidence.tool_read(root, aid, "run", view="raw")
        self.assertTrue(page["ok"])
        self.assertIn("retained shell output", page["text"])

        # Cross-conversation reader MUST still be blocked with scope_unknown.
        _, other = self.call("POST")
        with self.assertRaises(W.Problem) as cross:
            evidence.check_history_scope(ident, root, evidence.detail(ident, aid, self.sv), reader_id=other["id"])
        self.assertEqual(cross.exception.code, "scope_unknown")

        # Downgrading to auto/ask MUST block reading back host-outside-project shell history.
        permissions.change_preset(
            {"mode": "auto", "expectedRevision": permissions.profile(ident)["revision"]},
            session=ident,
        )
        with self.assertRaises(W.Problem) as downgraded:
            evidence.tool_read(root, aid, "run", view="raw")
        self.assertEqual(downgraded.exception.code, "resource_denied")

    def test_read_action_evidence_allows_omitted_resource_id_search_and_blocks_revoked_project(self):
        folder = self.root / "proj"
        folder.mkdir()
        (folder / "hello.py").write_text("def greet(): return 'hi'\n", encoding="utf8")
        status, project = W.handle("POST", "/api/v2/projects", {}, {"path": str(folder), "confirm": True}, self.sv)
        self.assertEqual(status, 200, project)
        rid = project["folderResourceId"]

        thread, aid, root = self._make_evidence_fixture(
            tool="search_project_code",
            args={"query": "greet", "relative_path": "."},
            impact={"resourceId": rid},
            permission_mode="auto",
        )
        ident = thread["id"]
        W.change_registry(
            lambda data: data["threads"][ident].update(
                projectId=project["id"],
                resourceIds=[rid],
            )
        )
        snap = projects.snapshot(ident)
        (self.root / ident / "context-requests" / "run-action.json").write_text(
            json.dumps(dict(runId="run", role="executor", resourceScope=snap)),
            encoding="utf8",
        )

        # Works in auto mode because resourceId is resolved from impact and still readable.
        page = evidence.tool_read(root, aid, "run", view="raw")
        self.assertTrue(page["ok"])
        self.assertIn("retained shell output", page["text"])

        # Revoking the project resource MUST immediately deny reading the historical search.
        W.change_registry(lambda data: data["threads"][ident].update(resourceIds=[]))
        projects.snapshot(ident)
        with self.assertRaises(W.Problem) as revoked:
            evidence.tool_read(root, aid, "run", view="raw")
        self.assertEqual(revoked.exception.code, "resource_denied")

    def test_resume_preserves_human_input_for_live_guard_without_breaking_forks(self):
        status, thread = self.call("POST", body={"permissionMode": "full", "confirmFullAccess": True})
        self.assertEqual(status, 200, thread)
        ident = thread["id"]
        directory = self.root / ident
        directory.mkdir(parents=True, exist_ok=True)

        # Turn 1: real user message.
        with patch.dict(os.environ, permissions.launch_intent(directory, "检查本机日志和配置")):
            text1, verified1 = permissions.runner_intent(directory, None, managed=True)
            permissions.bind_intent("run-1", ident, text1, verified=verified1)
        row1 = permissions.freeze("run-1", ident)
        self.assertEqual(row1["humanInput"], "检查本机日志和配置")
        self.assertEqual(row1["userRequests"], ["检查本机日志和配置"])

        # Turn 2: --resume after pause/interrupt (launch_intent with None).
        with patch.dict(os.environ, permissions.launch_intent(directory, None)):
            text2, verified2 = permissions.runner_intent(directory, None, managed=True)
            self.assertIsNone(text2)
            self.assertTrue(verified2)
            permissions.bind_intent("run-2", ident, text2, verified=verified2)
        row2 = permissions.freeze("run-2", ident)
        self.assertEqual(row2["humanInput"], "检查本机日志和配置")
        self.assertEqual(row2["intentVersion"], 1)
        # Should NOT duplicate the request in userRequests.
        self.assertEqual(row2["userRequests"], ["检查本机日志和配置"])

        # live_guard(..., full=True) (used by read_local_file) MUST succeed on resumed run-2!
        session = SimpleNamespace(dir=directory, run_id="run-2")
        token = set_call(
            dict(
                sessionId=ident,
                runId="run-2",
                actionId="act-2",
                role="executor",
                nativeExecutor=True,
            )
        )
        try:
            check = conversation_access.live_guard(session, full=True)
            self.assertEqual(check()["id"], ident)
        finally:
            reset_call(token)

        # Unverified launch (forged/missing nonce) MUST NOT inherit humanInput.
        permissions.bind_intent("run-unverified", ident, None, verified=False)
        row_bad = permissions.freeze("run-unverified", ident)
        self.assertNotIn("humanInput", row_bad)
        self.assertTrue(row_bad.get("intentUnavailable"))

    @unittest.skipUnless(os.name == "nt", "Windows project_process and .cmd shim execution")
    @patch.dict(os.environ)
    def test_project_process_allows_omitted_resource_id_and_rejects_wrong_resource_id(self):
        os.environ["HARNESS_DATA"] = str(self.root)
        folder = self.root / "proj-shell"
        folder.mkdir()
        status, project = W.handle("POST", "/api/v2/projects", {}, {"path": str(folder), "confirm": True}, self.sv)
        self.assertEqual(status, 200, project)
        rid = project["folderResourceId"]
        status, thread = self.call(
            "POST",
            body=dict(projectId=project["id"], permissionMode="full", confirmFullAccess=True, sandboxDraft=False),
        )
        self.assertEqual(status, 200, thread)
        ident = thread["id"]
        directory = self.root / ident
        runtime = W.RT.register(directory, os.getpid())
        projects.snapshot(ident)
        permissions.freeze(runtime["run_id"], ident)
        root = W.workspace(projects.conversation(ident)["workspaceId"])["path"]
        source = dict(
            sessionId=ident,
            runId=runtime["run_id"],
            actionId=uuid4().hex,
            nativeExecutor=True,
            role="executor",
            logicalTaskId=uuid4().hex,
            tool="run_project_shell",
        )
        token = set_call(source)
        self.addCleanup(reset_call, token)

        receipt = project_processes.start(
            root,
            source,
            dict(
                argv=[sys.executable, "-c", "print('hello-project-process')"],
                timeout=10,
                outside_reason=None,
                yield_time_ms=5000,
                resource_id=rid,
            ),
            directory,
            lambda: None,
        )
        self.assertTrue(receipt.get("ok"), receipt)
        self.assertEqual(receipt.get("resourceId"), rid)
        op_id = receipt["operationId"]

        # Polling with omitted resource_id succeeds and validates the operation's actual resource.
        polled = project_processes.query(root, source, {"operation_id": op_id, "after": 0}, directory, lambda: None)
        self.assertTrue(polled.get("ok"), polled)
        self.assertIn("hello-project-process", polled.get("output", ""))

        # Polling with an explicit WRONG resource_id still raises 403 wrong_source.
        with self.assertRaises(W.Problem) as wrong:
            project_processes.query(
                root,
                source,
                {"operation_id": op_id, "resource_id": "wrong-resource-id", "after": 0},
                directory,
                lambda: None,
            )
        self.assertEqual(wrong.exception.code, "wrong_source")

    @unittest.skipUnless(os.name == "nt", "Windows .cmd/.bat shim resolution")
    def test_owned_process_resolves_cmd_shims_on_path_without_cwd_hijack(self):
        mod = _load_owned_process_module()
        shim_dir = self.root / "bin with space"
        shim_dir.mkdir()
        (shim_dir / "fake-npm").write_text("#!/bin/sh\necho POSIX\n", encoding="ascii")
        (shim_dir / "fake-npm.cmd").write_text("@echo off\r\necho SHIM_OK %~1\r\n", encoding="ascii")

        untrusted_cwd = self.root / "untrusted-repo"
        untrusted_cwd.mkdir()
        (untrusted_cwd / "fake-npm.cmd").write_text("@echo off\r\necho HIJACKED\r\n", encoding="ascii")

        env = dict(os.environ, PATH=str(shim_dir) + os.pathsep + os.environ.get("PATH", ""))

        # 1. Bare command resolves to PATH's .cmd, NOT untrusted CWD's fake-npm.cmd, and skips extensionless POSIX script.
        resolved = mod._resolve_windows_argv(["fake-npm", "test"], str(untrusted_cwd), env)
        self.assertEqual(Path(resolved[0]).resolve(), (shim_dir / "fake-npm.cmd").resolve())
        self.assertEqual(resolved[1:], ["test"])

        # 2. Explicit path without extension prefers .cmd shim over extensionless POSIX script.
        explicit = mod._resolve_windows_argv([str(shim_dir / "fake-npm"), "build"], str(untrusted_cwd), env)
        self.assertEqual(Path(explicit[0]).resolve(), (shim_dir / "fake-npm.cmd").resolve())

        # 3. End-to-end execution through real owned-process.py controller + member succeeds with bare command name!
        cfg = dict(
            mode="command",
            argv=["fake-npm", "e2e-arg"],
            cwd=str(untrusted_cwd),
            extraEnv={"PATH": env["PATH"]},
            tty=False,
            nonce="cmd-shim-nonce",
            stopFile=str(self.root / "stop.json"),
            readyFile=str(self.root / "ready.json"),
            exitFile=str(self.root / "exit.json"),
            ownerPid=os.getpid(),
            ownerIdentity=W.RT.identity(os.getpid()),
        )
        cfg_path = self.root / "cmd-shim.json"
        W.atomic_json(cfg_path, cfg)
        proc = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve().parents[1] / "bin" / "owned-process.py"), "--config", str(cfg_path)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SHIM_OK e2e-arg", proc.stdout)
        self.assertNotIn("HIJACKED", proc.stdout)

        # 4. Genuinely missing command exits cleanly with 127 and readable stderr (no raw Python traceback).
        missing_cfg = dict(cfg, argv=["definitely-not-a-real-command-xyz"], nonce="missing-nonce",
                           exitFile=str(self.root / "missing-exit.json"), readyFile=str(self.root / "missing-ready.json"))
        missing_path = self.root / "missing.json"
        W.atomic_json(missing_path, missing_cfg)
        proc_missing = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve().parents[1] / "bin" / "owned-process.py"), "--config", str(missing_path)],
            capture_output=True,
            text=True,
            encoding="utf8",
            errors="replace",
            timeout=15,
        )
        self.assertEqual(proc_missing.returncode, 127)
        self.assertNotIn("Traceback", proc_missing.stderr)
        self.assertIn("definitely-not-a-real-command-xyz", proc_missing.stderr)


if __name__ == "__main__":
    unittest.main()
