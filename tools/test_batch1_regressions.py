"""Batch 1 regression tests: quota error kind, video/artifact listing, machineRoom,
model attribution, selected-task resume input preservation, handoff dedup/stop anchor,
and not_git_repo machine code."""

import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from loop import action_review, artifacts, conversation_record, debugging, event_index, evidence, imagine_jobs, previews, project_work, projects, provider as P, runtime_facts, task_input, workbench as W
from loop.session import Session
from loop.task_selection import TaskSelection
from loop.tools import reset_call, set_call
import tools.test_agent_code as code_fixtures
from tools.test_conversations import ConversationFixture


class Batch1RegressionTests(unittest.TestCase):
    def test_http_403_insufficient_quota_maps_to_balance(self):
        body = json.dumps({
            "error": {
                "code": "insufficient_user_quota",
                "message": "Not enough quota to pre-consume for this request: $0.74 remaining, $2.21 required",
            }
        }).encode("utf-8")
        http_err = urllib.error.HTTPError(
            "https://example.invalid/v1/chat/completions", 403, "Forbidden", {}, io.BytesIO(body)
        )
        failure = P._http_failure(http_err)
        self.assertEqual(failure.kind, "balance")
        self.assertEqual(failure.status, 403)
        self.assertFalse(failure.can_fallback)
        self.assertIn("insufficient_user_quota", getattr(failure, "upstream_detail", ""))

    def test_resume_substantive_input_preserved_without_mutating_entries(self):
        prev_entries = [dict(kind="goal", text="测试一下功能")]
        checkpoint = dict(
            status="success",
            run_id="old-run",
            final="我已经整理好了 GPT 视角的体验报告。",
            taskInput=dict(id="task-1", revision=1),
            effectiveRequirements=dict(taskId="task-1", revision=1, entries=prev_entries),
        )
        # Bare resume keeps entries unchanged and sets no currentTurnInput.
        b_bare, m_bare = TaskSelection(checkpoint).resolve("resume:1", "run-bare", "继续")
        self.assertEqual(m_bare["entries"], prev_entries)
        self.assertNotIn("currentTurnInput", b_bare)

        # Substantive resume keeps entries unchanged (preserving contract) AND captures exact verbatim text.
        msg = "你把你的体验也像gpt和gemini一样写成报告。尽量写详实一些"
        b_sub, m_sub = TaskSelection(checkpoint).resolve("resume:1", "run-sub", msg)
        self.assertEqual(m_sub["entries"], prev_entries)
        self.assertEqual(b_sub.get("currentTurnInput"), msg)

        # Short amend keeps exact user text verbatim and attaches objective previous reply anchor.
        b_short, m_short = TaskSelection(checkpoint).resolve("amend:1", "run-short", "补进去")
        self.assertEqual(b_short["revision"], 2)
        self.assertEqual(m_short["entries"][-1]["text"], "补进去")
        self.assertIn("GPT 视角", m_short["entries"][-1].get("afterReply", ""))
        rendered = task_input.effective_text(m_short)
        self.assertIn("补进去", rendered)
        self.assertIn("紧接上一条答复", rendered)

    def test_recent_dialogue_includes_host_signed_model_attribution(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            sess = Session(d)
            sess.run_id = "run-a"
            sess.emit("user", text="写一篇报告", role="user")
            sess.emit("model_request_sent", role="executor", modelName="gemini-4-neon")
            sess.emit("say", role="executor", text="这是 Gemini 写的报告。", model="gemini-4-neon", roleSummary=True)
            sess.emit("end", status="success", turns=1)
            cp = dict(
                run_id="run-a",
                status="success",
                public_reply_persisted=True,
                final="这是 Gemini 写的报告。",
                taskInput=dict(id="t1", revision=1, readBindings={}),
            )
            entries = task_input.recent_public_dialogue(cp, d)
            self.assertIsNotNone(entries)
            text = task_input.render_recent_dialogue(entries, {}, directory=d)
            self.assertIsNotNone(text)
            payload = json.loads(text)
            self.assertEqual(payload["近期公开对话"][-1].get("回复模型"), "gemini-4-neon")

    def test_large_event_log_sync_page_avoids_catching_up_trap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            # Build a >4.2 MiB event log so default background verification triggers.
            chunk = "x" * 200
            with path.open("w", encoding="utf-8") as stream:
                for seq in range(1, 19001):
                    stream.write(json.dumps({"seq": seq, "act": "noop", "text": chunk}) + "\n")
            self.assertGreater(path.stat().st_size, 4 * 1024 * 1024)
            # First index synchronously, then append a new event and clear in-process verification cache
            # (simulating a fresh worker process reading an active >4 MiB session).
            rows_init, total_init, meta_init = event_index.page(
                path, tail=True, limit=10, background_verify=False
            )
            self.assertFalse(meta_init["catchingUp"])
            self.assertEqual(total_init, 19000)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"seq": 19001, "act": "say", "text": "fresh-tail"}) + "\n")
            with event_index._verification_lock:
                event_index._verification_cache.clear()
            rows, total, meta = event_index.page(
                path, tail=True, limit=5, background_verify=False
            )
            self.assertFalse(meta["catchingUp"])
            self.assertFalse(meta.get("verificationPending"))
            self.assertEqual(total, 19001)
            self.assertEqual(rows[-1]["seq"], 19001)
            self.assertEqual(rows[-1]["text"], "fresh-tail")

    def test_conversation_record_includes_model_and_partial_stop_summary(self):
        dlg = conversation_record.Dialogue()
        dlg.add({"act": "user", "run_id": "r1", "t": "10:00:00", "text": "第一问"})
        dlg.add({"act": "say", "run_id": "r1", "role": "executor", "turn": 1, "t": "10:00:05",
                 "text": "完整答复。", "model": "claude-fable-5-2"})
        dlg.add({"act": "user", "run_id": "r2", "t": "10:01:00", "text": "第二问"})
        dlg.add({"act": "model_request_sent", "run_id": "r2", "role": "executor", "modelName": "gemini-4-neon"})
        dlg.add({"act": "action", "run_id": "r2", "role": "executor", "state": "completed", "tool": "read_artifact"})
        dlg.add({"act": "action", "run_id": "r2", "role": "executor", "state": "completed", "tool": "inspect_code"})
        dlg.add({"act": "agent_message_chunk", "run_id": "r2", "role": "executor", "turn": 1, "t": "10:01:10",
                 "text": "我正在整理结果……"})
        dlg.add({"act": "end", "run_id": "r2", "status": "paused"})
        # Legacy turn without model keeps plain ## Agent header.
        dlg.add({"act": "say", "run_id": "r3", "role": "executor", "turn": 1, "t": "10:02:00", "text": "旧版记录。"})
        raw, truncated = dlg.markdown("owner-1")
        self.assertFalse(truncated)
        md = raw.decode("utf-8")
        self.assertIn("## Agent（claude-fable-5-2） · 10:00:05", md)
        self.assertIn("## Agent（gemini-4-neon） · 10:01:10（未完成）", md)
        self.assertIn("本轮状态：已暂停；中断前已完成 2 项操作（最后动作：inspect_code）。", md)
        self.assertIn("## Agent · 10:02:00", md)

        # Unfinished error turn with why + write target includes concise detail.
        dlg2 = conversation_record.Dialogue()
        dlg2.add({"act": "model_request_sent", "run_id": "r4", "role": "executor", "modelName": "claude-fable-5-2"})
        dlg2.add({"act": "action", "run_id": "r4", "role": "executor", "state": "completed", "tool": "write_project_file",
                  "args": {"relative_path": "report.md"}})
        dlg2.add({"act": "agent_message_chunk", "run_id": "r4", "role": "executor", "turn": 1, "t": "10:03:00",
                  "text": "部分内容"})
        dlg2.add({"act": "end", "run_id": "r4", "status": "error", "why": "模型接口 HTTP 403 配额不足"})
        md2 = dlg2.markdown("owner-2")[0].decode("utf-8")
        self.assertIn("本轮状态：执行失败（模型接口 HTTP 403 配额不足）；中断前已完成 1 项操作（最后动作：write_project_file(report.md)）。", md2)

    def test_checkpoint_fallback_preserves_model_in_previous_and_recent_dialogue(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cp = dict(
                run_id="run-cp",
                status="success",
                public_reply_persisted=True,
                model="gpt-5.4",
                final="这是回退读取到的公开答复。",
                taskInput=dict(id="t1", revision=1, readBindings={}),
            )
            prev_text, _ = task_input.previous_public_exchange(cp, d)
            self.assertEqual(json.loads(prev_text).get("回复模型"), "gpt-5.4")
            entries = task_input.recent_public_dialogue(cp, d)
            self.assertIsNotNone(entries)
            rendered = task_input.render_recent_dialogue(entries, {}, directory=d)
            self.assertEqual(json.loads(rendered)["近期公开对话"][-1].get("回复模型"), "gpt-5.4")

    def test_recent_dialogue_preserves_model_on_error_turns(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            sess = Session(d)
            sess.run_id = "run-err"
            sess.emit("user", text="写一份体验报告", role="user")
            sess.emit("model_request_sent", role="executor", modelName="claude-fable-5-2")
            sess.emit("end", status="error", why="HTTP 403 insufficient_user_quota")
            entries = task_input.recent_public_dialogue(
                {"run_id": "run-err", "status": "error", "taskInput": {"id": "t-err", "readBindings": {}}}, d
            )
            rendered = json.loads(task_input.render_recent_dialogue(entries, {}, directory=d))
            turn = rendered["近期公开对话"][-1]
            self.assertEqual(turn.get("状态"), "error")
            self.assertEqual(turn.get("回复模型"), "claude-fable-5-2")


class Batch1SessionFixtureTests(ConversationFixture, unittest.TestCase):
    setup_code = code_fixtures.AgentCodeTests.setup_code
    grant = code_fixtures.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        self.setup_code()

    def test_video_job_listing_artifact_listing_and_machine_room_facts(self):
        ident = self.t["id"]
        session_dir = Path(self.sv._resolve_sid(ident))
        jobs_dir = session_dir / "imagine-video-jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        op_id = "a" * 32
        W.atomic_json(
            jobs_dir / f"{op_id}.json",
            {
                "operationId": op_id,
                "source": {"sessionId": ident, "runId": "r1", "actionId": "act1", "role": "executor"},
                "title": "探测视频",
                "prompt": "A rotating cyan cube",
                "params": {"duration": 1, "resolution": "480p", "aspect_ratio": "1:1", "generate_audio": False},
                "state": "polling",
                "updatedAt": 1797527000.0,
            },
        )
        listed = imagine_jobs.list_jobs(ident, session_dir)
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["jobs"][0]["operationId"], op_id)
        self.assertEqual(listed["jobs"][0]["params"]["resolution"], "480p")

        # Publish a session artifact and verify read_artifact(None) lists it.
        pub = artifacts.publish(
            ident,
            {"title": "总结笔记", "text": "hello", "format": "markdown"},
            {"actor": "agent", "actionId": "act2", "runId": "r1"},
        )
        tok = set_call(dict(sessionId=ident, runId="r1", actionId="act3", tool="read_artifact"))
        self.addCleanup(reset_call, tok)
        art_list = artifacts.tool_read(self.execution_root, None)
        self.assertTrue(art_list["ok"], art_list)
        self.assertEqual(art_list["count"], 1)
        self.assertEqual(art_list["artifacts"][0]["id"], pub["id"])
        self.assertIsInstance(art_list["artifacts"][0]["updatedAt"], (int, float))
        self.assertGreater(art_list["artifacts"][0]["updatedAt"], 0)
        self.assertRegex(art_list["artifacts"][0].get("updatedAtLocal", ""), r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

        # inspect_project_work (with session_dir) aligns with frontend 草稿与产物 (artifacts + videoJobs).
        pw = project_work.listing(ident, root=self.execution_root, session_dir=session_dir)
        self.assertEqual(len(pw["artifacts"]), 1)
        self.assertEqual(pw["artifacts"][0]["id"], pub["id"])
        self.assertIsInstance(pw["artifacts"][0]["updatedAt"], (int, float))
        self.assertEqual(len(pw["videoJobs"]), 1)
        self.assertEqual(pw["videoJobs"][0]["operationId"], op_id)
        self.assertRegex(pw["videoJobs"][0].get("updatedAtLocal", ""), r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

        # Plain listing(ident) preserves HTTP route schema without extra keys.
        http_pw = project_work.listing(ident)
        self.assertEqual(set(http_pw.keys()), {"drafts", "rollbacks", "outputs"})

        # HTTP route GET /artifacts includes both artifacts and videoJobs.
        status, body = artifacts.route(ident, [], "GET", {}, {}, self.sv)
        self.assertEqual(status, 200)
        self.assertEqual(len(body["artifacts"]), 1)
        self.assertEqual(len(body["videoJobs"]), 1)
        self.assertEqual(body["videoJobs"][0]["operationId"], op_id)

        # runtime_facts machineRoom includes both videoJobs and artifacts (and omits when empty).
        sess = Session(session_dir)
        room = runtime_facts._collect_machine_room(sess)
        self.assertIn("videoJobs", room)
        self.assertIn("artifacts", room)
        self.assertEqual(room["videoJobs"][0]["operationId"], op_id)

    def test_non_git_directory_returns_not_git_repo_code(self):
        from loop import permissions
        import shutil

        status, _ = permissions.route("POST", [], {"mode": "full", "expectedRevision": 1, "confirm": True})
        self.assertEqual(status, 200)
        p_path = f"/{self.t['id']}/permissions"
        st, cur = self.call("GET", p_path)
        self.assertEqual(st, 200, cur)
        st, after = self.call("POST", p_path, {"mode": "full", "expectedRevision": cur["revision"], "confirm": True})
        self.assertEqual(st, 200, after)
        ws_path = Path(self.ws["path"])
        git_dir = ws_path / ".git"
        if git_dir.exists():
            shutil.rmtree(git_dir, ignore_errors=True)
        (ws_path / "demo.py").write_text("print('hi')\n", encoding="utf-8")
        rid = self.r["id"]
        tok = set_call(dict(sessionId=self.t["id"], runId="ng1", actionId="a1", tool="start_application"))
        self.addCleanup(reset_call, tok)
        prev_res = previews.invoke(
            self.execution_root, "preview-start", resource_id=rid,
            expected_revision=W.current_revision(self.ws),
            argv=["python", "-m", "http.server", "{port}"],
        )
        self.assertFalse(prev_res["ok"])
        self.assertEqual(prev_res["code"], "not_git_repo")
        self.assertIn("不是 Git 仓库", prev_res["error"])

        dbg_res = debugging.invoke(
            self.execution_root, "debug-start", resource_id=rid,
            expected_revision=W.current_revision(self.ws),
            program="demo.py", lines=[1],
        )
        self.assertFalse(dbg_res["ok"])
        self.assertEqual(dbg_res["code"], "not_git_repo")
        self.assertIn("不是 Git 仓库", dbg_res["error"])

    def test_session_media_and_no_arg_read_artifact_action_evidence_allowed_until_revoked(self):
        ident = self.t["id"]
        session_dir = Path(self.sv._resolve_sid(ident))
        sess = Session(session_dir)
        # Seed a published session artifact and an action scope grant for run r_ev.
        pub = artifacts.publish(
            ident,
            {"title": "演示视频说明", "text": "video-ready", "format": "markdown"},
            {"actor": "agent", "actionId": "a_pub", "runId": "r_ev"},
        )
        scope_now = projects.scope(ident)
        req_dir = session_dir / "context-requests"
        req_dir.mkdir(parents=True, exist_ok=True)
        W.atomic_json(
            req_dir / "r_ev-1.json",
            {
                "runId": "r_ev",
                "role": "executor",
                "at": 100.0,
                "resourceScope": {"resources": scope_now["resources"]},
            },
        )

        # Verify check_history_scope accepts generate_video, read_video_generation, generate_image, and no-arg read_artifact.
        base_at = 9999999999.0
        for tool_name in ("generate_video", "read_video_generation", "generate_image", "read_artifact"):
            rec = {
                "id": "a" * 32,
                "runId": "r_ev",
                "role": "executor",
                "tool": tool_name,
                "state": "completed",
                "input": {},
                "startedAt": base_at,
                "finishedAt": base_at,
            }
            evidence.check_history_scope(ident, self.execution_root, rec, archive_dir=session_dir)
            evidence.check_output_access(ident, rec)
            self.assertFalse(action_review.graph(ident, rec, 0)["restricted"], tool_name)

        # Revoking the session artifact must restrict historical no-arg read_artifact() snapshots.
        W.change_registry(
            lambda reg: reg["threads"][ident]["artifacts"][pub["id"]].update(permission="revoked")
        )
        no_arg_read = {
            "id": "b" * 32,
            "runId": "r_ev",
            "role": "executor",
            "tool": "read_artifact",
            "state": "completed",
            "input": {},
            "startedAt": base_at,
            "finishedAt": base_at,
        }
        self.assertTrue(action_review.graph(ident, no_arg_read, 0)["restricted"])
        with self.assertRaises(W.Problem):
            evidence.check_output_access(ident, no_arg_read)

    def test_attachment_only_send_accepted_and_recorded_objectively(self):
        import base64
        from loop import attachments as A, context_archive

        ident = self.t["id"]
        session_dir = Path(self.sv._resolve_sid(ident))
        # Empty text with no attachments is still rejected.
        st_empty, err_empty = self.call("POST", f"/{ident}/send", {"text": "   "})
        self.assertEqual(st_empty, 400, err_empty)

        # Upload a markdown attachment and verify attachment-only send succeeds without fake user text.
        raw = "# 验收清单\n- 检查项 1\n".encode("utf-8")
        st_up, uploaded = self.call(
            "POST",
            f"/{ident}/attachments",
            {"name": "粘贴文档.md", "data": base64.b64encode(raw).decode("ascii")},
        )
        self.assertEqual(st_up, 200, uploaded)
        aid = uploaded["id"]
        scope_rev = projects.scope(ident)["revision"]

        captured = {}
        def fake_continue(d, text, *args, **kwargs):
            captured["text"] = text
            captured["attachment_ids"] = kwargs.get("attachment_ids")
            return 200, {"session": d.name, "runId": "run-att-only"}

        with patch.object(self.sv, "_continue", side_effect=fake_continue):
            st_send, sent = self.call(
                "POST",
                f"/{ident}/send",
                {"text": "", "attachmentIds": [aid], "expectedScopeRevision": scope_rev},
            )
        self.assertEqual(st_send, 200, sent)
        self.assertEqual(captured.get("text"), "")
        self.assertEqual(captured.get("attachment_ids"), [aid])

        # prepare_turn + display_input keeps display text "" and preserves attachment metadata + verbatim preview.
        prepared = projects.prepare_turn(session_dir, "", attachment_ids=[aid])
        disp, parts, meta_atts = projects.display_input(
            session_dir, prepared, with_parts=True, with_attachments=True
        )
        self.assertEqual(disp, "")
        self.assertEqual([item["id"] for item in meta_atts], [aid])
        self.assertIn("粘贴文档.md", prepared)
        self.assertIn("验收清单", prepared)
        self.assertIn("验收清单", projects.attachment_selection_preview(session_dir, meta_atts))

        # public_turn, dialogue_source, progress.update, and 会话记录.md preserve attachment-only user turns objectively.
        row = {"act": "user", "run_id": "r-att", "seq": 1, "t": "11:36:00", "text": "", "attachments": meta_atts}
        self.assertEqual(context_archive.public_turn(row, 200)["text"], "[附件：粘贴文档.md]")
        self.assertEqual(context_archive.dialogue_source(row)[0], "[附件：粘贴文档.md]")
        dlg = conversation_record.Dialogue()
        dlg.add(row)
        md = dlg.markdown("owner-att")[0].decode("utf-8")
        self.assertIn("## 用户 · 11:36:00", md)
        self.assertIn("[附件：粘贴文档.md]", md)

        # Verify progress_runs records non-empty goal + goalSource for pure-attachment user events.
        sess = Session(session_dir)
        sess.run_id = "r-att"
        sess.emit("user", text="", attachments=meta_atts)
        sess.emit("model_request_sent", role="executor", modelName="gemini-4-neon")
        sess.emit("say", role="executor", text="收到验收文档。", model="gemini-4-neon", roleSummary=True)
        # Emit 240 internal tool/delta rows after the reply so a single 96-row slice would be empty.
        for idx in range(240):
            sess.emit("delta", role="executor", kind="think", text=f"step-{idx}")
        with evidence.projection(session_dir, full_catchup=True) as (db, _):
            prow = db.execute("SELECT data FROM progress_runs WHERE id=?", ("r-att",)).fetchone()
            self.assertIsNotNone(prow)
            pdata = json.loads(prow[0])
            self.assertEqual(pdata["goal"], "[附件：粘贴文档.md]")
            self.assertIsNotNone((pdata.get("goalSource") or {}).get("record", {}).get("offset"))

        # Verify read_dialogue scans past 240 internal rows and returns real turns with model attribution.
        scope_now = projects.scope(ident)
        req_dir = session_dir / "context-requests"
        req_dir.mkdir(parents=True, exist_ok=True)
        W.atomic_json(
            req_dir / "r-att-1.json",
            {"runId": "r-att", "role": "executor", "at": 0.0, "resourceScope": {"resources": scope_now["resources"]}},
        )
        tok = set_call(dict(sessionId=ident, runId="r-cur", actionId="act-rd", tool="read_conversation_dialogue"))
        self.addCleanup(reset_call, tok)
        from loop import code_service
        with patch.object(code_service.RuntimeView, "_resolve_sid", return_value=session_dir):
            res = context_archive.read_dialogue(self.execution_root)
        self.assertTrue(res["ok"])
        self.assertFalse(res["catchingUp"])
        self.assertGreaterEqual(len(res["turns"]), 2)
        say_turn = next(t for t in res["turns"] if t["role"] != "user")
        self.assertEqual(say_turn.get("model"), "gemini-4-neon")
        self.assertIn("收到验收文档", say_turn["text"])


if __name__ == "__main__":
    unittest.main()
