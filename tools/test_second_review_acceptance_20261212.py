"""2026-12-12 二次复核第二批全部可复现项（B13/G1, B5, B9/B10, B2, B6, B7, B14, G3, B1 补充对照）的真实入口验收测试。"""
from http.server import BaseHTTPRequestHandler, HTTPServer
import ast
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import uuid

from loop import (
    check_sessions,
    code_service as C,
    context_inspection as CI,
    context_manager as CM,
    control as CTRL,
    memory_learning as ML,
    memory_service as M,
    permissions as P,
    policy as POLICY,
    project_delivery as PD,
    projects as PROJ,
    review_notes as RN,
    task_input as TI,
    workbench as W,
)
from loop.task_selection import TaskSelection
from loop.context_inspection import active_request
from loop.filelock import atomic_json
from loop.native_entry import NativeEntry
from loop.provider import Interrupted, MockProvider, Msg, OpenAICompatProvider, ProviderError, StreamAcc
from loop.session import Session
from loop.tools import default_registry, reset_call, set_call
from tools import test_agent_code
from tools.test_conversations import ConversationFixture


def _load_cli_module(rel_path: str, name: str):
    spec = importlib.util.spec_from_file_location(
        name,
        str(Path(__file__).resolve().parents[1] / rel_path),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_delivery_harness():
    class _Harness(ConversationFixture, unittest.TestCase):
        setup_code = test_agent_code.AgentCodeTests.setup_code
        grant = test_agent_code.AgentCodeTests.grant

        def runTest(self):
            pass

    return _Harness()


class SecondReviewAcceptance20261212Tests(unittest.TestCase):
    # ── 优先路径 2：B13/G1 · 真实 NativeEntry 沙箱草稿续写三场景 ─────────
    def test_b13_g01_native_entry_staged_continuation_three_scenarios(self):
        from loop import project_task_view, project_transaction

        example = (
            "示例！ 保留空格和表格。  \n"
            "| Item | Result |\n| --- | --- |\n| Calculation | Same bytes |\n\n"
            "```python\ndef add(a, b):\n    print('已写回项目目录。')\n\n\n    return a + b\n```\n\n"
        )
        part1 = (
            "PART1: The parser can read mixed inputs cleanly. "
            + "MIDDLE_SUBSTANCE_MARKER_A: 详细列出语法树边界与异常恢复步骤。" * 3
            + "MIDDLE_SUBSTANCE_MARKER_B: 确认兼容旧版输入格式。"
            + "\n\n" + example
        )
        self.assertGreaterEqual(len(part1), 150)

        def run_scenario(max_turns: int, second_finish: str, *, closing_reply: str | None = None):
            case = _make_delivery_harness()
            case.setUp()
            try:
                folder = case.setup_code(permission_mode="full")
                P.change_preset(
                    dict(sandboxDraft=True, expectedRevision=P.profile(case.session.dir.name)["revision"]),
                    case.session.dir.name,
                )
                W.safe_git(case.ws, ["switch", "-C", "master"])
                case.session.task_input = dict(id="delivery", revision=1, kind="new")
                entry = NativeEntry(case.session, case.execution_root, lambda: False)
                case.addCleanup(entry.close)
                reg = default_registry(case.execution_root)
                entry.prepare(reg, "", "", case.session.task_input, None, "Create new.txt then explain.", [], None)
                provider = MockProvider([
                    dict(tool="write_project_file", args=dict(
                        resource_id=case.r["id"], relative_path="new.txt", text="candidate-body", create=True,
                    )),
                    dict(text=part1, finish_reason="length"),
                    dict(text="REST_TAIL_MARKER. All checks match the reviewed revision.", finish_reason=second_finish),
                    dict(text=closing_reply or "Just a short summary chosen by the closing model."),
                ])
                with patch.dict(os.environ, HARNESS_L0_COMPLETION_REVIEW="0"):
                    result = entry.run(
                        "Create new.txt then explain.", provider, reg, lambda: dict(ok=True),
                        session=case.session, max_turns=max_turns,
                    )
                    entry.settle(result)
                events = list(case.session.events())
                reopened = Session(case.session.dir).load()
                target = folder / "new.txt"
                disk_sha = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
                rows = reopened.get("projectWriteback") or []
                self.assertEqual(reopened["final"], result["final"])
                self.assertEqual([e["text"] for e in events if e["act"] == "say" and e.get("roleSummary")],
                                 [result["final"]])
                self.assertEqual([e["results"] for e in events if e["act"] == "project_writeback"], [rows])
                self.assertIn(example.rstrip("\n"), result["final"])
                ast.parse(result["final"].split("```python\n", 1)[1].split("\n```", 1)[0])
                if rows and rows[0]["state"] == "retained":
                    view = project_transaction.View.load(project_task_view.store(), rows[0]["draftId"])
                    self.assertEqual(view.read("new.txt", 0, 2048), b"candidate-body")
                return {
                    "calls": provider.i,
                    "status": result["status"],
                    "continued": sum(e.get("act") == "model_output_continued" for e in events),
                    "final": result["final"],
                    "reopened_final": reopened.get("final", ""),
                    "rows": rows,
                    "file_exists": target.is_file(),
                    "disk_sha": disk_sha,
                }
            finally:
                case.doCleanups()

        expected_sha = hashlib.sha256(b"candidate-body").hexdigest()

        # 场景 1：续写成功且刚好用尽本轮调用额度（max_turns=3）
        s1 = run_scenario(3, "stop")
        self.assertEqual(s1["status"], "success")
        self.assertEqual(s1["calls"], 3)
        self.assertEqual(s1["continued"], 1)
        self.assertTrue(s1["file_exists"])
        self.assertEqual(s1["disk_sha"], expected_sha)
        self.assertEqual([r["state"] for r in s1["rows"]], ["published"])
        for text in (s1["final"], s1["reopened_final"]):
            self.assertEqual(text.count("PART1:"), 1, text)
            self.assertEqual(text.count("REST_TAIL_MARKER."), 1, text)
            self.assertIn("已写回项目", text)

        # 场景 2：续写再次触顶（finish_reason='length'）
        s2 = run_scenario(3, "length")
        self.assertEqual(s2["status"], "budget")
        self.assertEqual(s2["calls"], 3)
        self.assertEqual(s2["continued"], 1)
        self.assertFalse(s2["file_exists"], "再触顶时原件绝不能写回")
        self.assertEqual([r["state"] for r in s2["rows"]], ["retained"])
        self.assertTrue(s2["rows"][0].get("draftId"), "草稿 ID 必须保留以便打开")
        for text in (s2["final"], s2["reopened_final"]):
            self.assertEqual(text.count("PART1:"), 1, text)
            self.assertEqual(text.count("REST_TAIL_MARKER."), 1, text)
            self.assertIn("未写回项目", text)

        # 场景 3：仍有调用额度可请求收尾（max_turns=4），收尾模型试图替换成一句摘要时仍必须保住续写全文
        s3 = run_scenario(4, "stop")
        self.assertEqual(s3["status"], "success")
        self.assertEqual(s3["calls"], 4)
        self.assertEqual(s3["continued"], 1)
        self.assertTrue(s3["file_exists"])
        self.assertEqual(s3["disk_sha"], expected_sha)
        self.assertEqual([r["state"] for r in s3["rows"]], ["published"])
        for text in (s3["final"], s3["reopened_final"]):
            self.assertEqual(text.count("PART1:"), 1, text)
            self.assertEqual(text.count("REST_TAIL_MARKER."), 1, text)
            self.assertIn("MIDDLE_SUBSTANCE_MARKER_A", text)
            self.assertIn("MIDDLE_SUBSTANCE_MARKER_B", text)
            self.assertIn("已写回项目", text)
            self.assertNotIn("Just a short summary chosen by the closing model.", text)

        # 场景 4（三次复核新增）：收尾模型只复述开头 32 字 + " ... " + 结尾 20 字、删掉中段时，仍必须完整保住首/中/尾实质正文
        full_continued = part1 + "REST_TAIL_MARKER. All checks match the reviewed revision."
        clipped_summary = full_continued[:32] + " ... " + full_continued[-20:]
        s4 = run_scenario(4, "stop", closing_reply=clipped_summary)
        self.assertEqual(s4["status"], "success")
        self.assertEqual(s4["calls"], 4)
        self.assertEqual(s4["continued"], 1)
        self.assertTrue(s4["file_exists"])
        self.assertEqual(s4["disk_sha"], expected_sha)
        self.assertEqual([r["state"] for r in s4["rows"]], ["published"])
        for text in (s4["final"], s4["reopened_final"]):
            self.assertEqual(text.count("PART1:"), 1, text)
            self.assertIn("MIDDLE_SUBSTANCE_MARKER_A", text)
            self.assertIn("MIDDLE_SUBSTANCE_MARKER_B", text)
            self.assertEqual(text.count("REST_TAIL_MARKER."), 1, text)
            self.assertNotIn(" ... ", text)
            self.assertIn("已写回项目", text)

    # ── 优先路径 3：B5 · 256 份检查点候选校验通过后、指针提交前退出/失败 ──
    def test_b05_checkpoint_abort_after_verified_candidate_keeps_list_healthy_and_rotates(self):
        def make_valid_cp(ident: str, idx: int) -> dict:
            orig = {"model": "m-test", "messages": [{"role": "user", "content": f"orig-{idx}"}]}
            cand = {"model": "m-test", "messages": [{"role": "user", "content": f"cand-{idx}"}]}
            rec = {
                "id": ident,
                "runId": f"{idx:032x}",
                "role": "executor",
                "at": 1700000000 + idx,
                "original": orig,
                "candidate": cand,
                "sourceVersion": CM.fingerprint(orig),
                "candidateVersion": CM.fingerprint(cand),
                "before": {"estimatedTotal": 500},
                "after": {"estimatedTotal": 200},
                "handoff": {"strategy": "tool-archive", "historicalActions": [], "userMessages": [0]},
            }
            rec["recordVersion"] = CM.fingerprint(rec)
            return rec

        def seed_256(cp_dir: Path):
            cp_dir.mkdir(parents=True, exist_ok=True)
            for i in range(256):
                ident = f"{i:032x}"
                p = cp_dir / f"cp-{ident}.json"
                atomic_json(p, make_valid_cp(ident, i))
                os.utime(p, (1700000000 + i, 1700000000 + i))
            active_id = f"{255:032x}"
            active_ptr = cp_dir / f"p-{'b' * 24}-latest.json"
            atomic_json(active_ptr, {"id": active_id, "runId": "a" * 32, "role": "executor"})
            return active_ptr, active_ptr.read_bytes(), active_id

        big_body = CM.RequestBody({
            "model": "m-test",
            "max_tokens": 100,
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "goal"},
                {"role": "assistant", "content": "c1", "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}
                ]},
                {"role": "tool", "tool_call_id": "c1", "content": "x" * 4000},
                {"role": "assistant", "content": "c2", "tool_calls": [
                    {"id": "c2", "type": "function", "function": {"name": "read", "arguments": "{}"}}
                ]},
                {"role": "tool", "tool_call_id": "c2", "content": "y" * 200},
                {"role": "user", "content": "continue"},
            ],
        }, {})
        evidence = {"kind": "api_context_limit", "inputTokens": 2300, "limit": 600}

        case = _make_delivery_harness()
        case.setUp()
        try:
            case.setup_code(permission_mode="full")
            d = case.session.dir
            sess = case.session
            sess.run_id = "a" * 32
            sess.context_compaction_enabled = True
            prov = OpenAICompatProvider(base_url="http://127.0.0.1:9/v1", api_key="k", model="m-test", max_tokens=100)
            CM.bind_capacity(sess, prov, 600)
            cp_dir = d / "context-checkpoints"
            active_ptr, active_bytes, active_id = seed_256(cp_dir)

            token = active_request.set((sess, "executor"))
            try:
                # 1. 新检查点校验通过后、指针更新前用户停止（Interrupted）
                with self.assertRaises(Interrupted):
                    CM.prepare(
                        prov, big_body, limit_evidence=evidence,
                        should_stop=lambda: len(list(cp_dir.glob("cp-*.json"))) > 256,
                    )
                self.assertEqual(len(list(cp_dir.glob("cp-*.json"))), 256)
                self.assertEqual(active_ptr.read_bytes(), active_bytes)
                http1, body1 = CI.route(case.t["id"], "GET", {}, {"checkpointOffset": ["0"]}, case.sv)
                http2, body2 = CI.route(case.t["id"], "GET", {}, {"checkpointOffset": ["20"]}, case.sv)
                self.assertEqual(http1, 200)
                self.assertEqual(http2, 200)
                self.assertEqual(body1["totalCheckpoints"], 256)
                self.assertTrue(body1["checkpointsHasMore"])
                self.assertEqual(len(body2["checkpoints"]), 20)

                # 2. 新检查点校验通过后、指针写入失败（OSError -> ContextBlocked）
                real_atomic = CM.atomic_json
                def fail_pointer(path, obj):
                    if Path(path).name.startswith("p-"):
                        raise OSError("pointer write denied")
                    return real_atomic(path, obj)
                with patch.object(CM, "atomic_json", side_effect=fail_pointer):
                    with self.assertRaises(CM.ContextBlocked):
                        CM.prepare(prov, big_body, limit_evidence=evidence)
                self.assertEqual(len(list(cp_dir.glob("cp-*.json"))), 256)
                self.assertEqual(active_ptr.read_bytes(), active_bytes)
                http_reopen, reopened_body = CI.route(case.t["id"], "GET", {}, {"checkpointOffset": ["0"]}, case.sv)
                self.assertEqual(http_reopen, 200)
                self.assertEqual(reopened_body["totalCheckpoints"], 256)
                self.assertEqual(CM.checkpoint_page(Session(d).dir, offset=0)["totalCheckpoints"], 256)
                self.assertTrue((cp_dir / f"cp-{active_id}.json").is_file())

                # 3. 随后正常压缩成功提交并按既有轮转规则淘汰最旧非活跃项
                prepared = CM.prepare(prov, big_body, limit_evidence=evidence)
                self.assertIsNotNone(prepared)
                self.assertEqual(len(list(cp_dir.glob("cp-*.json"))), 256)
                self.assertFalse((cp_dir / f"cp-{0:032x}.json").exists())
                self.assertTrue((cp_dir / f"cp-{active_id}.json").exists(), "活跃指针引用的旧检查点必须保留")
                http_final, final_body = CI.route(case.t["id"], "GET", {}, {"checkpointOffset": ["0"]}, case.sv)
                self.assertEqual(http_final, 200)
                self.assertEqual(final_body["totalCheckpoints"], 256)
            finally:
                active_request.reset(token)
        finally:
            case.doCleanups()

    # ── 优先路径 4：B9/B10 · Git 根与授权子目录项目规则及分支保护一致 ────
    def test_b09_b10_git_root_and_authorized_subdir_enforce_same_policy_and_branch_protection(self):
        case = _make_delivery_harness()
        case.setUp()
        try:
            repo_root = case.setup_code(permission_mode="ask")
            W.safe_git(case.ws, ["switch", "-C", "master"])
            sub_dir = repo_root / "packages" / "web"
            sub_dir.mkdir(parents=True)
            (sub_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            (repo_root / ".harness").mkdir(exist_ok=True)
            (repo_root / ".harness" / "policy.json").write_text(
                json.dumps({"commands": {"deny": ["python -V"]}}, ensure_ascii=False),
                encoding="utf-8",
            )
            W.safe_git(case.ws, ["add", "."])
            W.safe_git(case.ws, ["commit", "-qm", "add subdir and policy"])

            # 将授权子目录作为同一项目的独立资源授予同等读/写/执行权限
            _, sub_res = PROJ.route("POST", ["projects", case.p["id"], "resources"], {"kind": "code", "path": str(sub_dir)}, case.sv)
            PROJ.route("POST", ["projects", case.p["id"], "resources", sub_res["id"], "permission"], {
                "permission": "read", "write": True, "execute": True, "confirm": True,
            }, case.sv)
            PROJ.set_scope(case.t["id"], {"projectId": case.p["id"], "resourceIds": [case.r["id"], sub_res["id"]]}, case.sv)
            PROJ.snapshot(case.t["id"])

            def run_check(resource_id: str, argv: list[str], *, directory: str | None = None):
                ctx = dict(
                    sessionId=case.t["id"], runId="1" * 32, actionId=uuid.uuid4().hex,
                    tool="run_project_check", role="executor", nativeExecutor=True,
                    logicalTaskId="b9-b10", demandRevision=1,
                )
                tok = set_call(ctx)
                try:
                    args = dict(resource_id=resource_id, argv=argv, yield_time_ms=20000)
                    if directory is not None:
                        args["directory"] = directory
                    res = check_sessions.start(case.execution_root, ctx, args, case.session.dir)
                    if res.get("ok") is False or not res.get("operationId"):
                        return res
                    while check_sessions.pending(res):
                        res = check_sessions.query(case.execution_root, ctx, dict(
                            resource_id=resource_id, operation_id=res["operationId"], wait_ms=10000,
                        ))
                    return C.operation(case.t["id"], res["operationId"])
                finally:
                    reset_call(tok)

            # 1. 明确拒绝 python -V：根目录与授权子目录必须一致拒绝，且进程绝不启动
            with patch.object(W, "launch", side_effect=AssertionError("被拒命令不得启动进程")):
                root_denied = run_check(case.r["id"], ["python", "-V"])
                sub_denied = run_check(sub_res["id"], ["python", "-V"])
            self.assertFalse(root_denied.get("ok"))
            self.assertEqual(root_denied.get("code"), "policy_denied")
            self.assertFalse(root_denied["execution"]["executed"])
            self.assertFalse(sub_denied.get("ok"))
            self.assertEqual(sub_denied.get("code"), "policy_denied")
            self.assertFalse(sub_denied["execution"]["executed"])
            self.assertEqual(root_denied["error"], sub_denied["error"])

            # 2. 损坏的 .harness/policy.json：根目录与授权子目录在真实 run_project_check 入口均一致拒绝且不启动进程
            (repo_root / ".harness" / "policy.json").write_text("{broken json", encoding="utf-8")
            with patch.object(W, "launch", side_effect=AssertionError("规则损坏时不得启动进程")):
                root_broken = run_check(case.r["id"], ["python", "-c", "print('hi')"])
                sub_broken = run_check(sub_res["id"], ["python", "-c", "print('hi')"])
            self.assertFalse(root_broken.get("ok"))
            self.assertEqual(root_broken.get("code"), "policy_denied")
            self.assertFalse(sub_broken.get("ok"))
            self.assertEqual(sub_broken.get("code"), "policy_denied")
            self.assertEqual(root_broken["error"], sub_broken["error"])

            # 3. 恢复有效规则后，允许的安全命令在授权子目录实际运行且 cwd 确为该子目录
            (repo_root / ".harness" / "policy.json").write_text(
                json.dumps({"commands": {"deny": ["python -V"]}}, ensure_ascii=False),
                encoding="utf-8",
            )
            probe_cmd = [
                "python", "-c",
                "import os; print('CWD=' + os.getcwd()); print('APP=' + open('app.py').read().strip())",
            ]
            sub_ok = run_check(sub_res["id"], probe_cmd)
            self.assertEqual(sub_ok["result"]["execution"]["exitCode"], 0, sub_ok)
            sub_log = C.output_page(case.t["id"], sub_ok["processId"])["text"]
            self.assertIn("APP=VALUE = 1", sub_log)
            self.assertIn("CWD=", sub_log)
            # 同样从根目录资源显式指定 directory="packages/web" 时，cwd 明确落在 packages/web
            root_dir_ok = run_check(case.r["id"], probe_cmd, directory="packages/web")
            self.assertEqual(root_dir_ok["result"]["execution"]["exitCode"], 0, root_dir_ok)
            root_dir_log = C.output_page(case.t["id"], root_dir_ok["processId"])["text"]
            self.assertIn("APP=VALUE = 1", root_dir_log)
            self.assertTrue(
                any(line.startswith("CWD=") and line.replace("\\", "/").lower().endswith("/packages/web")
                    for line in root_dir_log.splitlines()),
                root_dir_log,
            )

            # 4. 受保护主分支（master）判定与直接写拒绝在根目录与授权子目录完全一致
            root_ws = W.register(str(repo_root))
            sub_ws = W.register(str(sub_dir))
            root_state = W.file_workspace_state(root_ws)
            sub_state = W.file_workspace_state(sub_ws)
            self.assertTrue(root_state["protected"])
            self.assertTrue(sub_state["protected"])
            self.assertEqual(sub_state["branch"], root_state["branch"])
            # 同一权限档（ask）下，直接写项目文件在受保护 master 的根目录和授权子目录均按同一受保护分支规则拒绝，且不落盘
            ctx_write = dict(
                sessionId=case.t["id"], runId="2" * 32, actionId=uuid.uuid4().hex,
                tool="write_project_file", role="executor", nativeExecutor=True,
                logicalTaskId="b10-write", demandRevision=1,
            )
            tok_w = set_call(ctx_write)
            try:
                root_write = C.invoke(
                    case.execution_root, "write", case.r["id"],
                    relative_path="direct_root.txt", text="blocked", create=True,
                )
                sub_write = C.invoke(
                    case.execution_root, "write", sub_res["id"],
                    relative_path="direct_sub.txt", text="blocked", create=True,
                )
                self.assertFalse(root_write["ok"])
                self.assertEqual(root_write["code"], "protected_branch")
                self.assertFalse(sub_write["ok"])
                self.assertEqual(sub_write["code"], "protected_branch")
                self.assertEqual(root_write["error"], sub_write["error"])
                self.assertFalse((repo_root / "direct_root.txt").exists())
                self.assertFalse((sub_dir / "direct_sub.txt").exists())
            finally:
                reset_call(tok_w)
        finally:
            case.doCleanups()

    # ── B2 · 短问句隔开后的通用续跑口令与显式新任务对照 ────────────────
    def test_b02_short_ping_then_generic_continuations_and_explicit_new_task(self):
        paused = {
            "run_id": "run-orig",
            "status": "paused",
            "taskInput": {"id": "task-orig", "revision": 1, "messageStart": 0, "readBindings": {"repo": "v1"}},
            "effectiveRequirements": {"taskId": "task-orig", "revision": 1,
                                      "entries": [{"kind": "goal", "text": "修复解析器并补回归"}]},
            "msgs": [
                {"role": "user", "content": "修复解析器并补回归"},
                {"role": "assistant", "content": "已排查 parser.py"},
            ],
        }
        self.assertEqual(TI.classify("还在吗", paused), "select")
        selection = TaskSelection(paused)
        ping_bound, ping_goal = selection.resolve("aside", "run-ping", "还在吗")
        self.assertNotEqual(ping_bound["id"], "task-orig")
        ping_bound["messageStart"] = TI.message_start(paused, "select")
        ping_bound["readBindings"] = {"repo": "v1"}
        after_ping = {
            "run_id": "run-ping",
            "status": "success",
            "public_reply_persisted": True,
            "final": "在的，有什么可以帮你的？",
            "taskInput": ping_bound,
            "effectiveRequirements": ping_goal,
            "dialogueTasks": selection.directory,
            "msgs": paused["msgs"] + [
                {"role": "user", "content": "还在吗"},
                {"role": "assistant", "content": "在的，有什么可以帮你的？"},
            ],
        }
        for phrase in ("接着做！", "继续刚才的任务", "继续之前的任务。", "你之前的任务没完成"):
            with self.subTest(phrase=phrase):
                self.assertEqual(TI.classify(phrase, after_ping), "select")
                bound, eff = TaskSelection(after_ping).resolve("resume:1", "run-resume", phrase)
                self.assertEqual(bound["id"], "task-orig")
                self.assertEqual(bound["resumedUnfinishedFrom"], "run-orig")
                self.assertEqual(TI.message_start(after_ping, "select"), len(after_ping["msgs"]))
                self.assertEqual(eff["taskId"], "task-orig")
                self.assertEqual(eff["entries"], paused["effectiveRequirements"]["entries"])

        phrase = "新任务：列出当前分支状态"
        self.assertEqual(TI.classify(phrase, after_ping), "select")
        fresh, eff = TaskSelection(after_ping).resolve("new", "run-new", phrase)
        self.assertEqual(fresh["id"], "run-new")
        self.assertEqual(eff["entries"], [{"kind": "goal", "text": phrase}])

    # ── B2（三次复核真链路）· 真实桌面 HTTP 发送/停止 + 真实 CLI 子进程 ──
    def test_b02_real_http_send_and_cli_resume_after_short_ping(self):
        repo_root = Path(__file__).resolve().parents[1]
        base = Path(tempfile.mkdtemp(prefix="modot-b2-e2e-"))
        self.addCleanup(shutil.rmtree, base, True)
        data_dir = base / "data"
        data_dir.mkdir()
        code_dir = base / "proj"
        code_dir.mkdir()
        (code_dir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

        # 本机替身模型：记录每次首包，第 1 轮卡住等待真实 /stop，后续轮次立即返回
        provider_requests: list[dict] = []
        turn1_hit = threading.Event()
        turn1_release = threading.Event()
        state = {"mode": "pause"}

        class StubOpenAI(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                provider_requests.append(payload)
                mode = state["mode"]
                if mode == "pause":
                    turn1_hit.set()
                    turn1_release.wait(timeout=10)
                    # 发回一个正常工具调用，让本轮在调用边界被真实 /stop 暂停（status='paused'），保留完整原任务与工具现场
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    tc_chunk = {"choices": [{"index": 0, "delta": {
                        "content": "我先检查 calc.py。",
                        "tool_calls": [{
                            "index": 0, "id": "call_b2_1", "type": "function",
                            "function": {"name": "inspect_code", "arguments": json.dumps({"relative_path": "calc.py"})},
                        }],
                    }, "finish_reason": "tool_calls"}]}
                    self.wfile.write(("data: " + json.dumps(tc_chunk, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    return
                reply_text = (
                    state["answer"]
                    if mode == "hot"
                    else f"[[task:{state['choice']}]]\n{state['answer']}"
                )
                self.send_response(200)
                if payload.get("stream"):
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    chunk = {"choices": [{"index": 0, "delta": {"content": reply_text}, "finish_reason": "stop"}]}
                    self.wfile.write(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                else:
                    body = json.dumps({
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": reply_text}, "finish_reason": "stop"}],
                    }, ensure_ascii=False).encode("utf-8")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def log_message(self, *args):
                pass

        llm_srv = HTTPServer(("127.0.0.1", 0), StubOpenAI)
        threading.Thread(target=llm_srv.serve_forever, daemon=True).start()
        self.addCleanup(llm_srv.server_close)
        self.addCleanup(llm_srv.shutdown)

        # 写入指向本机替身模型的隔离 models.json
        models_path = base / "models.json"
        models_path.write_text(json.dumps({
            "version": 1,
            "profiles": [
                {
                    "id": "p-stub",
                    "name": "stub-model",
                    "base_url": f"http://127.0.0.1:{llm_srv.server_port}/v1",
                    "api_key": "stub-key",
                    "model": "stub-model",
                    "context_window": 32000,
                    "at": "2026-12-12 01:00",
                }
            ],
            "main": "p-stub",
            "review": "",
            "plan": "",
            "vision": "",
            "atlas": "",
        }, ensure_ascii=False), encoding="utf-8")

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            srv_port = sock.getsockname()[1]

        token = "b2-test-token-" + uuid.uuid4().hex
        env = dict(
            os.environ,
            HARNESS_DATA=str(data_dir),
            HARNESS_MODELS=str(models_path),
            HARNESS_TOKEN=token,
            HARNESS_L0_COMPLETION_REVIEW="0",
            PYTHONIOENCODING="utf-8",
        )
        srv_proc = subprocess.Popen(
            [sys.executable, str(repo_root / "bin" / "server.py"), "--port", str(srv_port)],
            cwd=str(repo_root), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        def _stop_srv():
            if srv_proc.poll() is None:
                srv_proc.terminate()
                try:
                    srv_proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    srv_proc.kill()
                    srv_proc.wait(timeout=5)
            for stream in (srv_proc.stdout, srv_proc.stderr):
                if stream:
                    stream.close()
        self.addCleanup(_stop_srv)

        def api(method: str, path: str, body=None):
            url = f"http://127.0.0.1:{srv_port}{path}"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
            req = urllib.request.Request(
                url, data=data, method=method,
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Harness-Token": token,
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                raw_err = err.read().decode("utf-8", "replace")
                return err.code, (json.loads(raw_err) if raw_err.strip() else {"raw": raw_err})

        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                st, _ = api("GET", "/api/health")
                if st == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            self.fail("bin/server.py 未在规定时间内就绪")

        def wait_idle(sid: str, expected_statuses=None, previous_run=None):
            end = time.monotonic() + 25
            sess_file = data_dir / "runs" / sid / "session.json"
            last_info = None
            while time.monotonic() < end:
                st, status_body = api("GET", f"/api/sessions/{sid}/runtime")
                last_info = (st, status_body)
                if st == 200 and not status_body.get("running") and sess_file.exists():
                    saved = json.loads(sess_file.read_text(encoding="utf-8"))
                    if saved.get("status") != "running" and saved.get("run_id") != previous_run:
                        if expected_statuses is None or saved.get("status") in expected_statuses:
                            return saved
                time.sleep(0.08)
            self.fail(f"会话 {sid} 未在超时内结束运行: last={last_info}")

        def send_hot_linear(tid, previous, text, reply, *, expect_handoff: bool):
            state.update(mode="hot", answer=reply)
            before = len(provider_requests)
            status, result = api("POST", f"/api/v2/conversations/threads/{tid}/send", {"text": text})
            self.assertEqual(status, 200, result)
            saved = wait_idle(tid, {"success"}, previous_run=previous["run_id"])
            # 线性热续接：单次模型调用，完整保留前文对话与工具现场（不走额外的归属分类调用）。
            self.assertEqual(len(provider_requests) - before, 1)
            messages = provider_requests[before]["messages"]
            users = [str(m.get("content")) for m in messages if m.get("role") == "user"]
            tool_msgs = [str(m.get("content")) for m in messages if m.get("role") == "tool"]
            self.assertTrue(any(c.startswith("[goal]") and orig_goal in c for c in users), users)
            self.assertTrue(any("calc.py" in c for c in tool_msgs), tool_msgs)
            self.assertTrue(any(text in c for c in users), users)
            handoff_count = sum(1 for c in users if "中断后重开" in c)
            # interrupt.json 在首次热续接时消费归档，历史中仅出现一次，不会在后续轮次重复注入。
            self.assertEqual(handoff_count, 1, users)
            if expect_handoff:
                self.assertIn("中断后重开", users[-1], users)
            else:
                self.assertNotIn("中断后重开", users[-1], users)
            self.assertEqual(saved["taskInput"]["id"], previous["taskInput"]["id"])
            self.assertEqual(saved["taskInput"]["kind"], "amend")
            self.assertEqual(saved["taskInput"]["messageStart"], 0)
            self.assertEqual(
                [(m.get("role"), m.get("content"), m.get("tool_calls")) for m in saved["msgs"][:len(previous["msgs"])]],
                [(m.get("role"), m.get("content"), m.get("tool_calls")) for m in previous["msgs"]],
            )
            self.assertEqual(saved["final"], reply)
            self.assertEqual(saved["effectiveRequirements"]["taskId"], saved["taskInput"]["id"])
            return saved

        def send_selected(tid, previous, text, choice, reply, candidate_goals):
            state.update(mode="select", choice=choice, answer=reply)
            before = len(provider_requests)
            status, result = api("POST", f"/api/v2/conversations/threads/{tid}/send", {"text": text})
            self.assertEqual(status, 200, result)
            saved = wait_idle(tid, {"success"}, previous_run=previous["run_id"])
            # 权限撤回后降级为 scope-isolated TaskSelection：单次模型调用选任务，不泄漏已撤权工具现场。
            self.assertEqual(len(provider_requests) - before, 1)
            messages = provider_requests[before]["messages"]
            system = "\n".join(str(m.get("content")) for m in messages if m.get("role") == "system")
            users = [m["content"] for m in messages if m.get("role") == "user"]
            tool_msgs = [str(m.get("content")) for m in messages if m.get("role") == "tool"]
            self.assertIn("[[task:aside]]", system)
            self.assertEqual(tool_msgs, [], "已撤权资源的历史工具输出不能泄漏到隔离续跑")
            for goal in candidate_goals:
                self.assertIn(goal, system)
                self.assertFalse(any(c.startswith("[goal]") and goal in c for c in users))
            self.assertTrue(any(c.startswith("[model-context:recent-public-dialogue]") for c in users))
            self.assertTrue(any(text in c and not c.startswith("[model-context:") for c in users))
            self.assertEqual(saved["taskInput"]["selection"], choice)
            self.assertEqual(saved["taskInput"]["messageStart"], len(previous["msgs"]))
            self.assertEqual(
                [(m.get("role"), m.get("content"), m.get("tool_calls")) for m in saved["msgs"][:len(previous["msgs"])]],
                [(m.get("role"), m.get("content"), m.get("tool_calls")) for m in previous["msgs"]],
            )
            self.assertEqual(saved["final"], reply)
            self.assertNotIn("[[task:", json.dumps(saved["msgs"], ensure_ascii=False))
            self.assertEqual(saved["effectiveRequirements"]["taskId"], saved["taskInput"]["id"])
            return saved

        st_p, proj = api("POST", "/api/v2/projects", {"name": "B2Proj"})
        self.assertEqual(st_p, 200, proj)
        st_r, res = api("POST", f"/api/v2/projects/{proj['id']}/resources", {"kind": "code", "path": str(code_dir)})
        self.assertEqual(st_r, 200, res)
        st_perm, perm_b = api("POST", f"/api/v2/projects/{proj['id']}/resources/{res['id']}/permission", {"permission": "read", "confirm": True})
        self.assertEqual(st_perm, 200, perm_b)

        orig_goal = "请排查 calc.py 并把减法修成加法，先不要改测试"
        # 1. 权限未变动时走 v1.1.4 线性热续接（hot-linear）：完整保留原目标、工具现场与一次性中断交接。
        for phrase in (
            "接着做！",
            "继续刚才的任务",
            "继续之前的任务。",
            "新任务：列出当前分支状态",
            "新任务：分两次写一篇童话，先写第一章。",
        ):
            with self.subTest(mode="hot-linear", phrase=phrase):
                st_c, thread = api("POST", "/api/v2/conversations/threads", {"title": f"b2-{phrase}"})
                self.assertEqual(st_c, 200, thread)
                tid = thread["id"]
                st_sc, sc_body = api("POST", f"/api/v2/conversations/threads/{tid}/scope", {
                    "projectId": proj["id"], "resourceIds": [res["id"]],
                })
                self.assertEqual(st_sc, 200, sc_body)

                # 发送原任务并真实停止 -> paused
                turn1_hit.clear()
                turn1_release.clear()
                state["mode"] = "pause"
                st_1, r1 = api("POST", f"/api/v2/conversations/threads/{tid}/send", {"text": orig_goal})
                self.assertEqual(st_1, 200, r1)
                self.assertTrue(turn1_hit.wait(timeout=15), "首轮模型请求未到达")
                st_stop, r_stop = api("POST", f"/api/sessions/{tid}/stop", {})
                self.assertEqual(st_stop, 200, r_stop)
                turn1_release.set()
                after_orig = wait_idle(tid, {"paused", "stopped"})
                orig_ti = after_orig["taskInput"]
                orig_id = orig_ti["id"]
                self.assertEqual(orig_ti["messageStart"], 0)

                after_ping = send_hot_linear(tid, after_orig, "还在吗", "在的。", expect_handoff=True)
                self.assertEqual(after_ping["taskInput"]["id"], orig_id)
                after_follow = send_hot_linear(
                    tid, after_ping, phrase, "已收到并按任务继续执行。", expect_handoff=False
                )
                self.assertEqual(after_follow["taskInput"]["id"], orig_id)
                eff = after_follow["effectiveRequirements"]
                self.assertTrue(eff["entries"][0]["text"].startswith(orig_goal), eff)
                self.assertEqual(eff["entries"][-1]["text"], phrase, eff)

        # 2. 读权限被撤回（lost_reads=True）时，真实 HTTP+CLI 降级为 scope-isolated TaskSelection，防止已撤权工具现场泄漏。
        with self.subTest(mode="scope-isolated"):
            st_c, thread = api("POST", "/api/v2/conversations/threads", {"title": "b2-scope-isolated"})
            self.assertEqual(st_c, 200, thread)
            tid = thread["id"]
            st_sc, sc_body = api("POST", f"/api/v2/conversations/threads/{tid}/scope", {
                "projectId": proj["id"], "resourceIds": [res["id"]],
            })
            self.assertEqual(st_sc, 200, sc_body)

            turn1_hit.clear()
            turn1_release.clear()
            state["mode"] = "pause"
            st_1, r1 = api("POST", f"/api/v2/conversations/threads/{tid}/send", {"text": orig_goal})
            self.assertEqual(st_1, 200, r1)
            self.assertTrue(turn1_hit.wait(timeout=15), "首轮模型请求未到达")
            st_stop, r_stop = api("POST", f"/api/sessions/{tid}/stop", {})
            self.assertEqual(st_stop, 200, r_stop)
            turn1_release.set()
            after_orig = wait_idle(tid, {"paused", "stopped"})
            orig_id = after_orig["taskInput"]["id"]

            # 撤回该会话对代码资源的读作用域 -> 触发 lost_reads -> TaskSelection 隔离续跑
            st_rev, rev_body = api("POST", f"/api/v2/conversations/threads/{tid}/scope", {
                "projectId": proj["id"], "resourceIds": [],
            })
            self.assertEqual(st_rev, 200, rev_body)

            after_ping = send_selected(tid, after_orig, "还在吗", "aside", "在的。", [orig_goal])
            ping_id = after_ping["taskInput"]["id"]
            self.assertNotEqual(ping_id, orig_id)
            self.assertEqual(after_ping["dialogueTasks"]["active"], orig_id)

    # ── B6 · 零差异时真实暂存改掉再改回 + 固执收尾替身重复「已写回」 ────
    def test_b06_native_entry_zero_diff_strips_false_writeback_claim_and_keeps_explanation(self):
        code = '~~~python\ndef show():\n    print("已写回项目目录。")\n~~~'
        for label, closing_text, expected_keep in (
            ("only_false_claim", "已把 calc.py 修成相加，并写回项目目录。", None),
            ("explanation_plus_false_claim", "两次编辑互相抵消导致原文件内容未变。已把 calc.py 修成相加，并写回项目目录。", "两次编辑互相抵消导致原文件内容未变。"),
            ("negation_comma_but_false_writeback", "没有修改测试，但已写回项目目录。", "没有修改测试。"),
            ("negation_inline_but_false_writeback", "没有修改测试但已写回项目目录。", "没有修改测试。"),
            ("code_and_prose", code + "\n\n没有修改测试，但已写回项目目录。", code + "\n\n没有修改测试。"),
        ):
            with self.subTest(case=label):
                case = _make_delivery_harness()
                case.setUp()
                try:
                    folder = case.setup_code(permission_mode="full")
                    P.change_preset(
                        dict(sandboxDraft=True, expectedRevision=P.profile(case.session.dir.name)["revision"]),
                        case.session.dir.name,
                    )
                    W.safe_git(case.ws, ["switch", "-C", "master"])
                    calc = folder / "calc.py"
                    before_bytes = calc.read_bytes()
                    mid_bytes = before_bytes.replace(b"return a-b", b"return a+b")
                    self.assertNotEqual(before_bytes, mid_bytes)
                    case.session.task_input = dict(id="zero-diff", revision=1, kind="new")
                    entry = NativeEntry(case.session, case.execution_root, lambda: False)
                    case.addCleanup(entry.close)
                    reg = default_registry(case.execution_root)
                    entry.prepare(reg, "", "", case.session.task_input, None, "Check calc.py.", [], None)
                    provider = MockProvider([
                        dict(tool="edit_project_file", args=dict(
                            resource_id=case.r["id"], relative_path="calc.py",
                            old_text="return a-b", new_text="return a+b",
                            expected_revision=W.digest(before_bytes),
                        )),
                        dict(tool="edit_project_file", args=dict(
                            resource_id=case.r["id"], relative_path="calc.py",
                            old_text="return a+b", new_text="return a-b",
                            expected_revision=W.digest(mid_bytes),
                        )),
                        dict(text="已把 calc.py 修成相加，并写回项目目录。"),
                        dict(text=closing_text),
                    ])
                    with patch.dict(os.environ, HARNESS_L0_COMPLETION_REVIEW="0"):
                        result = entry.run("Check calc.py.", provider, reg, lambda: dict(ok=True), session=case.session)
                        entry.settle(result)
                    reopened = Session(case.session.dir).load()
                    self.assertEqual(calc.read_bytes(), before_bytes, "磁盘原件必须逐字节一致")
                    self.assertEqual([r["state"] for r in reopened.get("projectWriteback", [])], ["unchanged"])
                    self.assertEqual(result["final"], reopened["final"])
                    for text in (result["final"], reopened.get("final", "")):
                        self.assertIn("项目无需写回", text)
                        self.assertNotIn("已把 calc.py 修成相加", text)
                        self.assertNotIn("并写回项目目录", text)
                        if expected_keep:
                            self.assertIn(expected_keep, text)
                finally:
                    case.doCleanups()

    # ── B7 · 真实记忆冲突落盘入口：疑问/否定保持待确认，带限制选择确认 ──
    def test_b07_memory_conflict_questions_negations_and_choice_with_constraint(self):
        case = _make_delivery_harness()
        case.setUp()
        try:
            case.setup_code(permission_mode="full")
            ident = case.t["id"]
            store, _, _ = M.target(ident)
            row = store.load()
            n1 = {"id": "n-pnpm", "title": "使用 pnpm 管理依赖", "version": 1}
            n2 = {"id": "n-npm", "title": "使用 npm 管理依赖", "version": 1}
            store.change(row["revision"], "system", lambda cur: cur["conflicts"].__setitem__("c1", {
                "id": "c1",
                "conversationId": ident,
                "state": "pending",
                "nodes": [n1, n2],
            }))
            with patch("loop.memory_providers.default_active", return_value=True), \
                    patch.object(ML, "available_choices", return_value={"n-pnpm": n1, "n-npm": n2}):
                for non_choice in (
                    "为什么使用 pnpm 管理依赖呢。",
                    "使用 pnpm 管理依赖？",
                    "我没有选使用 pnpm 管理依赖。",
                    "1. 我还没决定",
                    "前者，能解释原因吗。",
                ):
                    ML.answer_pending(ident, non_choice)
                    persisted = store.load()["conflicts"]["c1"]
                    self.assertEqual(persisted["state"], "pending", f"不得被误确认: {non_choice}")
                    self.assertNotIn("selected", persisted)

                ML.answer_pending(ident, "我选第一个，先不要跑测试。")
                confirmed = store.load()["conflicts"]["c1"]
                self.assertEqual(confirmed["state"], "resolved")
                self.assertEqual(confirmed.get("selected"), "n-pnpm")
        finally:
            case.doCleanups()

    # ── B14 · 连续插话与启动竞争（控制文件在检查前/并发写入后均保留） ────
    def test_b14_two_steers_and_startup_race_both_orders_preserve_signal(self):
        run_task_mod = _load_cli_module("bin/run-task.py", "run_task_b14_test")
        server_mod = _load_cli_module("bin/server.py", "server_b14_test")
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            sess = Session(d)
            sess.run_id = "run-b14-live"

            # 顺序 1：信号在子进程初始化前已到 -> 保留且可见
            CTRL.request_stop(
                d, why="初始化前已到的插话", after_turn=True, interrupt_model=False,
                target_pid=os.getpid(), target_run_id=sess.run_id,
            )
            _, watch1 = run_task_mod._prepare_cli_stop_watch(sess, None)
            self.assertTrue(CTRL.path(d).exists())
            self.assertTrue(watch1.after_turn())
            self.assertFalse(watch1.immediate())
            CTRL.clear(d)

            # 顺序 2：子进程在检查控制文件不存在之后、释放锁之后由宿主写入指向本轮的信号 -> 绝不误删，StopWatch 可见
            d_race = Path(folder) / "race"
            d_race.mkdir()
            sess_r = Session(d_race)
            sess_r.run_id = "run-b14-race"
            host_wrote = threading.Event()
            orig_exists = CTRL.io_path

            def racing_io_path(p):
                real = orig_exists(p)
                if Path(p).name == CTRL.NAME and not host_wrote.is_set():
                    host_wrote.set()
                    # 在子进程检查存在的瞬间，另一线程并发发起 request_stop（受 control.lock 串行化保护）
                    t = threading.Thread(target=lambda: CTRL.request_stop(
                        d_race, why="启动窗口并发到达的插话", after_turn=True, interrupt_model=False,
                        target_pid=os.getpid(), target_run_id=sess_r.run_id,
                    ))
                    t.start()
                    # 稍等让宿主线程确实进入 control.lock 等待
                    time.sleep(0.05)
                    t._join_later = t
                    racing_io_path.threads.append(t)
                return real
            racing_io_path.threads = []

            with patch.object(CTRL, "io_path", side_effect=racing_io_path):
                _, watch2 = run_task_mod._prepare_cli_stop_watch(sess_r, None)
            for t in racing_io_path.threads:
                t.join(timeout=5)
            self.assertTrue(CTRL.path(d_race).exists(), "并发启动窗口内宿主写入的本轮插话信号绝不能被误删")
            self.assertTrue(watch2.after_turn())
            self.assertFalse(watch2.immediate())

            # 连续两条 Steer 派发顺序与步边界保活
            d_q = Path(folder) / "queue"
            d_q.mkdir()
            self.assertTrue(server_mod._save_pending(d_q, "interrupt", {"text": "插话一", "after_turn": True, "interrupt_model": False}, append=True))
            self.assertTrue(server_mod._save_pending(d_q, "interrupt", {"text": "插话二", "after_turn": True, "interrupt_model": False}, append=True))
            dispatched = []
            procs = iter([
                SimpleNamespace(pid=51001, poll=lambda: None),
                SimpleNamespace(pid=51002, poll=lambda: None),
            ])
            active_proc = [None]
            def fake_dispatch(_d, rec):
                dispatched.append((rec["kind"], rec["request"]["text"]))
                active_proc[0] = next(procs)
                atomic_json(_d / server_mod.PENDING_RESULT, {"ok": True, "code": 200, "out": {"ok": True}})
                return 200, {"ok": True}

            with patch.object(server_mod, "_active_proc", side_effect=lambda _d: active_proc[0]), \
                    patch.object(server_mod, "_dispatch_pending", side_effect=fake_dispatch), \
                    patch.object(server_mod.RT, "read", side_effect=[{"run_id": "r-1"}, {"run_id": "r-2"}]), \
                    patch.object(server_mod, "_queue_after"):
                server_mod._run_pending(d_q)
                ctrl_after_1 = json.loads(CTRL.path(d_q).read_text(encoding="utf-8"))
                active_proc[0] = None
                server_mod._run_pending(d_q)
            self.assertEqual(dispatched, [("interrupt", "插话一"), ("interrupt", "插话二")])
            self.assertTrue(ctrl_after_1["after_turn"])
            self.assertEqual(ctrl_after_1["target_pid"], 51001)
            self.assertEqual(ctrl_after_1["target_run_id"], "r-1")

    # G3 · 保留代码围栏内的审查标注示例，实际标注留给回执。
    def test_g03_review_notes_keep_closed_fence_example_in_stream_and_final(self):
        emitted = []
        stream = RN.PublicStream(lambda kind, text: emitted.append((kind, text)))
        example = (
            "格式参考如下。\n"
            "```xml\n"
            "<harness-review-verdict>issues</harness-review-verdict>\n"
            '<harness-review-notes>[{"text":"示例","actions":["a1"]}]</harness-review-notes>\n'
            "```\n"
            "正文继续。"
        )
        answer = example + '\n<harness-review-notes>[{"text":"实际标注","actions":["a2"]}]</harness-review-notes>'
        for i in range(0, len(answer), 6):
            stream.add("text", answer[i:i + 6])
        self.assertIn("正文继续。", "".join(t for k, t in emitted if k == "text"))
        stream.flush()
        self.assertEqual("".join(t for k, t in emitted if k == "text").rstrip(), example)
        public, notes = RN.split(answer)
        self.assertEqual(public, example)
        self.assertEqual(notes, [{"text": "实际标注", "actions": ["a2"]}])

    # ── B1 补充对照 · 首段无 ID + B 同索引带 ID 完整到达 + A 尾段后带 ID ──
    def test_b01_extra_sse_idless_head_interleaved_with_id_b_then_late_id_a(self):
        posts = []

        class InterleavedSSE(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                posts.append(1)
                chunks = [
                    # A 首段暂不带 ID
                    {"choices": [{"index": 0, "delta": {"tool_calls": [
                        {"index": 0, "type": "function", "function": {"name": "tool_A", "arguments": '{"a":'}}
                    ]}}]},
                    # B 同索引带 ID 完整到达
                    {"choices": [{"index": 0, "delta": {"tool_calls": [
                        {"index": 0, "id": "id-B", "type": "function", "function": {"name": "tool_B", "arguments": '{"b":2}'}}
                    ]}}]},
                    # A 尾段再带自己的 ID
                    {"choices": [{"index": 0, "delta": {"tool_calls": [
                        {"index": 0, "id": "id-A", "function": {"arguments": '1}'}}
                    ]}, "finish_reason": "tool_calls"}]},
                ]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for c in chunks:
                    self.wfile.write(("data: " + json.dumps(c) + "\n\n").encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), InterleavedSSE)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        prov = OpenAICompatProvider(
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
            api_key="test-key",
            model="gemini-compat-test",
        )
        reply = prov.chat_stream([Msg("user", "交错并行调用")], [])
        self.assertEqual(len(posts), 1)
        self.assertEqual(
            [(c["id"], c["name"], c["args"]) for c in reply.tool_calls],
            [("id-A", "tool_A", {"a": 1}), ("id-B", "tool_B", {"b": 2})],
        )

        # 对照 2：A 带 ID 未闭合 + B 同索引带 ID 完整到达 + A 尾段无 ID 续传
        acc_tail = StreamAcc()
        for pkt in (
            {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "id-A", "function": {"name": "A", "arguments": '{"a":"tex'}}]}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "id-B", "function": {"name": "B", "arguments": '{"b":2}'}}]}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": ' '}}]}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": 't"}'}}]}, "finish_reason": "tool_calls"}]},
        ):
            acc_tail.feed(pkt)
        self.assertEqual(
            [(c["id"], c["name"], c["args"]) for c in acc_tail.reply().tool_calls],
            [("id-A", "A", {"a": "tex t"}), ("id-B", "B", {"b": 2})],
        )

        # 对照 3：多个同索引未闭合片段且缺唯一 ID -> 真正不可区分，必须报明确的 ProviderError
        acc_ambig = StreamAcc()
        acc_ambig.feed({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "id-A", "function": {"name": "A", "arguments": '{"a":'}}]}}]})
        acc_ambig.feed({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "id-B", "function": {"name": "B", "arguments": '{"b":'}}]}}]})
        acc_ambig.feed({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "id-C", "function": {"name": "C", "arguments": '{"c":1}'}}]}}]})
        with self.assertRaises(ProviderError) as ambig_err:
            acc_ambig.feed({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '2}'}}]}}]})
        self.assertEqual(ambig_err.exception.kind, "incomplete_stream")

        # 不可区分的损坏片段必须明确带 _bad_args 解析错误，绝不静默变成 {}
        acc = StreamAcc()
        acc.feed({"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "function": {"name": "ambiguous", "arguments": '{"x":'}}
        ]}}]})
        acc.feed({"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": '{"y":'}}
        ]}, "finish_reason": "tool_calls"}]})
        bad_reply = acc.reply()
        self.assertTrue(bad_reply.tool_calls[0].get("_bad_args"))


if __name__ == "__main__":
    unittest.main()
