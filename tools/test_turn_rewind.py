"""Turn rewind, disk rollback, undo rewind, queued cancel, and clean CLI continuation tests."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from loop import event_index as EI
from loop import operations as OPS
from loop import turn_rewind as TR
from loop import workbench as W
from loop.windows_paths import io_path, resolve_path


def _find_git_exe() -> str | None:
    if os.environ.get("HARNESS_GIT") and Path(os.environ["HARNESS_GIT"]).is_file():
        return os.environ["HARNESS_GIT"]
    return shutil.which("git")


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    exe = _find_git_exe()
    if not exe:
        raise unittest.SkipTest("git executable unavailable")
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="Test Bot",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test Bot",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    return subprocess.run(
        [exe, "-c", "core.autocrlf=false", "-c", "core.longpaths=true", "-C", str(cwd), *args],
        capture_output=True,
        check=True,
        env=env,
    )


def _file_receipts(run_id: str, root: Path, *paths: str):
    """Make the offline fixture's explicitly listed edits verifiable at turn end."""
    for path in paths:
        file = root / path
        row = dict(act="tool", run_id=run_id, state="completed", ok=True, args={"relative_path": path})
        if file.is_file():
            yield dict(row, tool="write_project_file", afterSha256=W.digest(file.read_bytes()))
        else:
            yield dict(row, tool="delete_project_file")


def _write_events(events_path: Path, rows: list[dict]) -> None:
    lines = []
    for seq, row in enumerate(rows, 1):
        rec = {"seq": seq, "t": "12:00:00", "at": 1700000000.0 + seq}
        rec.update(row)
        lines.append(json.dumps(rec, ensure_ascii=False))
    events_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8", newline="\n")


def _load_run_task_module():
    app_root = Path(__file__).resolve().parent.parent
    script = app_root / "bin" / "run-task.py"
    spec = importlib.util.spec_from_file_location("run_task_test_mod", script)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TurnRewindTests(unittest.TestCase):
    def setUp(self):
        temporary = io_path(tempfile.gettempdir(), tree=True)
        self.temp = tempfile.TemporaryDirectory(prefix="modot-rewind-test-", dir=temporary)
        self.addCleanup(self.temp.cleanup)
        self.root = resolve_path(self.temp.name, strict=True)

        p = patch.object(W.P, "data_root", return_value=self.root)
        p.start()
        self.addCleanup(p.stop)

        git_bin = _find_git_exe()
        env_patch = {
            "HARNESS_HOOKS": str(self.root / "no-user-hooks.json"),
            "HARNESS_HABITS": str(self.root / "owned-habits.md"),
            "HARNESS_HABITS_INDEX": str(self.root / "owned-habits.json"),
            "HARNESS_BASELINE_HITS": str(self.root / "baseline-hits.jsonl"),
        }
        if git_bin:
            env_patch["HARNESS_GIT"] = git_bin
        ep = patch.dict("os.environ", env_patch)
        ep.start()
        self.addCleanup(ep.stop)

        root = self.root
        self.active_procs: dict[str, object] = {}

        class FakeServer:
            APP = root
            POLICY = "trusted"

            def __init__(self, procs_map):
                self._procs = procs_map

            def _start(self, text, cwd, blank, *, reserved_sid=None):
                ident = reserved_sid or "session-" + str(len(list((root / "runs").glob("session-*"))))
                d = root / "runs" / ident
                d.mkdir(parents=True, exist_ok=True)
                (d / "cwd.txt").write_text(cwd, encoding="utf-8")
                return 200, {"session": ident}

            def _resolve_sid(self, ident):
                p_runs = root / "runs" / ident
                if p_runs.is_dir():
                    return p_runs
                p_direct = root / ident
                return p_direct if p_direct.is_dir() else None

            def _active_proc(self, d):
                proc = self._procs.get(d.name)
                if proc is not None and proc.poll() is None:
                    return proc
                return None

            def _continue(self, directory, text, **kwargs):
                return 200, {"text": text, "policy": kwargs.get("policy")}

        self.sv = FakeServer(self.active_procs)

        def _join_record_worker():
            from loop import conversation_record as CR

            with CR._queue:
                worker = CR._worker
            if worker is not None:
                worker.join(timeout=5)

        self.addCleanup(_join_record_worker)

    def call(self, method: str, suffix: str = "", body: dict | None = None):
        return W.handle(method, "/api/v2/conversations/threads" + suffix, {}, body or {}, self.sv)

    def _create_thread(self, title: str = "测试对话") -> tuple[str, Path]:
        code, item = self.call("POST", body={"title": title})
        self.assertEqual(code, 200, item)
        cid = item["id"]
        run_dir = self.sv._resolve_sid(cid)
        assert run_dir is not None
        return cid, run_dir

    # ------------------------------------------------------------------
    # 1. 原生 API 撤回 + 截断前导 run_config/execution_config + session 完整恢复
    # ------------------------------------------------------------------
    def test_native_api_rewind_restores_session_and_truncates_prelude_and_runtime(self):
        cid, run_dir = self._create_thread("原生API撤回")
        ev_path = run_dir / "events.jsonl"
        sess_path = run_dir / "session.json"
        rt_path = run_dir / "runtime.json"
        task_md = run_dir / "task.md"
        task_md.write_text("第一句\n", encoding="utf-8")

        # 回合 1 检查点（空会话之前无 session.json）
        TR.capture_turn_checkpoint(run_dir, "run-1", [], session_path=sess_path, conversation_id=cid)
        turn1_events = [
            {"run_id": "run-1", "act": "execution_config", "crew": "l0"},
            {"run_id": "run-1", "act": "run_config", "crew": "l0"},
            {"run_id": "run-1", "act": "model", "chain": ["api-model"]},
            {"run_id": "run-1", "act": "user", "text": "第一句"},
            {"run_id": "run-1", "act": "say", "role": "executor", "turn": 1, "text": "收到第一句"},
            {"run_id": "run-1", "act": "end", "status": "success", "turns": 1},
        ]
        _write_events(ev_path, turn1_events)
        sess_turn1 = {
            "id": cid,
            "run_id": "run-1",
            "status": "success",
            "task": "第一句",
            "final": "收到第一句",
            "msgs": [
                {"role": "user", "content": "第一句"},
                {"role": "assistant", "content": "收到第一句"},
            ],
        }
        sess_path.write_text(json.dumps(sess_turn1, ensure_ascii=False), encoding="utf-8")

        # 回合 2 检查点（捕获回合 1 的完整 session.json）
        TR.capture_turn_checkpoint(run_dir, "run-2", [], session_path=sess_path, conversation_id=cid)
        att_list = [{"id": "att-1", "name": "spec.txt", "mime": "text/plain"}]
        turn2_events = [
            {"run_id": "run-2", "act": "execution_config", "crew": "l0"},
            {"run_id": "run-2", "act": "run_config", "crew": "l0"},
            {"run_id": "run-2", "act": "model", "chain": ["api-model"]},
            {"run_id": "run-2", "act": "user", "text": "第二句要撤回", "attachments": att_list},
            {"run_id": "run-2", "act": "say", "role": "executor", "turn": 1, "text": "第二句回复"},
            {"run_id": "run-2", "act": "end", "status": "failed", "turns": 1, "why": "boom"},
        ]
        _write_events(ev_path, turn1_events + turn2_events)
        sess_turn2 = {
            **sess_turn1,
            "run_id": "run-2",
            "status": "failed",
            "task": "第二句要撤回",
            "final": "第二句回复",
            "msgs": sess_turn1["msgs"] + [
                {"role": "user", "content": "第二句要撤回"},
                {"role": "assistant", "content": "第二句回复"},
            ],
        }
        sess_path.write_text(json.dumps(sess_turn2, ensure_ascii=False), encoding="utf-8")
        rt_path.write_text(json.dumps({"run_id": "run-2", "state": "failed", "outcome": "failed"}), encoding="utf-8")

        _, _, meta_before = EI.page(ev_path, limit=1, tail=True, background_verify=False)
        gen_before = meta_before["generation"]

        # 并发校验：错误 expectedGeneration / expectedRunId 应 409 拒绝
        code_bad_gen, body_bad_gen = self.call("POST", f"/{cid}/rewind", {"expectedGeneration": "wrong-gen"})
        self.assertEqual(code_bad_gen, 409)
        self.assertEqual(body_bad_gen["code"], "generation_conflict")

        code_bad_run, body_bad_run = self.call("POST", f"/{cid}/rewind", {"expectedRunId": "run-999"})
        self.assertEqual(code_bad_run, 409)
        self.assertEqual(body_bad_run["code"], "run_mismatch")

        # 正常撤回第 2 轮
        code, res = self.call(
            "POST",
            f"/{cid}/rewind",
            {"target": "last_turn", "restoreFiles": True, "expectedGeneration": gen_before, "expectedRunId": "run-2"},
        )
        self.assertEqual(code, 200, res)
        self.assertTrue(res["ok"])
        self.assertTrue(res["rewindId"])
        self.assertEqual(res["restoredText"], "第二句要撤回")
        self.assertEqual(res["restoredAttachments"], att_list)
        self.assertEqual(res["remainingTurns"], 1)
        self.assertFalse(res["stoppedRunning"])
        self.assertFalse(res["cliSessionReset"])
        self.assertNotEqual(res["generation"], gen_before)
        self.assertEqual(res["fileRollback"]["status"], "no_changes")

        # events.jsonl 中不残留任何 run-2 的 run_config / execution_config / user / say / end
        rem_rows = [json.loads(ln) for ln in ev_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(rem_rows), len(turn1_events))
        self.assertTrue(all(r.get("run_id") == "run-1" for r in rem_rows))

        # session.json 精确还原至回合 1 快照（100% 忘掉回合 2）
        restored_sess = json.loads(sess_path.read_text(encoding="utf-8"))
        self.assertEqual(restored_sess, sess_turn1)

        # runtime.json 终态残留已清理为 idle
        self.assertEqual(W.RT.status(run_dir)["state"], "idle")

        # 再撤回第 1 轮 -> remainingTurns == 0，task.md 重置为空，session.json 移除
        code2, res2 = self.call("POST", f"/{cid}/rewind", {})
        self.assertEqual(code2, 200, res2)
        self.assertEqual(res2["remainingTurns"], 0)
        self.assertEqual(res2["restoredText"], "第一句")
        self.assertEqual(ev_path.read_text(encoding="utf-8"), "")
        self.assertFalse(sess_path.exists())
        self.assertEqual(task_md.read_text(encoding="utf-8").strip(), "")

        # 无剩余用户消息时再次撤回返回 409 nothing_to_rewind
        code3, res3 = self.call("POST", f"/{cid}/rewind", {})
        self.assertEqual(code3, 409)
        self.assertEqual(res3["code"], "nothing_to_rewind")

    # ------------------------------------------------------------------
    # 2. Git 仓库自动回滚（修改/新增/删除/保留已有脏改动/过滤临时文件/不改 .git/index）
    # ------------------------------------------------------------------
    def test_git_file_rollback_and_undo_preserves_index_and_prior_dirty_edits(self):
        cid, run_dir = self._create_thread("Git回滚测试")
        repo = self.root / "git-repo"
        repo.mkdir()
        _run_git(repo, "init")
        (repo / "clean_mod.py").write_text("v0 clean mod\n", encoding="utf-8")
        (repo / "clean_del.py").write_text("v0 clean del\n", encoding="utf-8")
        (repo / "dirty_untouched.py").write_text("v0 head\n", encoding="utf-8")
        (repo / "dirty_mod_again.py").write_text("v0 head\n", encoding="utf-8")
        (repo / "staged_keep.py").write_text("v0 head\n", encoding="utf-8")
        _run_git(repo, "add", ".")
        _run_git(repo, "commit", "-m", "initial commit")

        # 本轮之前用户自己已有脏改动、未跟踪文件与暂存区改动
        (repo / "dirty_untouched.py").write_text("user pre-turn dirty untouched\n", encoding="utf-8")
        (repo / "dirty_mod_again.py").write_text("user pre-turn dirty v1\n", encoding="utf-8")
        (repo / "pre_untracked.txt").write_text("user pre-turn untracked\n", encoding="utf-8")
        (repo / "staged_keep.py").write_text("user staged v1\n", encoding="utf-8")
        _run_git(repo, "add", "staged_keep.py")

        index_sha_before = hashlib.sha256((repo / ".git" / "index").read_bytes()).hexdigest()

        # 回合前捕获检查点
        TR.capture_turn_checkpoint(run_dir, "run-git-1", [repo], session_path=run_dir / "session.json", conversation_id=cid)

        from loop import change_history as history
        ws = W.register(str(repo))
        paths = ["clean_mod.py", "clean_del.py", "newdir/sub/added.py", "dirty_mod_again.py"]
        before = {p: W.digest((repo / p).read_bytes()) if (repo / p).is_file() else None for p in paths}
        history.prepare(cid, {"id": "res-code", "path": str(repo)}, ws, {
            "id": "git-edit", "operation": "write", "source": {"runId": "run-git-1", "actor": "agent"},
            "target": {"relative_paths": paths},
        })

        # 模拟本轮执行产生的文件改动 + 应被过滤的临时/忽略文件
        (repo / "clean_mod.py").write_text("agent edited clean_mod\n", encoding="utf-8")
        (repo / "clean_del.py").unlink()
        (repo / "newdir" / "sub").mkdir(parents=True)
        (repo / "newdir" / "sub" / "added.py").write_text("agent created file\n", encoding="utf-8")
        (repo / "dirty_mod_again.py").write_text("agent overwrote dirty v2\n", encoding="utf-8")
        history.finish(cid, "git-edit", ws, verified=[
            {"path": p, "before": before[p],
             "after": W.digest((repo / p).read_bytes()) if (repo / p).is_file() else None}
            for p in paths
        ])
        (repo / ".agents").mkdir(exist_ok=True)
        (repo / ".agents" / "mcp_config.json").write_text('{"_modotEphemeral": true}\n', encoding="utf-8")
        (repo / ".mcp.json").write_text('{"MODOT_MCP_TOKEN": "tok", "cmd": "loop.modot_mcp_server"}\n', encoding="utf-8")
        (repo / "node_modules" / "pkg").mkdir(parents=True, exist_ok=True)
        (repo / "node_modules" / "pkg" / "index.js").write_text("ignored\n", encoding="utf-8")

        _write_events(
            run_dir / "events.jsonl",
            [
                {"run_id": "run-git-1", "act": "run_config", "crew": "l0"},
                {"run_id": "run-git-1", "act": "user", "text": "改几个文件"},
                {"run_id": "run-git-1", "act": "say", "role": "executor", "turn": 1, "text": "改好了"},
                {"run_id": "run-git-1", "act": "end", "status": "success", "turns": 1},
            ],
        )

        # 撤回并自动回滚磁盘文件
        code, res = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(code, 200, res)
        fb = res["fileRollback"]
        self.assertEqual(fb["status"], "rolled_back", fb)
        self.assertEqual(sorted(fb["restored"]), ["clean_del.py", "clean_mod.py", "dirty_mod_again.py"])
        self.assertEqual(fb["removed"], ["newdir/sub/added.py"])
        self.assertEqual(fb["skipped"], [])

        # 验证磁盘文件内容与本轮前精确一致，且绝不触碰用户原有脏改动或 .git/index
        self.assertEqual((repo / "clean_mod.py").read_text(encoding="utf-8"), "v0 clean mod\n")
        self.assertEqual((repo / "clean_del.py").read_text(encoding="utf-8"), "v0 clean del\n")
        self.assertFalse((repo / "newdir" / "sub" / "added.py").exists())
        self.assertFalse((repo / "newdir").exists())
        self.assertEqual((repo / "dirty_mod_again.py").read_text(encoding="utf-8"), "user pre-turn dirty v1\n")
        self.assertEqual((repo / "dirty_untouched.py").read_text(encoding="utf-8"), "user pre-turn dirty untouched\n")
        self.assertEqual((repo / "pre_untracked.txt").read_text(encoding="utf-8"), "user pre-turn untracked\n")
        self.assertTrue((repo / ".agents" / "mcp_config.json").exists())
        self.assertTrue((repo / ".mcp.json").exists())
        self.assertTrue((repo / "node_modules" / "pkg" / "index.js").exists())
        index_sha_after = hashlib.sha256((repo / ".git" / "index").read_bytes()).hexdigest()
        self.assertEqual(index_sha_after, index_sha_before)

        # 一键撤销撤回：应恢复对话记录 AND 恢复所有被回滚/删除的磁盘文件！
        rewind_id = res["rewindId"]
        ucode, ures = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rewind_id})
        self.assertEqual(ucode, 200, ures)
        self.assertTrue(ures["ok"])
        self.assertEqual(ures["rewindId"], rewind_id)
        self.assertEqual(sorted(ures["restoredFiles"]), ["clean_del.py", "clean_mod.py", "dirty_mod_again.py", "newdir/sub/added.py"])
        self.assertEqual(ures["warnings"], [])

        self.assertEqual((repo / "clean_mod.py").read_text(encoding="utf-8"), "agent edited clean_mod\n")
        self.assertFalse((repo / "clean_del.py").exists())
        self.assertEqual((repo / "newdir" / "sub" / "added.py").read_text(encoding="utf-8"), "agent created file\n")
        self.assertEqual((repo / "dirty_mod_again.py").read_text(encoding="utf-8"), "agent overwrote dirty v2\n")
        self.assertEqual(len((run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()), 4)

        # 重复撤销同一 rewindId 必须 409 rewind_undo_expired
        ucode2, ures2 = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rewind_id})
        self.assertEqual(ucode2, 409)
        self.assertEqual(ures2["code"], "rewind_undo_expired")

    def test_git_head_advanced_and_detached_handling(self):
        cid, run_dir = self._create_thread("Git HEAD 推进测试")
        repo = self.root / "git-head-repo"
        repo.mkdir()
        _run_git(repo, "init")
        (repo / "app.py").write_text("v1\n", encoding="utf-8")
        _run_git(repo, "add", ".")
        _run_git(repo, "commit", "-m", "c1")

        TR.capture_turn_checkpoint(run_dir, "run-commit", [repo], conversation_id=cid)
        (repo / "app.py").write_text("v2 committed\n", encoding="utf-8")
        _run_git(repo, "add", "app.py")
        _run_git(repo, "commit", "-m", "c2")
        head_c2 = _run_git(repo, "rev-parse", "HEAD").stdout.decode().strip()

        _write_events(
            run_dir / "events.jsonl",
            [
                {"run_id": "run-commit", "act": "user", "text": "提交一版"},
                *_file_receipts("run-commit", repo, "app.py"),
                {"run_id": "run-commit", "act": "end", "status": "success"},
            ],
        )

        code, res = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["fileRollback"]["status"], "partial")
        self.assertTrue(res["fileRollback"]["warnings"])
        # 工作区文件还原且不破坏提交历史
        self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "v1\n")
        self.assertEqual(_run_git(repo, "rev-parse", "HEAD").stdout.decode().strip(), head_c2)

        # 分离头状态下绝不破坏工作区或提交，返回 partial + warnings
        _run_git(repo, "checkout", "--force", "--detach", head_c2)
        TR.capture_turn_checkpoint(run_dir, "run-detach", [repo], conversation_id=cid)
        (repo / "app.py").write_text("v3 detached\n", encoding="utf-8")
        _run_git(repo, "add", "app.py")
        _run_git(repo, "commit", "-m", "c3-detached")
        _write_events(
            run_dir / "events.jsonl",
            [
                {"run_id": "run-detach", "act": "user", "text": "分离头提交"},
                {"run_id": "run-detach", "act": "end", "status": "success"},
            ],
        )
        code_d, res_d = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(code_d, 200, res_d)
        self.assertEqual(res_d["fileRollback"]["status"], "partial")
        self.assertTrue(res_d["fileRollback"]["warnings"])
        self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "v3 detached\n")

    # ------------------------------------------------------------------
    # 3. 非 Git 普通目录文件回滚 + 撤销撤回（含新消息后拒绝撤销）
    # ------------------------------------------------------------------
    def test_non_git_file_rollback_and_undo_expired_after_new_message(self):
        cid, run_dir = self._create_thread("非Git回滚测试")
        folder = self.root / "plain-folder"
        folder.mkdir()
        (folder / "keep.txt").write_text("keep me\n", encoding="utf-8")
        (folder / "edit.txt").write_text("before edit\n", encoding="utf-8")
        (folder / "gone.txt").write_text("before delete\n", encoding="utf-8")

        TR.capture_turn_checkpoint(run_dir, "run-fs-1", [folder], conversation_id=cid)

        (folder / "edit.txt").write_text("after edit\n", encoding="utf-8")
        (folder / "gone.txt").unlink()
        (folder / "nested").mkdir()
        (folder / "nested" / "created.txt").write_text("brand new\n", encoding="utf-8")

        ev_path = run_dir / "events.jsonl"
        _write_events(
            ev_path,
            [
                {"run_id": "run-fs-0", "act": "user", "text": "第0轮"},
                {"run_id": "run-fs-0", "act": "say", "role": "executor", "turn": 1, "text": "好的"},
                {"run_id": "run-fs-1", "act": "run_config", "crew": "l0"},
                {"run_id": "run-fs-1", "act": "user", "text": "改普通目录"},
                *_file_receipts("run-fs-1", folder, "edit.txt", "gone.txt", "nested/created.txt"),
                {"run_id": "run-fs-1", "act": "end", "status": "success"},
            ],
        )

        code, res = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["fileRollback"]["status"], "rolled_back")
        self.assertEqual(sorted(res["fileRollback"]["restored"]), ["edit.txt", "gone.txt"])
        self.assertEqual(res["fileRollback"]["removed"], ["nested/created.txt"])
        self.assertEqual((folder / "edit.txt").read_text(encoding="utf-8"), "before edit\n")
        self.assertEqual((folder / "gone.txt").read_text(encoding="utf-8"), "before delete\n")
        self.assertEqual((folder / "keep.txt").read_text(encoding="utf-8"), "keep me\n")
        self.assertFalse((folder / "nested" / "created.txt").exists())

        # 用户发出一条新消息（追加写入 events.jsonl，注意 event_index generation 不变但 size/total 变大）
        with ev_path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps({"seq": 99, "t": "12:05:00", "at": 1700000099.0, "run_id": "run-new", "act": "user", "text": "新消息"}, ensure_ascii=False) + "\n")

        ucode, ures = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": res["rewindId"]})
        self.assertEqual(ucode, 409)
        self.assertEqual(ures["code"], "rewind_undo_expired")
        # 磁盘与新消息均未被覆盖
        self.assertIn("新消息", ev_path.read_text(encoding="utf-8"))
        self.assertEqual((folder / "edit.txt").read_text(encoding="utf-8"), "before edit\n")

    # ------------------------------------------------------------------
    # 4. 外部 CLI 撤回（重置 externalSessionId + 关闭暖池）+ 下轮干净历史续接
    # ------------------------------------------------------------------
    def test_external_cli_rewind_resets_session_and_injects_clean_history_next_turn(self):
        cid, run_dir = self._create_thread("外部CLI撤回与干净续接")
        work_dir = self.root / "cli-work"
        work_dir.mkdir()

        def _bind_cli(data):
            th = data["threads"][cid]
            th["engineBinding"] = {
                "kind": "cli",
                "engine": "codex",
                "model": "gpt-6-luna",
                "externalSessionId": "ext-session-old-999",
            }
            th["externalSessions"] = {"codex": "ext-session-old-999"}
            th["engineWatermarks"] = {"cli:codex": 6}
            th["workResource"] = {
                "id": "wr-1",
                "name": "cli-work",
                "path": str(work_dir),
                "kind": "code",
                "permission": "read",
                "write": True,
            }
            th["resourceIds"] = ["wr-1"]

        W.change_registry(_bind_cli)

        ev_path = run_dir / "events.jsonl"
        sess_path = run_dir / "session.json"

        prior_events = [
            {"run_id": "cli-r1", "act": "run_config", "crew": "cli", "engine": "codex"},
            {"run_id": "cli-r1", "act": "user", "text": "第一轮：初始化项目结构"},
            {"run_id": "cli-r1", "act": "say", "role": "executor", "turn": 1, "text": "已完成项目初始化"},
            {"run_id": "cli-r1", "act": "end", "status": "success", "turns": 1},
            {"run_id": "cli-r2", "act": "run_config", "crew": "cli", "engine": "codex"},
            {"run_id": "cli-r2", "act": "user", "text": "第二轮：实现登录模块"},
            {"run_id": "cli-r2", "act": "say", "role": "executor", "turn": 1, "text": "登录模块已实现"},
            {"run_id": "cli-r2", "act": "end", "status": "success", "turns": 1},
        ]
        _write_events(ev_path, prior_events)
        sess_before_r3 = {
            "id": cid,
            "run_id": "cli-r2",
            "status": "success",
            "task": "第二轮：实现登录模块",
            "final": "登录模块已实现",
            "engineBinding": {
                "kind": "cli",
                "engine": "codex",
                "model": "gpt-6-luna",
                "externalSessionId": "ext-session-old-999",
            },
            "engineWatermarks": {"cli:codex": 4},
            "msgs": [
                {"role": "user", "content": "第一轮：初始化项目结构", "engine": "cli:codex"},
                {"role": "assistant", "content": "已完成项目初始化", "engine": "cli:codex"},
                {"role": "user", "content": "第二轮：实现登录模块", "engine": "cli:codex"},
                {"role": "assistant", "content": "登录模块已实现", "engine": "cli:codex"},
            ],
        }
        sess_path.write_text(json.dumps(sess_before_r3, ensure_ascii=False), encoding="utf-8")

        # 捕获第 3 轮前检查点
        TR.capture_turn_checkpoint(run_dir, "cli-r3", [work_dir], session_path=sess_path, conversation_id=cid)
        r3_events = [
            {"run_id": "cli-r3", "act": "run_config", "crew": "cli", "engine": "codex"},
            {"run_id": "cli-r3", "act": "user", "text": "第三轮错误指令：删库跑路"},
            {"run_id": "cli-r3", "act": "say", "role": "executor", "turn": 1, "text": "已执行危险操作"},
            {"run_id": "cli-r3", "act": "end", "status": "success", "turns": 1},
        ]
        _write_events(ev_path, prior_events + r3_events)

        from loop import cli_warm_pool as CWP

        with patch.object(CWP, "close_conversation_everywhere", return_value={"codex": True}) as mock_close:
            code, res = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})

        self.assertEqual(code, 200, res)
        mock_close.assert_called_once_with(cid, graceful=False)
        self.assertTrue(res["cliSessionReset"])
        self.assertEqual(res["remainingTurns"], 2)
        self.assertEqual(res["restoredText"], "第三轮错误指令：删库跑路")

        # registry.json 与 session.json 均已清空 externalSessionId 且置位 cliRewindNeedsContext=True
        th_after = W.registry()["threads"][cid]
        self.assertNotIn("externalSessionId", th_after["engineBinding"])
        self.assertNotIn("codex", th_after.get("externalSessions") or {})
        self.assertTrue(th_after.get("cliRewindNeedsContext"))

        sess_after = json.loads(sess_path.read_text(encoding="utf-8"))
        self.assertNotIn("externalSessionId", sess_after.get("engineBinding") or {})
        self.assertTrue(sess_after.get("cliRewindNeedsContext"))

        # 下轮通过 run-task.py 的外部 CLI 入口续接：应新建外部会话，注入 1..2 轮干净历史，绝不含被撤回的第 3 轮，并清除标记！
        run_task = _load_run_task_module()
        captured_call: dict = {}

        def _fake_run_cli_turn(**kwargs):
            captured_call.update(kwargs)
            return {
                "ok": True,
                "text": "已基于前两轮干净历史完成第三轮新需求",
                "externalSessionId": "ext-session-fresh-2026",
                "usage": {},
                "turnChanges": [],
            }

        from loop import cli_engines as CE
        from types import SimpleNamespace

        args = SimpleNamespace(
            task="",
            out=str(run_dir / "out.md"),
            say="第三轮新指令：补充单元测试",
            resume=str(run_dir),
            session="",
            cwd=str(work_dir),
            policy="workspace",
            force_lease=True,
            round=0,
            job="",
            scope="",
            contract="",
            trace="",
        )
        cur_thread = W.registry()["threads"][cid]
        acquired_leases = []
        orig_lease_cls = run_task.Lease

        def _tracked_lease(*l_args, **l_kwargs):
            inst = orig_lease_cls(*l_args, **l_kwargs)
            acquired_leases.append(inst)
            return inst

        try:
            with patch.object(run_task, "Lease", side_effect=_tracked_lease), patch.object(
                CE, "run_cli_turn", side_effect=_fake_run_cli_turn
            ):
                rc = run_task._execute_external_cli_engine(
                    args,
                    dict(cur_thread["engineBinding"]),
                    task_p=None,
                    trace=None,
                    resume_p=run_dir,
                    session_p=None,
                    task="",
                    out=run_dir / "out.md",
                    work_root=work_dir,
                    bound_thread=cur_thread,
                    execution_config=None,
                )
        finally:
            for inst in acquired_leases:
                try:
                    inst.release()
                except Exception:
                    pass

        self.assertEqual(rc, 0)
        self.assertEqual(captured_call.get("resume_session_id"), "")
        sent_prompt = str(captured_call.get("prompt") or "")
        self.assertIn("第三轮新指令：补充单元测试", sent_prompt)
        self.assertIn("第一轮：初始化项目结构", sent_prompt)
        self.assertIn("第二轮：实现登录模块", sent_prompt)
        self.assertNotIn("删库跑路", sent_prompt)
        self.assertNotIn("已执行危险操作", sent_prompt)

        # 启动后 cliRewindNeedsContext 已清除，且新 externalSessionId 已落盘
        th_next = W.registry()["threads"][cid]
        self.assertFalse(th_next.get("cliRewindNeedsContext"))
        self.assertEqual(th_next["engineBinding"].get("externalSessionId"), "ext-session-fresh-2026")
        sess_next = json.loads(sess_path.read_text(encoding="utf-8"))
        self.assertFalse(sess_next.get("cliRewindNeedsContext"))
        self.assertEqual((sess_next.get("engineBinding") or {}).get("externalSessionId"), "ext-session-fresh-2026")

        # 顺带验证 run-task.py 入口自动捕获了新回合的检查点
        cp_files = list((run_dir / "rewind-checkpoints").glob("*.json"))
        self.assertGreaterEqual(len(cp_files), 2)

    # ------------------------------------------------------------------
    # 5. 运行中撤回（stopIfRunning=False 拒绝 / True 停止并回滚 / 超时 409 stop_timeout）
    # ------------------------------------------------------------------
    def test_rewind_while_running_stops_process_and_cleans_residuals(self):
        cid, run_dir = self._create_thread("运行中撤回")
        folder = self.root / "running-folder"
        folder.mkdir()
        (folder / "f.txt").write_text("orig\n", encoding="utf-8")

        TR.capture_turn_checkpoint(run_dir, "run-live", [folder], conversation_id=cid)
        (folder / "f.txt").write_text("partial mid-run edit\n", encoding="utf-8")
        _write_events(
            run_dir / "events.jsonl",
            [
                {"run_id": "run-live", "act": "run_config", "crew": "l0"},
                {"run_id": "run-live", "act": "user", "text": "正在跑的一轮"},
                *_file_receipts("run-live", folder, "f.txt"),
            ],
        )
        (run_dir / "interrupt.json").write_text('{"note": "old"}\n', encoding="utf-8")
        (run_dir / OPS.PENDING_HEAD).write_text(
            json.dumps({"version": 1, "kind": "say", "request": {"text": "后续排队", "_request_id": "op-q1"}}),
            encoding="utf-8",
        )
        OPS.claim(self.root, "op-q1", f"/api/v2/conversations/threads/{cid}/send", {"text": "后续排队"})
        OPS.finish(self.root, "op-q1", 200, {"queued": True}, "queued")

        class FakeLiveProc:
            pid = 999991

            def __init__(self, ctrl_path: Path):
                self._ctrl = ctrl_path

            def poll(self):
                # 一旦 control.json 落盘即模拟进程退出
                return 0 if self._ctrl.exists() else None

        self.active_procs[cid] = FakeLiveProc(run_dir / "control.json")

        # stopIfRunning=False 必须拒绝
        code_no, res_no = self.call("POST", f"/{cid}/rewind", {"stopIfRunning": False})
        self.assertEqual(code_no, 409)
        self.assertEqual(res_no["code"], "active_run")

        from loop import cli_warm_pool as CWP

        with patch.object(CWP, "abort_conversation_everywhere", return_value={}) as mock_abort:
            code_ok, res_ok = self.call("POST", f"/{cid}/rewind", {"stopIfRunning": True, "restoreFiles": True})

        self.assertEqual(code_ok, 200, res_ok)
        mock_abort.assert_called_once_with(cid)
        self.assertTrue(res_ok["stoppedRunning"])
        self.assertEqual(res_ok["restoredText"], "正在跑的一轮")
        self.assertEqual((folder / "f.txt").read_text(encoding="utf-8"), "orig\n")
        self.assertFalse((run_dir / "interrupt.json").exists())
        self.assertFalse((run_dir / OPS.PENDING_HEAD).exists())
        self.assertEqual(OPS.get(self.root, "op-q1")["state"], "not_dispatched")

    def test_rewind_running_stop_timeout_returns_409(self):
        cid, run_dir = self._create_thread("停止超时测试")
        _write_events(run_dir / "events.jsonl", [{"run_id": "run-stuck", "act": "user", "text": "卡住了"}])

        class StuckProc:
            pid = 999992

            def poll(self):
                return None

        self.active_procs[cid] = StuckProc()
        with patch.object(TR, "STOP_WAIT_TIMEOUT_SEC", 0.25):
            code, res = self.call("POST", f"/{cid}/rewind", {"stopIfRunning": True})
        self.assertEqual(code, 409)
        self.assertEqual(res["code"], "stop_timeout")

    # ------------------------------------------------------------------
    # 6. 排队中 target="queued" 撤回（不触碰运行中回合或磁盘，已抢占则 409）
    # ------------------------------------------------------------------
    def test_queued_target_cancels_pending_without_touching_running_turn_or_files(self):
        cid, run_dir = self._create_thread("排队撤回")
        folder = self.root / "queued-folder"
        folder.mkdir()
        (folder / "live.txt").write_text("live run data\n", encoding="utf-8")

        def _add_att(data):
            data["threads"][cid]["attachments"] = {
                "a1": {"id": "a1", "name": "notes.md", "mime": "text/markdown", "size": 12}
            }

        W.change_registry(_add_att)

        ev_path = run_dir / "events.jsonl"
        _write_events(ev_path, [{"run_id": "run-cur", "act": "user", "text": "当前运行中消息"}])

        req_id = "op-queued-123"
        OPS.claim(self.root, req_id, f"/api/v2/conversations/threads/{cid}/send", {"text": "排队里的追问"})
        OPS.finish(self.root, req_id, 200, {"queued": True}, "queued")
        (run_dir / OPS.PENDING_HEAD).write_text(
            json.dumps(
                {
                    "version": 1,
                    "kind": "say",
                    "state": "waiting",
                    "request": {
                        "text": "排队里的追问",
                        "_request_id": req_id,
                        "attachment_ids": ["a1"],
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        class LiveProc:
            pid = 999993

            def poll(self):
                return None

        self.active_procs[cid] = LiveProc()

        code, res = self.call("POST", f"/{cid}/rewind", {"target": "queued"})
        self.assertEqual(code, 200, res)
        self.assertTrue(res["ok"])
        self.assertTrue(res["cancelledQueued"])
        self.assertEqual(res["restoredText"], "排队里的追问")
        self.assertEqual(len(res["restoredAttachments"]), 1)
        self.assertEqual(res["restoredAttachments"][0]["name"], "notes.md")

        # 排队文件已清除、operations 置为 not_dispatched，运行中事件与磁盘毫发无损
        self.assertFalse((run_dir / OPS.PENDING_HEAD).exists())
        self.assertEqual(OPS.get(self.root, req_id)["state"], "not_dispatched")
        self.assertIn("当前运行中消息", ev_path.read_text(encoding="utf-8"))
        self.assertEqual((folder / "live.txt").read_text(encoding="utf-8"), "live run data\n")

        # 若队列已被抢占执行（存在 pending-after.claimed.json 且无等待队列），返回 409
        (run_dir / "pending-after.claimed.json").write_text('{"kind":"say"}\n', encoding="utf-8")
        code2, res2 = self.call("POST", f"/{cid}/rewind", {"target": "queued"})
        self.assertEqual(code2, 409)
        self.assertEqual(res2["code"], "queued_already_claimed")

    # ------------------------------------------------------------------
    # 7. 老历史无检查点安全降级（不盲改磁盘，重建干净 session.json）
    # ------------------------------------------------------------------
    def test_no_checkpoint_degrades_safely_and_rebuilds_clean_session(self):
        cid, run_dir = self._create_thread("无检查点历史轮次")
        ev_path = run_dir / "events.jsonl"
        sess_path = run_dir / "session.json"
        _write_events(
            ev_path,
            [
                {"run_id": "old-1", "act": "user", "text": "老问题1"},
                {"run_id": "old-1", "act": "say", "role": "executor", "turn": 1, "text": "老回答1"},
                {"run_id": "old-1", "act": "end", "status": "success"},
                {"run_id": "old-2", "act": "user", "text": "老问题2（要撤回）"},
                {"run_id": "old-2", "act": "say", "role": "executor", "turn": 1, "text": "老回答2"},
                {"run_id": "old-2", "act": "end", "status": "success"},
            ],
        )
        sess_path.write_text(
            json.dumps(
                {
                    "id": cid,
                    "run_id": "old-2",
                    "status": "success",
                    "msgs": [
                        {"role": "user", "content": "老问题1"},
                        {"role": "assistant", "content": "老回答1"},
                        {"role": "user", "content": "老问题2（要撤回）"},
                        {"role": "assistant", "content": "老回答2"},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        code, res = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["fileRollback"]["status"], "no_checkpoint")
        self.assertTrue(res["fileRollback"]["warnings"])
        self.assertEqual(res["remainingTurns"], 1)

        rebuilt = json.loads(sess_path.read_text(encoding="utf-8"))
        self.assertEqual(len(rebuilt["msgs"]), 2)
        self.assertEqual(rebuilt["msgs"][0]["content"], "老问题1")
        self.assertEqual(rebuilt["msgs"][1]["content"], "老回答1")
        self.assertNotIn("老问题2", json.dumps(rebuilt, ensure_ascii=False))

    # ------------------------------------------------------------------
    # 8. 严格 403 准入拒绝（subtaskOf / readonlyEvidence / scheduled / archived）
    # ------------------------------------------------------------------
    def test_forbidden_thread_types_return_403(self):
        cases = [
            ("subtaskOf", {"subtaskOf": {"parentId": "p1", "subtaskId": "s1"}}),
            ("readonlyEvidence", {"readonlyEvidence": True}),
            ("scheduledPlanId", {"scheduledPlanId": "plan-1"}),
            ("scheduledRun", {"scheduledRun": {"planId": "plan-1"}}),
            ("archived", {"archived": True}),
        ]
        for label, patch_fields in cases:
            with self.subTest(label=label):
                cid, run_dir = self._create_thread(f"禁止-{label}")
                _write_events(run_dir / "events.jsonl", [{"run_id": "r1", "act": "user", "text": "hello"}])
                W.change_registry(lambda data, pf=patch_fields: data["threads"][cid].update(pf))

                c1, r1 = self.call("POST", f"/{cid}/rewind", {})
                self.assertEqual(c1, 403, (label, r1))

                c2, r2 = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": "abcdef0123456789"})
                self.assertEqual(c2, 403, (label, r2))

    # ------------------------------------------------------------------
    # 9. 检查点最多保留 5 份 + 备份最多保留 3 份 + 孤立 blob 自动清理
    # ------------------------------------------------------------------
    def test_checkpoint_and_backup_retention_and_orphan_blob_gc(self):
        cid, run_dir = self._create_thread("容量裁剪与GC")
        folder = self.root / "gc-folder"
        folder.mkdir()

        old_blobs: list[str] = []
        for idx in range(7):
            content = f"unique-payload-{idx}\n".encode("utf-8")
            (folder / "data.txt").write_bytes(content)
            cp = TR.capture_turn_checkpoint(run_dir, f"run-gc-{idx}", [folder], conversation_id=cid)
            old_blobs.append(cp["workspaces"][0]["files"]["data.txt"]["blob"])
            time.sleep(0.005)

        cp_files = sorted((run_dir / "rewind-checkpoints").glob("*.json"))
        self.assertEqual(len(cp_files), TR.MAX_CHECKPOINTS)
        # 最早 2 份检查点的孤立 blob 已被回收，最近 5 份的 blob 仍完好保留
        blobs_dir = run_dir / "rewind-blobs"
        self.assertFalse((blobs_dir / old_blobs[0]).exists())
        self.assertFalse((blobs_dir / old_blobs[1]).exists())
        for kept in old_blobs[2:]:
            self.assertTrue((blobs_dir / kept).exists())

        # 连续 4 次撤回，备份目录最多保留 3 份
        ev_path = run_dir / "events.jsonl"
        for i in range(4):
            _write_events(ev_path, [{"run_id": f"bk-{i}", "act": "user", "text": f"msg-{i}"}])
            c, r = self.call("POST", f"/{cid}/rewind", {"restoreFiles": False})
            self.assertEqual(c, 200, r)
            time.sleep(0.005)
        backup_dirs = [p for p in (run_dir / "rewind-backups").iterdir() if p.is_dir()]
        self.assertEqual(len(backup_dirs), TR.MAX_BACKUPS)

    def test_cli_engine_binding_alias_and_resolve_workspaces(self):
        cid, run_dir = self._create_thread("兼容字段与工作区解析")
        ws_dir = self.root / "resolved-ws"
        ws_dir.mkdir()
        W.change_registry(
            lambda data: data["threads"][cid].update(
                cliEngineBinding={"kind": "cli", "engine": "agy", "externalSessionId": "agy-old-1"},
                workResource={
                    "id": "wr-2",
                    "name": "resolved-ws",
                    "path": str(ws_dir),
                    "kind": "code",
                    "permission": "read",
                    "write": True,
                },
                resourceIds=["wr-2"],
            )
        )
        resolved = TR.resolve_turn_workspaces(run_dir, self.root, W.registry()["threads"][cid])
        self.assertIn(str(ws_dir), resolved)

        _write_events(
            run_dir / "events.jsonl",
            [{"run_id": "agy-r1", "act": "user", "text": "hello agy"}],
        )
        code, res = self.call("POST", f"/{cid}/rewind", {})
        self.assertEqual(code, 200, res)
        self.assertTrue(res["cliSessionReset"])
        th = W.registry()["threads"][cid]
        self.assertNotIn("externalSessionId", th["cliEngineBinding"])
        self.assertTrue(th.get("cliRewindNeedsContext"))

    # ------------------------------------------------------------------
    # 10. 路径穿越、符号链接与 Windows NTFS 目录联接（Junction）防越界保护
    # ------------------------------------------------------------------
    def test_symlink_and_windows_junction_boundary_protection(self):
        cid, run_dir = self._create_thread("符号链接与Junction防越界")
        ws_dir = self.root / "safe-ws"
        ws_dir.mkdir()
        (ws_dir / "real_sub").mkdir()
        (ws_dir / "real_sub" / "inside.txt").write_text("inside\n", encoding="utf-8")
        (ws_dir / "normal.txt").write_text("before\n", encoding="utf-8")

        outside_dir = self.root / "outside-secret"
        outside_dir.mkdir()
        secret_file = outside_dir / "secret.txt"
        secret_file.write_text("do-not-touch\n", encoding="utf-8")

        # 基础路径穿越与敏感路径拦截
        self.assertIsNone(TR._safe_target_path(ws_dir, "../outside-secret/secret.txt"))
        self.assertIsNone(TR._safe_target_path(ws_dir, ".git/config"))
        self.assertIsNone(TR._safe_target_path(ws_dir, "/etc/passwd"))

        # Windows NTFS 目录联接（同时测试指向工作区外部与指向工作区内部）
        junc_out = ws_dir / "junc_out"
        junc_in = ws_dir / "junc_in"
        if os.name == "nt":
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junc_out), str(outside_dir)],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junc_in), str(ws_dir / "real_sub")],
                check=True,
                capture_output=True,
            )
            self.addCleanup(lambda: junc_out.rmdir() if junc_out.exists() else None)
            self.addCleanup(lambda: junc_in.rmdir() if junc_in.exists() else None)

            self.assertTrue(TR._is_link_or_junction(junc_out))
            self.assertTrue(TR._is_link_or_junction(junc_in))
            self.assertIsNone(TR._safe_target_path(ws_dir, "junc_out/secret.txt"))
            self.assertIsNone(TR._safe_target_path(ws_dir, "junc_in/inside.txt"))

            walked, _ = TR._walk_fs_files(ws_dir, run_dir)
            self.assertIn("normal.txt", walked)
            self.assertIn("real_sub/inside.txt", walked)
            self.assertNotIn("junc_out/secret.txt", walked)
            self.assertNotIn("junc_in/inside.txt", walked)

            # 捕获检查点绝不读取或持久化外部 secret.txt 到 rewind-blobs
            cp = TR.capture_turn_checkpoint(run_dir, "run-junc", [ws_dir], conversation_id=cid)
            captured_files = cp["workspaces"][0]["files"]
            self.assertNotIn("junc_out/secret.txt", captured_files)
            self.assertNotIn("junc_in/inside.txt", captured_files)
            secret_sha = hashlib.sha256(b"do-not-touch\n").hexdigest()
            self.assertFalse((run_dir / "rewind-blobs" / secret_sha).exists())

            # 模拟本轮改动工作区内普通文件 + 外部文件变化，撤回只还原普通文件、绝不碰外部文件且无误报 skipped/partial
            (ws_dir / "normal.txt").write_text("after\n", encoding="utf-8")
            secret_file.write_text("outside-changed\n", encoding="utf-8")
            _write_events(
                run_dir / "events.jsonl",
                [
                    {"run_id": "run-junc", "act": "user", "text": "测试联接保护"},
                    *_file_receipts("run-junc", ws_dir, "normal.txt"),
                ],
            )
            code, res = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
            self.assertEqual(code, 200, res)
            self.assertEqual(res["fileRollback"]["status"], "rolled_back", res["fileRollback"])
            self.assertEqual(res["fileRollback"]["restored"], ["normal.txt"])
            self.assertEqual(res["fileRollback"]["skipped"], [])
            self.assertEqual((ws_dir / "normal.txt").read_text(encoding="utf-8"), "before\n")
            self.assertEqual(secret_file.read_text(encoding="utf-8"), "outside-changed\n")
        else:
            sym_out = ws_dir / "sym_out"
            sym_out.symlink_to(outside_dir, target_is_directory=True)
            self.assertTrue(TR._is_link_or_junction(sym_out))
            self.assertIsNone(TR._safe_target_path(ws_dir, "sym_out/secret.txt"))
            walked, _ = TR._walk_fs_files(ws_dir, run_dir)
            self.assertNotIn("sym_out/secret.txt", walked)

    # ------------------------------------------------------------------
    # 11. [P0-1] 外部 CLI 失败/中断保留 cliRewindNeedsContext、不落盘残缺 sessionId、
    #     清理多引擎 externalSessions，且 HARNESS_RESTART_RUN 续跑无 UnboundLocalError 并注入干净历史
    # ------------------------------------------------------------------
    def test_p0_1_external_cli_failure_preserves_rewind_flag_clears_all_engines_and_restart_keeps_history(self):
        cid, run_dir = self._create_thread("P0-1外部CLI失败与续跑")
        work_dir = self.root / "p0-1-work"
        work_dir.mkdir()

        def _bind_multi_engine(data):
            th = data["threads"][cid]
            th["engineBinding"] = {
                "kind": "cli",
                "engine": "codex",
                "model": "gpt-6-luna",
                "externalSessionId": "codex-old-t3",
            }
            th["cliEngineBinding"] = {
                "kind": "cli",
                "engine": "codex",
                "externalSessionId": "codex-old-t3",
                "externalSessions": {"claude": "claude-old-t1", "codex": "codex-old-t3"},
            }
            th["externalSessions"] = {"claude": "claude-old-t1", "codex": "codex-old-t3"}
            th["engineWatermarks"] = {"cli:claude": 2, "cli:codex": 6}
            th["workResource"] = {
                "id": "wr-p01",
                "name": "p0-1-work",
                "path": str(work_dir),
                "kind": "code",
                "permission": "read",
                "write": True,
            }
            th["resourceIds"] = ["wr-p01"]

        W.change_registry(_bind_multi_engine)

        ev_path = run_dir / "events.jsonl"
        sess_path = run_dir / "session.json"
        prior_events = [
            {"run_id": "t1", "act": "run_config", "crew": "cli", "engine": "claude"},
            {"run_id": "t1", "act": "user", "text": "第一轮：设计数据库表"},
            {"run_id": "t1", "act": "say", "role": "executor", "turn": 1, "text": "第一轮已完成表结构设计"},
            {"run_id": "t1", "act": "end", "status": "success", "turns": 1},
            {"run_id": "t2", "act": "run_config", "crew": "cli", "engine": "codex"},
            {"run_id": "t2", "act": "user", "text": "第二轮：实现鉴权中间件"},
            {"run_id": "t2", "act": "say", "role": "executor", "turn": 1, "text": "第二轮已完成鉴权中间件"},
            {"run_id": "t2", "act": "end", "status": "success", "turns": 1},
        ]
        _write_events(ev_path, prior_events)
        sess_before_t3 = {
            "id": cid,
            "run_id": "t2",
            "status": "success",
            "task": "第二轮：实现鉴权中间件",
            "final": "第二轮已完成鉴权中间件",
            "engineBinding": {"kind": "cli", "engine": "codex", "externalSessionId": "codex-old-t3"},
            "cliEngineBinding": {
                "kind": "cli",
                "engine": "codex",
                "externalSessionId": "codex-old-t3",
                "externalSessions": {"claude": "claude-old-t1", "codex": "codex-old-t3"},
            },
            "externalSessions": {"claude": "claude-old-t1", "codex": "codex-old-t3"},
            "engineWatermarks": {"cli:claude": 2, "cli:codex": 4},
            "msgs": [
                {"role": "user", "content": "第一轮：设计数据库表", "engine": "cli:claude"},
                {"role": "assistant", "content": "第一轮已完成表结构设计", "engine": "cli:claude"},
                {"role": "user", "content": "第二轮：实现鉴权中间件", "engine": "cli:codex"},
                {"role": "assistant", "content": "第二轮已完成鉴权中间件", "engine": "cli:codex"},
            ],
        }
        sess_path.write_text(json.dumps(sess_before_t3, ensure_ascii=False), encoding="utf-8")
        TR.capture_turn_checkpoint(run_dir, "t3", [work_dir], session_path=sess_path, conversation_id=cid)
        t3_events = [
            {"run_id": "t3", "act": "run_config", "crew": "cli", "engine": "codex"},
            {"run_id": "t3", "act": "user", "text": "第三轮错误指令"},
            {"run_id": "t3", "act": "say", "role": "executor", "turn": 1, "text": "第三轮错误输出"},
            {"run_id": "t3", "act": "end", "status": "success", "turns": 1},
        ]
        _write_events(ev_path, prior_events + t3_events)

        # 撤回第 3 轮：必须同时清空 codex 与历史 claude 的全部 externalSessions！
        code, res = self.call("POST", f"/{cid}/rewind", {})
        self.assertEqual(code, 200, res)
        th_after_rw = W.registry()["threads"][cid]
        self.assertTrue(th_after_rw.get("cliRewindNeedsContext"))
        self.assertNotIn("externalSessions", th_after_rw)
        self.assertNotIn("externalSessionId", th_after_rw.get("engineBinding") or {})
        self.assertNotIn("externalSessions", th_after_rw.get("cliEngineBinding") or {})
        self.assertNotIn("externalSessionId", th_after_rw.get("cliEngineBinding") or {})

        run_task = _load_run_task_module()
        from loop import cli_engines as CE
        from types import SimpleNamespace

        def _invoke_cli(fake_fn, *, say_text="", env_extra=None):
            args = SimpleNamespace(
                task="",
                out=str(run_dir / "out.md"),
                say=say_text,
                resume=str(run_dir),
                session="",
                cwd=str(work_dir),
                policy="workspace",
                force_lease=True,
                round=0,
                job="",
                scope="",
                contract="",
                trace="",
            )
            cur_th = W.registry()["threads"][cid]
            leases = []
            orig_lease = run_task.Lease

            def _track(*la, **lk):
                inst = orig_lease(*la, **lk)
                leases.append(inst)
                return inst

            try:
                with patch.dict(os.environ, env_extra or {}, clear=False), \
                     patch.object(run_task, "Lease", side_effect=_track), \
                     patch.object(CE, "run_cli_turn", side_effect=fake_fn), \
                     patch.object(run_task, "_post", return_value=None):
                    return run_task._execute_external_cli_engine(
                        args,
                        dict(cur_th["engineBinding"]),
                        task_p=None,
                        trace=None,
                        resume_p=run_dir,
                        session_p=None,
                        task="",
                        out=run_dir / "out.md",
                        work_root=work_dir,
                        bound_thread=cur_th,
                        execution_config=None,
                    )
            finally:
                for inst in leases:
                    try:
                        inst.release()
                    except Exception:
                        pass

        # 1) 续发第 3' 轮但模拟 401 失败（且失败前 _on_ir 发出残缺 sessionId）：
        #    进入 run_cli_turn 期间标志绝不可提前清零，失败后标志必须保留且残缺 sessionId 绝不可落盘！
        in_flight_flags = {}

        def _fail_401(**kwargs):
            in_flight_flags["reg"] = W.registry()["threads"][cid].get("cliRewindNeedsContext")
            in_flight_flags["sess"] = json.loads(sess_path.read_text(encoding="utf-8")).get("cliRewindNeedsContext")
            kwargs["on_ir"]({"type": "session", "sessionId": "aborted-401-sid"})
            return {
                "ok": False,
                "stopped": False,
                "code": "auth_error",
                "error": "401 Unauthorized",
                "externalSessionId": "aborted-401-sid",
                "text": "",
            }

        rc_fail = _invoke_cli(_fail_401, say_text="第三轮重试：补充监控")
        self.assertEqual(rc_fail, 1)
        self.assertTrue(in_flight_flags["reg"], "must NOT clear cliRewindNeedsContext before run_cli_turn completes")
        self.assertTrue(in_flight_flags["sess"], "session.json flag must remain True during in-flight turn")
        th_fail = W.registry()["threads"][cid]
        self.assertTrue(th_fail.get("cliRewindNeedsContext"))
        self.assertNotIn("externalSessionId", th_fail.get("engineBinding") or {})
        self.assertNotIn("codex", th_fail.get("externalSessions") or {})
        sess_fail = json.loads(sess_path.read_text(encoding="utf-8"))
        self.assertTrue(sess_fail.get("cliRewindNeedsContext"))
        self.assertNotIn("externalSessionId", sess_fail.get("engineBinding") or {})

        # 1.5) 模拟 wait/wall 超时（st="paused", stopped=False）：同样不可提前清标、不可落盘超时 sessionId、不可推进水位线
        for t_kind, hung_sid in (("wait", "hung-wait-sid-999"), ("wall", "hung-wall-sid-888")):
            def _timeout_turn(kind=t_kind, sid=hung_sid, **kwargs):
                kwargs["on_ir"]({"type": "session", "sessionId": sid})
                return {
                    "ok": False,
                    "stopped": False,
                    "code": "timeout",
                    "timeoutKind": kind,
                    "error": f"{kind} 超时暂停",
                    "externalSessionId": sid,
                    "text": "",
                }

            rc_to = _invoke_cli(_timeout_turn, say_text=f"第三轮超时测试-{t_kind}")
            self.assertEqual(rc_to, 1)
            th_to = W.registry()["threads"][cid]
            self.assertTrue(th_to.get("cliRewindNeedsContext"), f"{t_kind} timeout must keep cliRewindNeedsContext")
            self.assertNotIn("externalSessionId", th_to.get("engineBinding") or {})
            self.assertNotIn("codex", th_to.get("externalSessions") or {})
            self.assertNotIn("cli:codex", th_to.get("engineWatermarks") or {})
            sess_to = json.loads(sess_path.read_text(encoding="utf-8"))
            self.assertEqual(sess_to["status"], "paused")
            self.assertTrue(sess_to.get("cliRewindNeedsContext"))
            self.assertNotIn("externalSessionId", sess_to.get("engineBinding") or {})
            self.assertNotIn("cli:codex", sess_to.get("engineWatermarks") or {})

        # 2) 再发一轮被中断（stopped=True -> paused），同样不可清标或污染 sessionId
        def _interrupted_turn(**kwargs):
            kwargs["on_ir"]({"type": "session", "sessionId": "aborted-stop-sid"})
            return {
                "ok": False,
                "stopped": True,
                "code": "interrupted",
                "error": "用户中断",
                "externalSessionId": "aborted-stop-sid",
                "text": "",
            }

        rc_stop = _invoke_cli(_interrupted_turn, say_text="第三轮可恢复任务：编写单测")
        self.assertEqual(rc_stop, 1)
        sess_paused = json.loads(sess_path.read_text(encoding="utf-8"))
        self.assertEqual(sess_paused["status"], "paused")
        self.assertTrue(sess_paused.get("cliRewindNeedsContext"))
        self.assertNotIn("externalSessionId", sess_paused.get("engineBinding") or {})
        paused_run_id = sess_paused["run_id"]

        # 3) 对被中断轮触发 HARNESS_RESTART_RUN 续跑：无 UnboundLocalError，且注入 1..2 轮干净历史，成功后才清标与落盘新 sessionId！
        restart_captured = {}

        def _restart_ok(**kwargs):
            restart_captured.update(kwargs)
            kwargs["on_ir"]({"type": "session", "sessionId": "fresh-restarted-sid"})
            return {
                "ok": True,
                "text": "续跑完成全部单测",
                "externalSessionId": "fresh-restarted-sid",
                "usage": {},
                "turnChanges": [],
            }

        rc_restart = _invoke_cli(
            _restart_ok,
            say_text="",
            env_extra={
                "HARNESS_RESTART_RUN": paused_run_id,
                "HARNESS_RESTART_ALLOW_PAUSED": "1",
            },
        )
        self.assertEqual(rc_restart, 0)
        self.assertEqual(restart_captured.get("resume_session_id"), "")
        restart_prompt = str(restart_captured.get("prompt") or "")
        self.assertIn("第三轮可恢复任务：编写单测", restart_prompt)
        self.assertIn("第一轮：设计数据库表", restart_prompt)
        self.assertIn("第二轮：实现鉴权中间件", restart_prompt)
        self.assertNotIn("第三轮错误指令", restart_prompt)

        th_done = W.registry()["threads"][cid]
        self.assertFalse(th_done.get("cliRewindNeedsContext"))
        self.assertEqual(th_done["engineBinding"].get("externalSessionId"), "fresh-restarted-sid")
        self.assertEqual((th_done.get("externalSessions") or {}).get("codex"), "fresh-restarted-sid")
        sess_done = json.loads(sess_path.read_text(encoding="utf-8"))
        self.assertFalse(sess_done.get("cliRewindNeedsContext"))
        self.assertEqual((sess_done.get("engineBinding") or {}).get("externalSessionId"), "fresh-restarted-sid")

    # ------------------------------------------------------------------
    # 12. [P0-2] 父会话撤回与撤销：同步下游 forkOf generation，拒绝破坏分叉点前缀
    # ------------------------------------------------------------------
    def test_p0_2_parent_rewind_and_undo_preserve_downstream_fork_and_block_prefix_cut(self):
        parent_id, parent_dir = self._create_thread("P0-2父会话")
        ev_path = parent_dir / "events.jsonl"
        turn1 = [
            {"run_id": "p-r1", "act": "user", "text": "父会话第一轮"},
            {"run_id": "p-r1", "act": "say", "role": "executor", "turn": 1, "text": "父会话第一轮回复"},
            {"run_id": "p-r1", "act": "end", "status": "success"},
        ]
        _write_events(ev_path, turn1)

        # 在第 1 轮后创建下游子分支
        fcode, child = self.call("POST", f"/{parent_id}/fork", {})
        self.assertEqual(fcode, 200, child)
        child_id = child["id"]

        gcode0, gbody0 = self.call("GET", f"/{child_id}/fork")
        self.assertEqual(gcode0, 200, gbody0)
        self.assertTrue(any("父会话第一轮" in t["text"] for t in gbody0["turns"]))

        # 试图撤回已被下游分支引用的第 1 轮（cut_offset < forkOf["before"]）-> 必须 409 拒绝且零修改
        rc_block, rb_block = self.call("POST", f"/{parent_id}/rewind", {})
        self.assertEqual(rc_block, 409, rb_block)
        self.assertEqual(rb_block["code"], "fork_prefix_protected")
        gcode_still, _ = self.call("GET", f"/{child_id}/fork")
        self.assertEqual(gcode_still, 200)

        # 父会话追加第 2 轮（追加写入不改变第 1 轮字节与 generation）
        turn2 = [
            {"run_id": "p-r2", "act": "user", "text": "父会话第二轮"},
            {"run_id": "p-r2", "act": "say", "role": "executor", "turn": 1, "text": "父会话第二轮回复"},
            {"run_id": "p-r2", "act": "end", "status": "success"},
        ]
        with ev_path.open("a", encoding="utf-8", newline="\n") as fh:
            for seq, row in enumerate(turn2, 4):
                rec = {"seq": seq, "t": "12:01:00", "at": 1700000100.0 + seq, **row}
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

        # 撤回第 2 轮（cut_offset >= forkOf["before"]）-> 200 OK 且子分支自动同步新 generation，保持 200 OK！
        rc_ok, rb_ok = self.call("POST", f"/{parent_id}/rewind", {})
        self.assertEqual(rc_ok, 200, rb_ok)
        self.assertEqual(rb_ok["remainingTurns"], 1)
        gcode1, gbody1 = self.call("GET", f"/{child_id}/fork")
        self.assertEqual(gcode1, 200, gbody1)
        self.assertEqual(gbody1["generation"], rb_ok["generation"])

        # 父会话执行 /rewind/undo -> 子分支同步到恢复后的 generation，依然 200 OK！
        ucode, ubody = self.call("POST", f"/{parent_id}/rewind/undo", {"rewindId": rb_ok["rewindId"]})
        self.assertEqual(ucode, 200, ubody)
        gcode2, gbody2 = self.call("GET", f"/{child_id}/fork")
        self.assertEqual(gcode2, 200, gbody2)
        self.assertEqual(gbody2["generation"], ubody["generation"])

    # ------------------------------------------------------------------
    # 13. [P0-3] Windows events.jsonl 读句柄占用降级就地截断 + 锁死零改盘 + 磁盘回滚异常可一键撤销
    # ------------------------------------------------------------------
    def test_p0_3_events_read_handle_inplace_truncate_and_crash_recoverable_manifest(self):
        cid, run_dir = self._create_thread("P0-3事务与读句柄测试")
        folder = self.root / "p03-folder"
        folder.mkdir()
        (folder / "code.py").write_text("v1-before\n", encoding="utf-8")

        ev_path = run_dir / "events.jsonl"
        _write_events(ev_path, [{"run_id": "r1", "act": "user", "text": "第一轮"}])
        TR.capture_turn_checkpoint(run_dir, "r2", [folder], conversation_id=cid)
        (folder / "code.py").write_text("v2-after\n", encoding="utf-8")
        _write_events(
            ev_path,
            [
                {"run_id": "r1", "act": "user", "text": "第一轮"},
                {"run_id": "r2", "act": "user", "text": "第二轮"},
                *_file_receipts("r2", folder, "code.py"),
            ],
        )

        # 场景 A：持有普通只读文件句柄（Windows 下阻挡 os.replace）时，/rewind 与 /rewind/undo 均平稳 200 成功
        with ev_path.open("rb"):
            c1, r1 = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
            self.assertEqual(c1, 200, r1)
            self.assertEqual((folder / "code.py").read_text(encoding="utf-8"), "v1-before\n")
            self.assertEqual(r1["remainingTurns"], 1)

            c_undo, r_undo = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": r1["rewindId"]})
            self.assertEqual(c_undo, 200, r_undo)
            self.assertEqual((folder / "code.py").read_text(encoding="utf-8"), "v2-after\n")

        # 场景 B：若 events.jsonl 彻底无法写入（如独占写锁），必须先失败返回 409 且绝不提前修改磁盘文件！
        with patch.object(TR, "_write_events_bytes_safe", side_effect=PermissionError("exclusive lock")):
            c_lock, r_lock = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(c_lock, 409, r_lock)
        self.assertEqual(r_lock["code"], "events_locked")
        self.assertEqual((folder / "code.py").read_text(encoding="utf-8"), "v2-after\n")
        self.assertIn("第二轮", ev_path.read_text(encoding="utf-8"))

        # 场景 C：events.jsonl 已截断后若工作区回滚阶段意外抛异常，manifest.json 已含完整预备份 after-blobs，可完整 /rewind/undo！
        def _boom_after_partial_write(rdir, plans, early_summary):
            (folder / "code.py").write_text("v1-before\n", encoding="utf-8")
            raise RuntimeError("simulated crash during workspace rollback")

        with patch.object(TR, "_execute_workspaces_rollback", side_effect=_boom_after_partial_write):
            c_crash, _ = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(c_crash, 202)
        # 找到已落盘的 events_committed manifest 并通过 /rewind/undo 完整恢复磁盘与日志！
        manifests = list((run_dir / "rewind-backups").glob("*/manifest.json"))
        committed_ids = [
            json.loads(mf.read_text(encoding="utf-8"))["rewindId"]
            for mf in manifests
            if json.loads(mf.read_text(encoding="utf-8")).get("status") == "events_committed"
        ]
        self.assertEqual(len(committed_ids), 1)
        cu, ru = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": committed_ids[0]})
        self.assertEqual(cu, 200, ru)
        self.assertEqual((folder / "code.py").read_text(encoding="utf-8"), "v2-after\n")
        self.assertIn("第二轮", ev_path.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # 14. [P0-4 + P1-4] 文件 ↔ 目录同名替换两阶段回滚/撤销 + Git 120000 符号链接不写成普通文件
    # ------------------------------------------------------------------
    def test_p0_4_and_p1_4_file_dir_swap_and_git_symlink_protection(self):
        # 1) Git 仓库：同时测试「文件→目录」「目录→文件」以及「120000 符号链接被删」
        cid, run_dir = self._create_thread("P0-4-Git文件目录互换与符号链接")
        repo = self.root / "p04-git-repo"
        repo.mkdir()
        _run_git(repo, "init")
        (repo / "clash").write_text("original-clash-file\n", encoding="utf-8")
        (repo / "dir2file").mkdir()
        (repo / "dir2file" / "inner.txt").write_text("inner-tracked-content\n", encoding="utf-8")
        (repo / "real.txt").write_text("target-body\n", encoding="utf-8")
        _run_git(repo, "add", ".")
        # 注入一条真实的 Git 120000 符号链接索引条目（无需 Windows 符号链接特权即可在真实 Git 树中构造）
        exe = _find_git_exe()
        assert exe
        blob_sha = subprocess.run(
            [exe, "-C", str(repo), "hash-object", "-w", "--stdin"],
            input=b"real.txt",
            capture_output=True,
            check=True,
        ).stdout.decode().strip()
        _run_git(repo, "update-index", "--add", "--cacheinfo", f"120000,{blob_sha},link_to_real")
        _run_git(repo, "commit", "-m", "initial with clash dir2file and 120000 symlink")
        # 检出使工作树在本轮前保持干净（link_to_real 不在 beforeDirty 中），再在本轮内删除它
        _run_git(repo, "checkout", "--", "link_to_real")

        TR.capture_turn_checkpoint(run_dir, "run-swap-git", [repo], conversation_id=cid)

        # 本轮操作：clash 文件→目录；dir2file 目录→同名普通文件；本轮删除已跟踪 120000 符号链接
        (repo / "link_to_real").unlink()
        (repo / "clash").unlink()
        (repo / "clash").mkdir()
        (repo / "clash" / "child.txt").write_text("child-inside-clash\n", encoding="utf-8")
        shutil.rmtree(repo / "dir2file")
        (repo / "dir2file").write_text("file-replacing-dir\n", encoding="utf-8")

        _write_events(run_dir / "events.jsonl", [
            {"run_id": "run-swap-git", "act": "user", "text": "文件目录互换"},
            *_file_receipts("run-swap-git", repo, "clash", "clash/child.txt", "dir2file/inner.txt", "dir2file"),
        ])

        c1, r1 = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(c1, 200, r1)
        fb = r1["fileRollback"]
        # 120000 符号链接必须被识别跳过，绝不写成内容为 b"real.txt" 的普通文件
        self.assertEqual(fb["status"], "partial")
        self.assertIn("link_to_real", fb["skipped"])
        self.assertFalse((repo / "link_to_real").exists())
        # 文件↔目录两阶段精确还原，绝不丢 clash，绝不把 tree 对象文本写进 dir2file
        self.assertTrue((repo / "clash").is_file())
        self.assertEqual((repo / "clash").read_text(encoding="utf-8"), "original-clash-file\n")
        self.assertTrue((repo / "dir2file").is_dir())
        self.assertEqual((repo / "dir2file" / "inner.txt").read_text(encoding="utf-8"), "inner-tracked-content\n")

        # 一键撤销也必须两阶段还原「文件↔目录」互换！
        cu, ru = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": r1["rewindId"]})
        self.assertEqual(cu, 200, ru)
        self.assertTrue((repo / "clash").is_dir())
        self.assertEqual((repo / "clash" / "child.txt").read_text(encoding="utf-8"), "child-inside-clash\n")
        self.assertTrue((repo / "dir2file").is_file())
        self.assertEqual((repo / "dir2file").read_text(encoding="utf-8"), "file-replacing-dir\n")

        # 2) 非 Git 目录同样支持文件 ↔ 目录同名互换的完整回滚与撤销
        cid_fs, run_dir_fs = self._create_thread("P0-4-FS文件目录互换")
        fs_dir = self.root / "p04-fs-dir"
        fs_dir.mkdir()
        (fs_dir / "clash").write_text("fs-orig-file\n", encoding="utf-8")
        (fs_dir / "dir2file").mkdir()
        (fs_dir / "dir2file" / "inner.txt").write_text("fs-inner\n", encoding="utf-8")

        TR.capture_turn_checkpoint(run_dir_fs, "run-swap-fs", [fs_dir], conversation_id=cid_fs)
        (fs_dir / "clash").unlink()
        (fs_dir / "clash").mkdir()
        (fs_dir / "clash" / "child.txt").write_text("fs-child\n", encoding="utf-8")
        shutil.rmtree(fs_dir / "dir2file")
        (fs_dir / "dir2file").write_text("fs-file-now\n", encoding="utf-8")
        _write_events(run_dir_fs / "events.jsonl", [
            {"run_id": "run-swap-fs", "act": "user", "text": "FS互换"},
            *_file_receipts("run-swap-fs", fs_dir, "clash", "clash/child.txt", "dir2file/inner.txt", "dir2file"),
        ])

        c_fs, r_fs = self.call("POST", f"/{cid_fs}/rewind", {"restoreFiles": True})
        self.assertEqual(c_fs, 200, r_fs)
        self.assertEqual(r_fs["fileRollback"]["status"], "rolled_back", r_fs["fileRollback"])
        self.assertTrue((fs_dir / "clash").is_file())
        self.assertEqual((fs_dir / "clash").read_text(encoding="utf-8"), "fs-orig-file\n")
        self.assertTrue((fs_dir / "dir2file").is_dir())
        self.assertEqual((fs_dir / "dir2file" / "inner.txt").read_text(encoding="utf-8"), "fs-inner\n")

        cu_fs, ru_fs = self.call("POST", f"/{cid_fs}/rewind/undo", {"rewindId": r_fs["rewindId"]})
        self.assertEqual(cu_fs, 200, ru_fs)
        self.assertTrue((fs_dir / "clash").is_dir())
        self.assertEqual((fs_dir / "clash" / "child.txt").read_text(encoding="utf-8"), "fs-child\n")
        self.assertTrue((fs_dir / "dir2file").is_file())
        self.assertEqual((fs_dir / "dir2file").read_text(encoding="utf-8"), "fs-file-now\n")

    # ------------------------------------------------------------------
    # 15. [P1-1] POSIX 文件权限位保留（0o755 / 0o644 / umask，绝不抹成 0o600）
    # ------------------------------------------------------------------
    def test_p1_1_posix_file_mode_preserved_and_never_clobbered_to_0600(self):
        # 1) 验证 _atomic_write_bytes 在 POSIX 路径下严格按 mode 或 (0o666 & ~umask) 调用 chmod
        chmod_calls: list[tuple[str, int]] = []

        def _rec_chmod(p, m):
            chmod_calls.append((str(p), m))

        p_default = self.root / "mode_default.txt"
        p_exec = self.root / "mode_exec.sh"
        with patch.object(TR, "_IS_WINDOWS", False), \
             patch.object(TR, "_default_posix_mode", return_value=0o644), \
             patch.object(os, "chmod", side_effect=_rec_chmod):
            TR._atomic_write_bytes(p_default, b"hello\n")
            TR._atomic_write_bytes(p_exec, b"#!/bin/sh\necho hi\n", mode=0o755)
        self.assertEqual([m for _, m in chmod_calls], [0o644, 0o755])

        # 2) Git 100755 可执行脚本回滚时从 git ls-tree 还原 0o755（而非 0o600 或 0o644）
        cid, run_dir = self._create_thread("P1-1-Git权限位测试")
        repo = self.root / "p11-git-mode"
        repo.mkdir()
        _run_git(repo, "init")
        (repo / "deploy.sh").write_bytes(b"#!/bin/sh\necho v1\n")
        _run_git(repo, "add", "deploy.sh")
        _run_git(repo, "update-index", "--chmod=+x", "deploy.sh")
        _run_git(repo, "commit", "-m", "add executable script")

        cp = TR.capture_turn_checkpoint(run_dir, "run-mode", [repo], conversation_id=cid)
        self.assertEqual(cp["workspaces"][0]["mode"], "git")
        (repo / "deploy.sh").write_bytes(b"#!/bin/sh\necho v2\n")
        _write_events(run_dir / "events.jsonl", [
            {"run_id": "run-mode", "act": "user", "text": "改脚本"},
            *_file_receipts("run-mode", repo, "deploy.sh"),
        ])

        recorded_modes: list[tuple[str, int | None]] = []
        orig_awb = TR._atomic_write_bytes

        def _spy_awb(path, data, *, mode=None):
            if Path(path).name == "deploy.sh":
                recorded_modes.append((Path(path).name, mode))
            return orig_awb(path, data, mode=mode)

        with patch.object(TR, "_atomic_write_bytes", side_effect=_spy_awb):
            c, r = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(c, 200, r)
        self.assertIn(("deploy.sh", 0o755), recorded_modes)

        # 检查 manifest 备份也记录了 afterMode
        mf = json.loads((run_dir / "rewind-backups" / r["rewindId"] / "manifest.json").read_text(encoding="utf-8"))
        entries = mf["fileChanges"][0]["entries"]
        self.assertTrue(any(e["rel"] == "deploy.sh" and isinstance(e.get("afterMode"), int) for e in entries))

    # ------------------------------------------------------------------
    # 16. [P1-2] Git 本轮切至祖先关系既有分支（main -> feature-done）必须跳过回滚保护目标分支
    # ------------------------------------------------------------------
    def test_p1_2_git_switch_to_ancestor_branch_skips_rollback_and_preserves_target_branch(self):
        cid, run_dir = self._create_thread("P1-2分支切换保护")
        repo = self.root / "p12-branch-repo"
        repo.mkdir()
        _run_git(repo, "init")
        (repo / "app.py").write_text("v1-main\n", encoding="utf-8")
        _run_git(repo, "add", ".")
        _run_git(repo, "commit", "-m", "c1 on main")
        base_branch = _run_git(repo, "symbolic-ref", "--short", "HEAD").stdout.decode().strip()

        # 基于 C1 创建已领先提交的 feature-done 分支
        _run_git(repo, "checkout", "-b", "feature-done")
        (repo / "app.py").write_text("v2-feature\n", encoding="utf-8")
        (repo / "feat_module.py").write_text("feature code\n", encoding="utf-8")
        _run_git(repo, "add", ".")
        _run_git(repo, "commit", "-m", "c2 on feature-done")

        # 切回原主分支并捕获本轮检查点
        _run_git(repo, "checkout", base_branch)
        cp = TR.capture_turn_checkpoint(run_dir, "run-sw-branch", [repo], conversation_id=cid)
        self.assertEqual(cp["workspaces"][0]["beforeBranch"], base_branch)

        # 本轮 Agent 切到 feature-done（HEAD 是 C1 后代，但分支已变！）
        _run_git(repo, "checkout", "feature-done")
        _write_events(run_dir / "events.jsonl", [{"run_id": "run-sw-branch", "act": "user", "text": "切分支"}])

        c, r = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(c, 200, r)
        self.assertEqual(r["fileRollback"]["status"], "partial")
        self.assertTrue(any("feature-done" in w for w in r["fileRollback"]["warnings"]))
        # 目标分支文件必须毫发无损！
        self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "v2-feature\n")
        self.assertEqual((repo / "feat_module.py").read_text(encoding="utf-8"), "feature code\n")

    # ------------------------------------------------------------------
    # 17. [P1-3] 无外层 W._lock 时，停机与磁盘回滚均不阻塞无关会话创建且无回调互锁
    # ------------------------------------------------------------------
    def test_p1_3_rewind_stop_and_rollback_do_not_hold_global_workbench_lock(self):
        cid_a, run_dir_a = self._create_thread("P1-3会话A")
        folder_a = self.root / "p13-folder-a"
        folder_a.mkdir()
        (folder_a / "f.txt").write_text("v1\n", encoding="utf-8")
        TR.capture_turn_checkpoint(run_dir_a, "run-a", [folder_a], conversation_id=cid_a)
        (folder_a / "f.txt").write_text("v2\n", encoding="utf-8")
        _write_events(run_dir_a / "events.jsonl", [
            {"run_id": "run-a", "act": "user", "text": "运行中"},
            *_file_receipts("run-a", folder_a, "f.txt"),
        ])

        stop_entered = threading.Event()
        release_stop = threading.Event()

        class SlowExitProc:
            pid = 999994

            def poll(self):
                if (run_dir_a / "control.json").exists():
                    stop_entered.set()
                    return 0 if release_stop.is_set() else None
                return None

        self.active_procs[cid_a] = SlowExitProc()
        thread_a = W.registry()["threads"][cid_a]
        rewind_out: dict = {}

        def _do_rewind():
            # 经真实 W.handle 路由派发，验证无外层 _lock 白名单 + 单会话锁端到端零阻塞
            rewind_out["res"] = self.call("POST", f"/{cid_a}/rewind", {"stopIfRunning": True, "restoreFiles": True})

        t = threading.Thread(target=_do_rewind)
        t.start()
        self.assertTrue(stop_entered.wait(timeout=3.0), "rewind did not enter stop wait")

        # 停机等待期间并发创建无关会话 B（需获取全局 W._lock）：必须立即成功且无阻塞！
        t0 = time.monotonic()
        c_b, th_b = self.call("POST", body={"title": "无关会话B"})
        elapsed_b = time.monotonic() - t0
        self.assertEqual(c_b, 200, th_b)
        self.assertLess(elapsed_b, 0.8 * max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0"))))

        release_stop.set()
        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        code_a, body_a = rewind_out["res"]
        self.assertEqual(code_a, 200, body_a)
        self.assertTrue(body_a["stoppedRunning"])
        self.assertEqual((folder_a / "f.txt").read_text(encoding="utf-8"), "v1\n")

    # ------------------------------------------------------------------
    # 18. [P1-5] 撤回/撤销同步刷新 会话记录.md（0 轮清零不卡 record_history_gap），
    #     且 0 轮外部 CLI 不再注入过期 会话记录.md 提示
    # ------------------------------------------------------------------
    def test_p1_5_conversation_record_syncs_and_resets_on_rewind_and_zero_turn_cli_skips_stale_hint(self):
        from loop import conversation_record as CR, projects as PRJ

        code, th = self.call("POST", body={"title": "P1-5记录同步", "projectId": None, "workFolder": True})
        self.assertEqual(code, 200, th)
        cid = th["id"]
        run_dir = self.sv._resolve_sid(cid)
        assert run_dir is not None
        (work_res,) = PRJ.scope(cid)["resources"]
        work_dir = Path(work_res["path"])

        def _wait_record(expected_status: str) -> dict:
            deadline = time.monotonic() + 6.0
            last = {}
            while time.monotonic() < deadline:
                sc, body = self.call("GET", f"/{cid}/record")
                self.assertEqual(sc, 200, body)
                last = body
                if body["status"] == expected_status:
                    return body
                time.sleep(0.02)
            self.fail(f"expected record status {expected_status}, got {last}")

        ev_path = run_dir / "events.jsonl"
        turn1 = [
            {"run_id": "rec-1", "act": "user", "text": "机密首轮需求"},
            {"run_id": "rec-1", "act": "say", "role": "executor", "turn": 1, "text": "机密首轮回复"},
            {"run_id": "rec-1", "act": "end", "status": "success"},
        ]
        turn2 = [
            {"run_id": "rec-2", "act": "user", "text": "第二轮待撤回"},
            {"run_id": "rec-2", "act": "say", "role": "executor", "turn": 1, "text": "第二轮回复"},
            {"run_id": "rec-2", "act": "end", "status": "success"},
        ]
        _write_events(ev_path, turn1 + turn2)
        self.assertEqual(self.call("POST", f"/{cid}/record/sync")[0], 202)
        saved2 = _wait_record("saved")
        rec_file = work_dir / saved2["relativePath"]
        self.assertIn("机密首轮需求", rec_file.read_text(encoding="utf-8"))
        self.assertIn("第二轮待撤回", rec_file.read_text(encoding="utf-8"))

        # 撤回第 2 轮 -> 会话记录.md 同步刷新为仅含第 1 轮，不含已撤回的第 2 轮
        c_rw2, r_rw2 = self.call("POST", f"/{cid}/rewind", {})
        self.assertEqual(c_rw2, 200, r_rw2)
        sc_after2, rec_after2 = self.call("GET", f"/{cid}/record")
        self.assertEqual(sc_after2, 200)
        self.assertEqual(rec_after2["status"], "saved")
        txt_after2 = rec_file.read_text(encoding="utf-8")
        self.assertIn("机密首轮需求", txt_after2)
        self.assertNotIn("第二轮待撤回", txt_after2)

        # 撤回唯一第 1 轮（剩余 0 轮）-> /record 必须变为 empty（绝不永久 blocked/record_history_gap），且文件已清理！
        c_rw1, r_rw1 = self.call("POST", f"/{cid}/rewind", {})
        self.assertEqual(c_rw1, 200, r_rw1)
        self.assertEqual(r_rw1["remainingTurns"], 0)
        sc_empty, rec_empty = self.call("GET", f"/{cid}/record")
        self.assertEqual(sc_empty, 200)
        self.assertEqual(rec_empty["status"], "empty", rec_empty)
        self.assertIsNone(rec_empty["errorCode"])
        self.assertFalse(rec_file.exists())

        # 即使工作目录中残留了无关/手工放置的 会话记录.md，0 轮外部 CLI 续发也绝不能注入 会话记录.md 读取提示！
        stale_rec = work_dir / "会话记录.md"
        stale_rec.write_text("# 旧残留\n机密首轮需求\n", encoding="utf-8")
        W.change_registry(
            lambda d: d["threads"][cid].update(
                engineBinding={"kind": "cli", "engine": "codex", "model": "gpt-6-luna"},
                cliRewindNeedsContext=True,
            )
        )
        run_task = _load_run_task_module()
        from loop import cli_engines as CE
        from types import SimpleNamespace

        captured_zero = {}

        def _fake_zero(**kwargs):
            captured_zero.update(kwargs)
            return {"ok": True, "text": "全新首轮回复", "externalSessionId": "zero-sid", "usage": {}, "turnChanges": []}

        args = SimpleNamespace(
            task="",
            out=str(run_dir / "out.md"),
            say="全新首轮提问",
            resume=str(run_dir),
            session="",
            cwd=str(work_dir),
            policy="workspace",
            force_lease=True,
            round=0,
            job="",
            scope="",
            contract="",
            trace="",
        )
        cur_th = W.registry()["threads"][cid]
        leases = []
        orig_lease = run_task.Lease

        def _track(*la, **lk):
            inst = orig_lease(*la, **lk)
            leases.append(inst)
            return inst

        try:
            with patch.object(run_task, "Lease", side_effect=_track), \
                 patch.object(CE, "run_cli_turn", side_effect=_fake_zero), \
                 patch.object(run_task, "_post", return_value=None):
                rc_z = run_task._execute_external_cli_engine(
                    args,
                    dict(cur_th["engineBinding"]),
                    task_p=None,
                    trace=None,
                    resume_p=run_dir,
                    session_p=None,
                    task="",
                    out=run_dir / "out.md",
                    work_root=work_dir,
                    bound_thread=cur_th,
                    execution_config=None,
                )
        finally:
            for inst in leases:
                try:
                    inst.release()
                except Exception:
                    pass
        self.assertEqual(rc_z, 0)
        self.assertNotIn("会话记录.md", str(captured_zero.get("prompt") or ""))
        self.assertNotIn("机密首轮需求", str(captured_zero.get("prompt") or ""))

        # 移除手工残留与进程内模拟运行的 runtime.json，另测一次「撤回至 0 轮 -> 撤销撤回」可恢复 会话记录.md 为 saved
        stale_rec.unlink(missing_ok=True)
        (run_dir / "runtime.json").unlink(missing_ok=True)
        _write_events(ev_path, turn1)
        CR.sync_after_history_rewrite(run_dir)
        self.assertEqual(self.call("GET", f"/{cid}/record")[1]["status"], "saved")
        c_rw_u, r_rw_u = self.call("POST", f"/{cid}/rewind", {})
        self.assertEqual(c_rw_u, 200, r_rw_u)
        self.assertEqual(self.call("GET", f"/{cid}/record")[1]["status"], "empty")
        c_undo_u, r_undo_u = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": r_rw_u["rewindId"]})
        self.assertEqual(c_undo_u, 200, r_undo_u)
        self.assertEqual(self.call("GET", f"/{cid}/record")[1]["status"], "saved")
        self.assertIn("机密首轮需求", (work_dir / "会话记录.md").read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # 19. [P1-6] 外部 CLI 撤回后切原生 API 完成一轮，自动清除 cliRewindNeedsContext
    # ------------------------------------------------------------------
    def test_p1_6_native_api_turn_clears_cli_rewind_needs_context(self):
        cid, run_dir = self._create_thread("P1-6切原生API清标")
        sess_path = run_dir / "session.json"
        W.change_registry(
            lambda d: d["threads"][cid].update(
                engineBinding={"kind": "cli", "engine": "codex", "externalSessionId": "old-codex"},
                externalSessions={"codex": "old-codex"},
            )
        )
        _write_events(run_dir / "events.jsonl", [{"run_id": "c1", "act": "user", "text": "旧消息"}])
        sess_path.write_text(json.dumps({"id": cid, "run_id": "c1", "status": "success", "msgs": []}), encoding="utf-8")

        c_rw, r_rw = self.call("POST", f"/{cid}/rewind", {})
        self.assertEqual(c_rw, 200, r_rw)
        self.assertTrue(W.registry()["threads"][cid].get("cliRewindNeedsContext"))

        # 切回原生 API（clear=True）
        c_eng, _ = self.call("POST", f"/{cid}/engine", {"clear": True})
        self.assertEqual(c_eng, 200)
        self.assertTrue(W.registry()["threads"][cid].get("cliRewindNeedsContext"))

        # 跑一轮原生 API main() 成功完成 -> cliRewindNeedsContext 必须清零
        run_task = _load_run_task_module()
        out_path = run_dir / "native-out.md"
        task_path = run_dir / "native-task.md"
        task_path.write_text("原生API新问题\n", encoding="utf-8")

        class FakeProv:
            name = "fake-native"
            model = "fake-native-model"
            profile = "default"
            label = "fake-native-model"

        leases = []
        orig_lease = run_task.Lease
        orig_cwd = os.getcwd()

        def _track(*la, **lk):
            inst = orig_lease(*la, **lk)
            leases.append(inst)
            return inst

        try:
            with patch.object(run_task, "Lease", side_effect=_track), \
                 patch.object(run_task.PR, "chain_from_env", return_value=FakeProv()), \
                 patch.object(run_task, "_prepare_run_context", return_value=({}, 128000, {}, 120000)), \
                 patch.object(run_task, "_prepare_execution_config", return_value=(W.registry()["threads"][cid], None)), \
                 patch.object(
                     run_task,
                     "_dispatch_cli_execution",
                     return_value={"status": "success", "turns": 1, "why": "", "final": "原生回复", "actions": []},
                 ), \
                 patch.object(run_task, "_post", return_value=None):
                rc = run_task.main([
                    "--task", str(task_path),
                    "--session", str(run_dir),
                    "--cwd", str(self.root),
                    "--out", str(out_path),
                    "--no-contract",
                    "--force-lease",
                ])
        finally:
            os.chdir(orig_cwd)
            (run_dir / "runtime.json").unlink(missing_ok=True)
            for inst in leases:
                try:
                    inst.release()
                except Exception:
                    pass

        self.assertEqual(rc, 0)
        self.assertFalse(W.registry()["threads"][cid].get("cliRewindNeedsContext"))
        self.assertFalse(json.loads(sess_path.read_text(encoding="utf-8")).get("cliRewindNeedsContext"))

    # ------------------------------------------------------------------
    # 20. [P2-1 ~ P2-4] core.autocrlf=true CRLF 保留、非 Git lastDiffSummary 清空、
    #     无锁并发双发 /rewind 稳定性、Mac darwin .casefold() 路径去重
    # ------------------------------------------------------------------
    def test_p2_autocrlf_non_git_diff_summary_concurrent_rewind_and_darwin_casefold(self):
        # P2-1: Windows core.autocrlf=true 保留 CRLF
        cid_crlf, run_dir_crlf = self._create_thread("P2-1-CRLF保留")
        repo = self.root / "p21-autocrlf-repo"
        repo.mkdir()
        exe = _find_git_exe()
        assert exe
        env = dict(
            os.environ,
            GIT_AUTHOR_NAME="Test Bot",
            GIT_AUTHOR_EMAIL="test@example.com",
            GIT_COMMITTER_NAME="Test Bot",
            GIT_COMMITTER_EMAIL="test@example.com",
        )
        subprocess.run([exe, "-C", str(repo), "init"], check=True, capture_output=True, env=env)
        subprocess.run([exe, "-C", str(repo), "config", "core.autocrlf", "true"], check=True, capture_output=True, env=env)
        (repo / "run.bat").write_bytes(b"@echo off\r\necho hello\r\n")
        subprocess.run([exe, "-C", str(repo), "add", "run.bat"], check=True, capture_output=True, env=env)
        subprocess.run([exe, "-C", str(repo), "commit", "-m", "add crlf bat"], check=True, capture_output=True, env=env)

        TR.capture_turn_checkpoint(run_dir_crlf, "run-crlf", [repo], conversation_id=cid_crlf)
        (repo / "run.bat").write_bytes(b"@echo off\r\necho modified\r\n")
        _write_events(run_dir_crlf / "events.jsonl", [
            {"run_id": "run-crlf", "act": "user", "text": "改bat"},
            *_file_receipts("run-crlf", repo, "run.bat"),
        ])

        c_crlf, r_crlf = self.call("POST", f"/{cid_crlf}/rewind", {"restoreFiles": True})
        self.assertEqual(c_crlf, 200, r_crlf)
        self.assertEqual((repo / "run.bat").read_bytes(), b"@echo off\r\necho hello\r\n")

        # P2-2: 非 Git 工作区撤回后清空 thread["lastDiffSummary"]，撤销撤回后恢复
        cid_ng, run_dir_ng = self._create_thread("P2-2非Git清空DiffSummary")
        plain = self.root / "p22-plain"
        plain.mkdir()
        (plain / "a.txt").write_text("before\n", encoding="utf-8")
        TR.capture_turn_checkpoint(run_dir_ng, "run-ng", [plain], conversation_id=cid_ng)
        (plain / "a.txt").write_text("after\n", encoding="utf-8")
        W.change_registry(
            lambda d: d["threads"][cid_ng].__setitem__(
                "lastDiffSummary",
                {"available": True, "filesChanged": 1, "added": 1, "removed": 1, "branch": "", "files": [{"path": "a.txt"}]},
            )
        )
        _write_events(run_dir_ng / "events.jsonl", [
            {"run_id": "run-ng", "act": "user", "text": "改普通文件"},
            *_file_receipts("run-ng", plain, "a.txt"),
        ])
        c_ng, r_ng = self.call("POST", f"/{cid_ng}/rewind", {"restoreFiles": True})
        self.assertEqual(c_ng, 200, r_ng)
        self.assertNotIn("lastDiffSummary", W.registry()["threads"][cid_ng])
        cu_ng, _ = self.call("POST", f"/{cid_ng}/rewind/undo", {"rewindId": r_ng["rewindId"]})
        self.assertEqual(cu_ng, 200)
        self.assertEqual(W.registry()["threads"][cid_ng]["lastDiffSummary"]["filesChanged"], 1)

        # P2-3: 无外层锁并发双发 /rewind（带乐观锁 -> [200, 409]；无乐观锁单轮 -> [200, 409 nothing_to_rewind]）
        cid_cc, run_dir_cc = self._create_thread("P2-3并发双发")
        ev_cc = run_dir_cc / "events.jsonl"
        _write_events(
            ev_cc,
            [
                {"run_id": "cc-1", "act": "user", "text": "第1轮"},
                {"run_id": "cc-2", "act": "user", "text": "第2轮"},
            ],
        )
        gen_cc = TR._current_generation(ev_cc)
        th_cc = W.registry()["threads"][cid_cc]
        barrier = threading.Barrier(2)
        results_cc: list[int] = []
        res_lock = threading.Lock()

        def _fire(payload):
            barrier.wait()
            try:
                sc, _ = TR.rewind_route(th_cc, payload, self.sv)
            except W.Problem as err:
                sc = err.status
            with res_lock:
                results_cc.append(sc)

        t1 = threading.Thread(target=_fire, args=({"expectedGeneration": gen_cc, "expectedRunId": "cc-2"},))
        t2 = threading.Thread(target=_fire, args=({"expectedGeneration": gen_cc, "expectedRunId": "cc-2"},))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertEqual(sorted(results_cc), [200, 409])
        self.assertEqual(len(ev_cc.read_text(encoding="utf-8").splitlines()), 1)

        # 再对剩余唯一 1 轮并发双发无乐观锁请求 -> 严格 [200, 409]，零损坏
        results_cc.clear()
        t3 = threading.Thread(target=_fire, args=({},))
        t4 = threading.Thread(target=_fire, args=({},))
        t3.start()
        t4.start()
        t3.join(timeout=5.0)
        t4.join(timeout=5.0)
        self.assertEqual(sorted(results_cc), [200, 409])
        self.assertEqual(ev_cc.read_text(encoding="utf-8"), "")

        # P2-4: Mac darwin APFS 大小写不敏感路径去重使用 .casefold()
        with patch.object(TR, "_CASE_INSENSITIVE_PATHS", True):
            self.assertEqual(TR._path_dedup_key("/Users/Alice/Repo"), TR._path_dedup_key("/users/alice/repo"))


if __name__ == "__main__":
    unittest.main()
