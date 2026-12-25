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

        # 模拟本轮执行产生的文件改动 + 应被过滤的临时/忽略文件
        (repo / "clean_mod.py").write_text("agent edited clean_mod\n", encoding="utf-8")
        (repo / "clean_del.py").unlink()
        (repo / "newdir" / "sub").mkdir(parents=True)
        (repo / "newdir" / "sub" / "added.py").write_text("agent created file\n", encoding="utf-8")
        (repo / "dirty_mod_again.py").write_text("agent overwrote dirty v2\n", encoding="utf-8")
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
                [{"run_id": "run-junc", "act": "user", "text": "测试联接保护"}],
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


if __name__ == "__main__":
    unittest.main()
