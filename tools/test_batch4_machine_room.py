"""Batch 4 Machine Room & Usage Breakdown end-to-end regression tests."""

import base64
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.test_conversations import ConversationFixture
import tools.test_agent_code as code_fixtures
from loop import (
    artifacts,
    cost,
    debugging,
    imagine_jobs,
    port_owner,
    previews,
    projects,
    runtime as RT,
    test_workroom,
    verification_workspace,
    workbench as W,
)
from loop.tools import reset_call, set_call


VIDEO_FIXTURE_MP4 = Path(__file__).parent / "fixtures" / "video-attachments" / "blue-red.mp4"


class Batch4ApplicationsTests(ConversationFixture, unittest.TestCase):
    setup_code = code_fixtures.AgentCodeTests.setup_code
    grant = code_fixtures.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        env_patch = patch.dict(os.environ, {"HARNESS_DATA": str(self.root)})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        from loop import permissions

        status, _ = permissions.route("POST", [], {
            "mode": "full", "expectedRevision": 1, "confirm": True,
        })
        self.assertEqual(status, 200)

    def test_directory_env_port_placeholder_incremental_log_stale_and_browser_hop(self):
        code_dir = self.setup_code(permission_mode="full")
        W.safe_git(self.ws, ["switch", "-c", "agent/b4-preview"])
        frontend = code_dir / "frontend"
        frontend.mkdir()
        (frontend / "srv.py").write_text(
            "import http.server, os, sys\n"
            "port = int(os.environ['PORT'])\n"
            "tag = os.environ.get('APP_TAG', '')\n"
            "has_harness = any(k.upper().startswith('HARNESS_') for k in os.environ)\n"
            "print(f'BOOT cwd={os.path.basename(os.getcwd())} tag={tag} harness={has_harness}', flush=True)\n"
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers()\n"
            "        self.wfile.write(f'{tag}:{os.path.basename(os.getcwd())}'.encode())\n"
            "    def log_message(self, fmt, *a):\n"
            "        print('REQ ' + (fmt % a), flush=True)\n"
            "http.server.HTTPServer(('127.0.0.1', port), H).serve_forever()\n",
            encoding="utf-8",
        )
        token = set_call(dict(
            sessionId=self.t["id"], runId="b4-run", actionId="start-preview",
            tool="start_application",
        ))
        self.addCleanup(reset_call, token)

        class _FakeBrowser:
            def available(self):
                return True

            def open_page(self, url, conversation_id=None):
                return {"ok": True, "targetId": "tab:fake-1", "url": url, "title": "Preview"}

        with patch("loop.desktop_backend.browser_backend", return_value=_FakeBrowser()):
            res = previews.invoke(
                self.execution_root,
                "preview-start",
                resource_id=self.r["id"],
                expected_revision=W.current_revision(self.ws),
                argv=[sys.executable, "srv.py"],
                directory="frontend",
                env={"PORT": "{port}", "APP_TAG": "batch4-ok"},
                open_in_browser=True,
            )
        self.assertTrue(res["ok"], res)
        app = res["preview"]

        def _cleanup_preview():
            import time as _t
            previews.stop(self.t["id"], app["id"])
            deadline = _t.monotonic() + 10
            while app["processId"] in W._processes and _t.monotonic() < deadline:
                _t.sleep(0.05)

        self.addCleanup(_cleanup_preview)
        self.assertEqual(app["directory"], "frontend")
        self.assertEqual(app.get("envKeys"), ["APP_TAG", "PORT"])
        self.assertIn("BOOT cwd=frontend tag=batch4-ok harness=False", app["log"])
        self.assertEqual(res["browserPage"]["targetId"], "tab:fake-1")
        self.assertEqual(res["browserPage"]["url"], app["url"])

        # 增量日志游标 + 磁盘修改触发 staleNotice
        cursor = app["logNext"]
        self.assertGreater(cursor, 0)
        (frontend / "changed.txt").write_text("edited", encoding="utf-8")
        st = previews.invoke(
            self.execution_root,
            "preview-status",
            resource_id=self.r["id"],
            preview_id=app["id"],
            log_after=cursor,
        )
        self.assertTrue(st["ok"], st)
        self.assertTrue(st["preview"]["stale"])
        self.assertIn("staleNotice", st["preview"])
        self.assertEqual(st["preview"]["logOffset"], cursor)

        # 拒绝 HARNESS_* 环境变量注入
        bad = previews.invoke(
            self.execution_root,
            "preview-start",
            resource_id=self.r["id"],
            expected_revision=W.current_revision(self.ws),
            argv=[sys.executable, "srv.py"],
            env={"PORT": "{port}", "HARNESS_CREDS": "evil"},
        )
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["code"], "invalid_env")

    def test_port_owner_recognizes_ipv6_loopback_listener(self):
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            sock.bind(("::1", 0))
            sock.listen(1)
            port = sock.getsockname()[1]
            self.assertTrue(
                port_owner.owned_listener(port, os.getpid(), RT.identity(os.getpid()))
            )
        finally:
            sock.close()


@unittest.skipUnless(os.name == "nt", "Agent debug process-family ownership initially supports Windows")
class Batch4DebugTests(ConversationFixture, unittest.TestCase):
    setup_code = code_fixtures.AgentCodeTests.setup_code
    grant = code_fixtures.AgentCodeTests.grant

    def test_module_launch_conditional_cross_file_bp_stop_context_and_step_settle(self):
        code_dir = self.setup_code(permission_mode="full")
        W.safe_git(self.ws, ["switch", "-c", "agent/b4-debug"])
        pkg = code_dir / "pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "helper.py").write_text(
            "def compute(x):\n"
            "    doubled = x * 2\n"
            "    total = doubled + 1\n"
            "    return total\n",
            encoding="utf-8",
        )
        (pkg / "runner.py").write_text(
            "from pkg.helper import compute\n"
            "results = [compute(i) for i in (3, 7)]\n"
            "print('DONE', results)\n",
            encoding="utf-8",
        )
        token = set_call(dict(
            sessionId=self.t["id"], runId="b4-dbg", actionId="start-dbg",
            tool="start_python_debug",
        ))
        self.addCleanup(reset_call, token)

        res = debugging.invoke(
            self.execution_root,
            "debug-start",
            resource_id=self.r["id"],
            module="pkg.runner",
            breakpoints=[{"file": "pkg/helper.py", "line": 3, "condition": "x == 7"}],
            expected_revision=W.current_revision(self.ws),
        )
        self.assertTrue(res["ok"], res)
        dbg = res["debugger"]
        self.addCleanup(lambda: debugging.stop(self.t["id"], dbg["id"]))
        self.assertEqual(dbg["state"], "stopped")
        ctx = dbg.get("stopContext") or {}
        self.assertEqual(ctx.get("file"), "pkg/helper.py")
        self.assertEqual(ctx.get("line"), 3)
        self.assertTrue(any("->    3:" in line for line in ctx.get("sourceSnippet") or []))
        locals_map = {item["name"]: item["value"] for item in ctx.get("locals") or []}
        self.assertEqual(locals_map.get("x"), "7")
        self.assertEqual(locals_map.get("doubled"), "14")

        # 单步 next 自动等待停驻到第 4 行并刷新 stopContext
        step = debugging.invoke(
            self.execution_root,
            "debug-control",
            resource_id=self.r["id"],
            debugger_id=dbg["id"],
            command="next",
        )
        self.assertTrue(step["ok"], step)
        step_ctx = step["debugger"].get("stopContext") or {}
        self.assertEqual(step["debugger"]["state"], "stopped")
        self.assertEqual(step_ctx.get("line"), 4)
        step_locals = {item["name"]: item["value"] for item in step_ctx.get("locals") or []}
        self.assertEqual(step_locals.get("total"), "15")

    def test_exception_breakpoint_stops_with_context(self):
        code_dir = self.setup_code(permission_mode="full")
        W.safe_git(self.ws, ["switch", "-c", "agent/b4-exc"])
        (code_dir / "boom.py").write_text(
            "x = 10\n"
            "y = 0\n"
            "z = x / y\n",
            encoding="utf-8",
        )
        token = set_call(dict(
            sessionId=self.t["id"], runId="b4-exc", actionId="start-exc",
            tool="start_python_debug",
        ))
        self.addCleanup(reset_call, token)
        res = debugging.invoke(
            self.execution_root,
            "debug-start",
            resource_id=self.r["id"],
            program="boom.py",
            exception_breakpoints=["uncaught"],
            expected_revision=W.current_revision(self.ws),
        )
        self.assertTrue(res["ok"], res)
        dbg = res["debugger"]
        self.addCleanup(lambda: debugging.stop(self.t["id"], dbg["id"]))
        self.assertEqual(dbg["state"], "stopped")
        ctx = dbg.get("stopContext") or {}
        self.assertEqual(ctx.get("reason"), "exception")
        self.assertEqual(ctx.get("line"), 3)


class Batch4WorkroomArtifactsAndUsageTests(ConversationFixture, unittest.TestCase):
    setup_code = code_fixtures.AgentCodeTests.setup_code
    grant = code_fixtures.AgentCodeTests.grant

    def test_workroom_stack_detection_delete_and_env_summary(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "proj"
            ws.mkdir()
            (ws / "package.json").write_text('{"name":"demo"}', encoding="utf-8")
            (ws / "pyproject.toml").write_text('[project]\nname="demo"\n', encoding="utf-8")
            listed = test_workroom.manage("t1", "task1", "list", workspace_path=str(ws))
            self.assertIn("node", listed["detectedStacks"])
            self.assertIn("python", listed["detectedStacks"])
            top_ids = [item["id"] for item in listed["scenarios"][:3]]
            self.assertEqual(set(top_ids), {"builtin:python", "builtin:node", "builtin:http_contract"})
            self.assertTrue(all(item.get("recommended") for item in listed["scenarios"][:3]))

            saved = test_workroom.manage(
                "t1", "task1", "save",
                definition={"name": "custom-smoke", "script": "assert 1 == 1"},
            )
            with self.assertRaises(W.Problem):
                test_workroom.manage("t1", "task1", "delete", scenario_id="builtin:node")
            with self.assertRaises(W.Problem):
                test_workroom.manage(
                    "t1", "task1", "delete", scenario_id=saved["id"], expected_version="0" * 64
                )
            deleted = test_workroom.manage(
                "t1", "task1", "delete", scenario_id=saved["id"], expected_version=saved["version"]
            )
            self.assertTrue(deleted["ok"])
            self.assertEqual(deleted["deleted"], saved["id"])

            # 纯 Markdown 目录无特征文件时显式返回空 detectedStacks / recommendedIds 与说明
            md_only = Path(td) / "docs-only"
            md_only.mkdir()
            (md_only / "notes.md").write_text("# notes\n", encoding="utf-8")
            empty_listed = test_workroom.manage("t1", "task1", "list", workspace_path=str(md_only))
            self.assertEqual(empty_listed["detectedStacks"], [])
            self.assertEqual(empty_listed["recommendedIds"], [])
            self.assertIn("stackNotice", empty_listed)

            # 保留环境透明摘要
            env_base = Path(td) / "fake-lease"
            (env_base / "environment" / "node_cache").mkdir(parents=True)
            (env_base / "environment" / "deps.txt").write_text("pytest==8.0", encoding="utf-8")
            entries, count = verification_workspace._prepared_summary(env_base)
            self.assertEqual(count, 2)
            self.assertEqual({e["name"] for e in entries}, {"node_cache", "deps.txt"})
            self.assertEqual(verification_workspace._format_bytes(2 * 1024 * 1024), "2.0 MiB")

    def test_mp4_artifact_frame_extraction_export_and_cancel_job(self):
        code_dir = self.setup_code(permission_mode="full")
        self.assertTrue(VIDEO_FIXTURE_MP4.is_file(), VIDEO_FIXTURE_MP4)
        published = artifacts.publish(
            self.t["id"],
            {"title": "测试成片"},
            {"actor": "agent", "actionId": "act-vid", "runId": "r1", "tool": "generate_video"},
            prepared_video=VIDEO_FIXTURE_MP4,
        )
        aid = published["id"]
        vid = published["version"]["id"]

        # 1. 元信息与抽帧自检
        token = set_call(dict(
            sessionId=self.t["id"], runId="r1", actionId="act-read",
            tool="read_artifact", nativeExecutor=True, role="executor",
        ))
        self.addCleanup(reset_call, token)
        meta = artifacts.tool_read(self.execution_root, aid, vid)
        self.assertTrue(meta["ok"], meta)
        self.assertEqual(meta["readKind"], "video_metadata")
        self.assertAlmostEqual(meta["durationSeconds"], 2.0, places=1)

        frames = artifacts.tool_read(
            self.execution_root, aid, vid,
            video={"start_seconds": 0.3, "end_seconds": 1.3, "frame_count": 2},
        )
        self.assertTrue(frames["ok"], frames)
        self.assertEqual(frames["readKind"], "video_frames")
        self.assertEqual(len(frames["frames"]), 2)
        self.assertEqual(frames["image"]["source"]["kind"], "artifact-video-frames")
        self.assertTrue(frames["image"]["data_url"].startswith("data:image/jpeg;base64,"))

        # 2. 受控导出整段 MP4 与单帧无水印 PNG 封面到项目暂存区
        (code_dir / "assets").mkdir()
        export_token = set_call(dict(
            sessionId=self.t["id"], runId="r1", actionId="act-exp",
            tool="export_artifact_to_project", nativeExecutor=True, role="executor",
        ))
        try:
            exp_mp4 = artifacts.tool_export_to_project(
                self.execution_root, aid, "assets/demo.mp4", resource_id=self.r["id"]
            )
            self.assertTrue(exp_mp4["ok"], exp_mp4)
            self.assertEqual(exp_mp4["path"], "assets/demo.mp4")
            self.assertEqual(exp_mp4["sha256"], published["version"]["hash"])

            exp_cover = artifacts.tool_export_to_project(
                self.execution_root, aid, "assets/cover.png",
                resource_id=self.r["id"], frame_seconds=0.3,
            )
            self.assertTrue(exp_cover["ok"], exp_cover)
            self.assertEqual(exp_cover["extractedFrame"]["format"], "PNG")
            self.assertEqual(exp_cover["extractedFrame"]["width"], 80)
            self.assertEqual(exp_cover["extractedFrame"]["height"], 48)
        finally:
            reset_call(export_token)

        # 3. 取消排队中的视频任务
        sdir = self.sv._resolve_sid(self.t["id"])
        op_id = "a" * 32
        job_path = imagine_jobs._path(sdir, op_id)
        imagine_jobs._write(
            job_path,
            {
                "operationId": op_id,
                "source": {"sessionId": self.t["id"], "runId": "r1", "actionId": "a1", "role": "executor"},
                "title": "待取消视频",
                "prompt": "a cat",
                "params": {"duration": 2},
                "connection": "conn1",
            },
            state="queued",
        )
        cancelled = imagine_jobs.cancel_job(self.t["id"], sdir, op_id)
        self.assertTrue(cancelled["ok"])
        self.assertTrue(cancelled["cancelled"])
        self.assertEqual(cancelled["state"], "failed")
        self.assertEqual(cancelled["code"], "cancelled")

    def test_token_and_cost_breakdown_splits_main_subtasks_media_and_actual_billing(self):
        self.setup_code(permission_mode="full")
        sdir = Path(self.sv._resolve_sid(self.t["id"]))
        child_id = "child-sub-1"
        child_dir = sdir.parent / child_id
        child_dir.mkdir(parents=True, exist_ok=True)
        W.change_registry(lambda data: data["threads"].__setitem__(
            child_id, {"id": child_id, "subtaskOf": self.t["id"], "title": "子调研"}
        ))

        # 写入主会话与子任务 llm 事件（包含已配单价模型、含思考 Token 的未配单价模型、缺失 usage 调用）
        (sdir / "events.jsonl").write_text(
            "\n".join([
                json.dumps({"act": "llm", "turn": 1, "model": "priced-model", "prompt_tokens": 1000, "completion_tokens": 500, "prompt_cache_hit_tokens": 400}),
                json.dumps({"act": "llm", "turn": 2, "model": "unpriced-model", "prompt_tokens": 2000, "completion_tokens": 200, "total_tokens": 2700}),
                json.dumps({"act": "llm", "turn": 3, "model": "priced-model"}),
            ]) + "\n",
            encoding="utf-8",
        )
        (child_dir / "events.jsonl").write_text(
            json.dumps({"act": "llm", "turn": 1, "model": "priced-model", "prompt_tokens": 500, "completion_tokens": 250}) + "\n",
            encoding="utf-8",
        )
        # 写入 1 条视频任务 + 1 张生图成果
        op_id = "b" * 32
        imagine_jobs._write(
            imagine_jobs._path(sdir, op_id),
            {
                "operationId": op_id,
                "source": {"sessionId": self.t["id"], "runId": "r1", "actionId": "a1", "role": "executor"},
                "title": "片头动画",
                "prompt": "sunset",
                "params": {"duration": 5, "resolution": "720p"},
                "connection": "c1",
            },
            state="completed",
        )
        from io import BytesIO
        from PIL import Image
        buf = BytesIO()
        Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, format="PNG")
        artifacts.publish(
            self.t["id"],
            {"title": "海报"},
            {"actor": "agent", "actionId": "img1", "runId": "r1", "tool": "generate_image", "model": "grok-imagine-image"},
            prepared_image=(buf.getvalue(), "image/png", {"width": 8, "height": 8}),
        )

        prices_file = sdir / "prices-test.json"
        prices_file.write_text(
            json.dumps({"version": 1, "currency": "USD", "models": {"priced-model": {"in": 2.0, "out": 8.0}}}),
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"HARNESS_PRICES": str(prices_file)}):
            status, body = self.call("GET", f"/{self.t['id']}/usage")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["main"]["calls"], 3)
        self.assertEqual(body["main"]["promptTokens"], 3000)
        self.assertEqual(body["main"]["completionTokens"], 700)
        self.assertEqual(body["main"]["reasoningTokens"], 500)
        self.assertEqual(body["main"]["totalTokens"], 4200)
        self.assertEqual(
            sum(row["totalTokens"] for row in body["main"]["byModel"]),
            body["main"]["totalTokens"],
        )
        self.assertEqual(
            body["main"]["promptTokens"] + body["main"]["completionTokens"] + body["main"]["reasoningTokens"],
            body["main"]["totalTokens"],
        )
        self.assertEqual(body["main"]["cacheHitTokens"], 400)
        self.assertEqual(body["main"]["missingUsageCalls"], 1)
        self.assertEqual(body["subtasks"]["count"], 1)
        self.assertEqual(body["subtasks"]["totalTokens"], 750)
        self.assertEqual(body["totals"]["reasoningTokens"], 500)
        self.assertEqual(body["totals"]["totalTokens"], 4950)
        self.assertEqual(body["media"]["videoCount"], 1)
        self.assertEqual(body["media"]["completedVideoSeconds"], 5)
        self.assertEqual(body["media"]["imageCount"], 1)
        # priced-model: main=(1000*2 + 500*8)/1e6 = 0.006, sub=(500*2 + 250*8)/1e6 = 0.003 => total 0.009
        self.assertAlmostEqual(body["costEstimate"]["mainEstimated"], 0.006, places=6)
        self.assertAlmostEqual(body["costEstimate"]["subtasksEstimated"], 0.003, places=6)
        self.assertAlmostEqual(body["costEstimate"]["estimatedTotal"], 0.009, places=6)
        self.assertEqual(body["costEstimate"]["unpricedCalls"], 1)
        self.assertEqual(body["costEstimate"]["unpricedModels"], ["unpriced-model"])
        self.assertTrue(body["costEstimate"]["isPartial"])
        self.assertTrue(body["costEstimate"]["priceFilePath"].endswith("prices-test.json"))
        self.assertIn("prices.json", body["costEstimate"]["priceConfigHint"])
        self.assertIsNone(body["costEstimate"]["mediaEstimated"])
        self.assertFalse(body["actualBilling"]["available"])
        self.assertEqual(body["actualBilling"]["source"], "provider_console")

    def test_machine_room_guides_progressive_disclosure_without_top_level_bloat(self):
        self.setup_code(permission_mode="full")
        from loop.executor_core import (
            ExecutorCore,
            _APPLICATIONS_PLAYBOOK,
            _ARTIFACTS_PLAYBOOK,
            _DEBUG_PLAYBOOK,
            _HISTORY_PLAYBOOK,
            _WORKROOM_PLAYBOOK,
        )
        from loop.session import Session
        from loop.tools import default_registry

        sdir = Path(self.sv._resolve_sid(self.t["id"]))
        sess = Session(sdir)
        sess.task_input = {"id": "task-guide", "title": "帮我检查这份普通说明文档"}
        reg = default_registry(Path(self.execution_root))
        core = ExecutorCore(sess, Path(self.execution_root))
        core.install(reg)

        # 顶层系统指令零膨胀（Git 仓库含 1 行 workspace 指针 ~1459 字，不含四大机房操作细则）
        top = core.instruction()
        self.assertLessEqual(len(top), 1500)
        for marker in ("open_in_browser", "stopContext", "export_artifact_to_project", "builtin:http_contract"):
            self.assertNotIn(marker, top)

        # 普通轮次实际发给模型的工具声明未挂载 Batch 4 长尾工具
        selected_names = {s["name"] for s in reg.schemas()}
        self.assertNotIn("export_artifact_to_project", selected_names)
        self.assertNotIn("read_session_usage", selected_names)
        self.assertNotIn("start_application", selected_names)
        self.assertNotIn("start_python_debug", selected_names)
        self.assertNotIn("test_workroom", selected_names)

        # 按需开启五个专业组各自下发专属 guide，重复开启不再重复贴 guide
        use_group = reg.get("use_tool_group").fn
        expected = {
            "workroom": _WORKROOM_PLAYBOOK,
            "debug": _DEBUG_PLAYBOOK,
            "artifacts": _ARTIFACTS_PLAYBOOK,
            "history": _HISTORY_PLAYBOOK,
        }
        if "applications" in core.budget_groups:
            expected["applications"] = _APPLICATIONS_PLAYBOOK
        for grp, playbook in expected.items():
            first = use_group(group=grp)
            self.assertTrue(first["ok"], first)
            self.assertEqual(first.get("guide"), playbook)
            second = use_group(group=grp)
            self.assertTrue(second.get("alreadyEnabled"))
            self.assertNotIn("guide", second)
            self.assertIn("guideNote", second)

    def test_per_run_token_usage_persists_on_end_and_includes_subtasks(self):
        from loop import cost
        from loop.loop import _publish_run_end
        from loop.session import Session

        self.setup_code(permission_mode="full")
        sdir = Path(self.sv._resolve_sid(self.t["id"]))
        sess = Session(sdir)

        # 写入第一轮（含思考 Token 与归属子任务）
        sess.emit("llm", run_id="run-a", turn=1, model="m1", prompt_tokens=1000, completion_tokens=200, total_tokens=1500, prompt_cache_hit_tokens=300)
        sess.emit("llm", run_id="run-a", turn=2, model="m1", prompt_tokens=800, completion_tokens=100, total_tokens=900)
        child_id = "child-run-a"
        child_dir = sdir.parent / child_id
        child_dir.mkdir(parents=True, exist_ok=True)
        (child_dir / "events.jsonl").write_text(
            json.dumps({"act": "llm", "run_id": "cr1", "model": "m1", "prompt_tokens": 400, "completion_tokens": 100, "total_tokens": 600}) + "\n",
            encoding="utf-8",
        )
        sub_dir = W.home() / "subtasks" / self.t["id"]
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / "st1.json").write_text(
            json.dumps({"id": "st1", "parentId": self.t["id"], "parentRunId": "run-a", "childId": child_id, "childRunId": "cr1", "state": "completed", "goal": "调研"}),
            encoding="utf-8",
        )

        # 通过 _publish_run_end 落盘 end 事件，验证 runUsage 自动附着且含子任务汇总
        _publish_run_end(
            sess,
            {"status": "success", "turns": 2, "why": "", "final": "done", "verify": None},
            run_id="run-a", task="t1", messages=[], actions=[], execution_core=None,
            record=lambda *a, **k: None, model_name="m1", usage_start_offset=0,
        )
        # 再写第二轮，验证 start_offset 只统计第二轮不串第一轮
        offset_b = (sdir / "events.jsonl").stat().st_size
        sess.emit("llm", run_id="run-b", turn=1, model="m1", prompt_tokens=500, completion_tokens=50, total_tokens=550)
        _publish_run_end(
            sess,
            {"status": "success", "turns": 1, "why": "", "final": "ok", "verify": None},
            run_id="run-b", task="t2", messages=[], actions=[], execution_core=None,
            record=lambda *a, **k: None, model_name="m1", usage_start_offset=offset_b,
        )

        ends = [ev for ev in sess.events() if ev.get("act") == "end"]
        end_a = next(ev for ev in ends if ev.get("run_id") == "run-a")
        end_b = next(ev for ev in ends if ev.get("run_id") == "run-b")
        ua = end_a["runUsage"]
        self.assertEqual(ua["calls"], 2)
        self.assertEqual(ua["promptTokens"], 1800)
        self.assertEqual(ua["completionTokens"], 300)
        self.assertEqual(ua["reasoningTokens"], 300)
        self.assertEqual(ua["cacheHitTokens"], 300)
        self.assertEqual(ua["totalTokens"], 2400)
        self.assertEqual(ua["subtaskCount"], 1)
        self.assertEqual(ua["subtaskTokens"], 600)
        self.assertEqual(ua["subtaskReasoningTokens"], 100)
        self.assertEqual(ua["grandTotalTokens"], 3000)

        ub = end_b["runUsage"]
        self.assertEqual(ub["calls"], 1)
        self.assertEqual(ub["totalTokens"], 550)
        self.assertEqual(ub["subtaskTokens"], 0)
        self.assertEqual(ub["grandTotalTokens"], 550)

        # HTTP /usage 包含 byRun，模型工具默认调用保持精简不含 byRun
        lean = cost.conversation_breakdown(self.t["id"], sdir)
        self.assertNotIn("byRun", lean)
        status, body = self.call("GET", f"/{self.t['id']}/usage")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["byRun"]["run-a"]["grandTotalTokens"], 3000)
        self.assertEqual(body["byRun"]["run-b"]["grandTotalTokens"], 550)

    def test_code_operations_normalizes_legacy_shell_rows_to_protocol_schema(self):
        from loop import code_service as C

        self.setup_code(permission_mode="full")
        C.reserve_check(
            self.t["id"],
            {
                "id": "legacy-shell-op-1",
                "operation": "shell",
                "source": {
                    "runId": "r-shell",
                    "actionId": "a-shell",
                    "sessionId": self.t["id"],
                    "tool": "run_project_shell",
                    "role": "executor",
                    "logicalTaskId": "task-shell-1",
                },
                "resourceId": self.r["id"],
                "workspaceId": "ws-legacy",
                "started": 1700000000.0,
                "state": "completed",
                "result": {"ok": True, "exitCode": 0, "output": "ok\n"},
            },
        )
        status, body = self.call("GET", f"/{self.t['id']}/code-operations")
        self.assertEqual(status, 200, body)
        op = next(row for row in body["operations"] if row["id"] == "legacy-shell-op-1")
        self.assertIn("beforeRevision", op)
        self.assertIsNone(op["beforeRevision"])
        self.assertEqual(op["source"]["actor"], "agent")
        self.assertEqual(op["source"]["taskId"], "task-shell-1")
        self.assertEqual(op["source"]["threadId"], self.t["id"])
        self.assertEqual(op["source"]["actionId"], "a-shell")
        self.assertEqual(op["source"]["runId"], "r-shell")


if __name__ == "__main__":
    unittest.main(verbosity=2)
