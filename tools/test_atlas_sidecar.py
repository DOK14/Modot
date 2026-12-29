"""Offline exercise of the Atlas sidecar's independent worker and native graph."""

import json
import os
from pathlib import Path
from threading import Event, Lock
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from loop import atlas_aside, atlas_observations, atlas_sidecar as sidecar, native_atlas, native_atlas_preview as preview, projects, workbench as W
from loop.context_inspection import active_request
from loop.provider import Reply
from loop.tools import current_call
from tools import test_agent_code as fixtures
from tools.test_conversations import ConversationFixture

from atlas_core.annotations import AnnotationStore, StructuralIndex
from atlas_core.graph import build_graph, module_paths_map
from atlas_core.shared_projects import SharedProjects


class ScriptedProvider:
    def __init__(self, scripts):
        self.scripts = iter(scripts)
        self.calls = []

    def chat(self, messages, tools, should_stop):
        should_stop()
        self.calls.append((list(messages), list(tools)))
        self.assert_independent_context()
        choices = next(self.scripts, [])
        if isinstance(choices, Reply):
            return choices
        if callable(choices):
            choices = choices(messages, should_stop)
        return Reply("done", tool_calls=[
            {"id": f"atlas-{len(self.calls)}-{index}", "name": name, "args": args}
            for index, (name, args) in enumerate(choices)
        ])

    @staticmethod
    def assert_independent_context():
        if active_request.get() or current_call():
            raise AssertionError("Inherited a main runtime context")


_SAVE = "save_atlas_annotations"


def module_note(identifier, name):
    return {"targetType": "module", "target": identifier, "name": name, "summary": name}


def save_notes(*notes):
    return _SAVE, {"annotations": list(notes)}


def save_name(identifier, name):
    return save_notes(module_note(identifier, name))


def wire_tool(call_id, name, arguments):
    return {"choices": [{
        "finish_reason": "tool_calls",
        "message": {"role": "assistant", "content": "", "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": arguments},
        }]},
    }]}


class AtlasSidecarTests(ConversationFixture, unittest.TestCase):
    setup_code = fixtures.AgentCodeTests.setup_code
    grant = fixtures.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        self.code = self.setup_code()
        (self.code / "check.py").write_text(
            "from calc import add\n\ndef check():\n    return add(1, 2)\n", encoding="utf-8")
        for folder in ("api", "service", "storage"):
            (self.code / folder).mkdir()
            (self.code / folder / "entry.py").write_text(
                f"def {folder}_entry():\n    return 1\n", encoding="utf-8")
        self.auth = native_atlas.authority(self.t["id"], self.r["id"], projects.scope(self.t["id"])["revision"])
        self.cache = self.root / "atlas-shared-cache"
        self.enterContext(patch.dict(os.environ, {"MODOT_ATLAS_SHARED_CACHE": str(self.cache)}))
        self.snapshots = preview.workspace_snapshots(self.auth)
        self.domain = self._module("calc.py")
        self.annotations = AnnotationStore(self.code, self.cache)
        self.queue_publication = self.enterContext(patch.object(preview, "_queue_publication"))
        self.enterContext(patch.object(sidecar, "_SLOTS", {}))
        self.enterContext(patch.object(atlas_aside, "_discussions", {}))
        self.enterContext(patch.object(sidecar, "_DEBOUNCE", 0.025))
        self.addCleanup(self._stop)

    def _stop(self):
        sidecar.cancel(self.auth)
        worker = sidecar._SLOTS.get(sidecar._key(self.auth))
        if worker and worker.worker:
            worker.worker.join(timeout=3)

    def _wait(self, states=("ready", "error", "unavailable")):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = sidecar.status(self.auth)
            if status["state"] in states:
                return status
            time.sleep(0.01)
        self.fail(f"Worker did not finish: {sidecar.status(self.auth)}")

    def _module(self, path):
        return next(identifier for identifier, paths in module_paths_map(self.snapshots[1]).items()
                    if path in paths)

    def _module_note(self, identifier=None):
        return self.annotations.load()["modules"][identifier or self.domain]

    def _schedule(self, mock, **options):
        self.enterContext(patch.object(sidecar, "_provider", return_value=mock))
        queued = sidecar.maybe_schedule(self.auth, snapshots=self.snapshots, **options)
        self.assertEqual(queued["state"], "queued")
        return self._wait()

    def _schedule_wire(self, replies, api_key, *, mode="incremental", changed_files=("calc.py",), force=False):
        responses = iter(replies)
        sent_messages, executed_tools = [], []
        execute_tool = sidecar.Tool.__call__

        def once(_provider, request, should_stop):
            should_stop()
            sent_messages.append(json.loads(request.data)["messages"])
            return next(responses)

        def execute(tool, args):
            executed_tools.append((tool.name, args))
            return execute_tool(tool, args)

        route = {"base_url": "https://atlas-wire.invalid/v1", "model": "atlas-wire", "api_key": api_key}
        with (patch.object(sidecar.models, "resolve", return_value=route),
              patch.object(sidecar._SidecarProvider, "_read_creds", return_value={}),
              patch.dict(os.environ, {"HARNESS_ATLAS_CTX": "0", "HARNESS_ATLAS_REASONING": "none"}),
              patch.object(sidecar._SidecarProvider, "_once", once),
              patch.object(sidecar.Tool, "__call__", execute)):
            sidecar.maybe_schedule(self.auth, snapshots=self.snapshots, mode=mode,
                                   changed_files=changed_files if mode == "incremental" else (), force=force)
            state = self._wait()
        return state, sent_messages, executed_tools

    def test_cold_start_reuses_complete_shared_annotations_without_a_request(self):
        snapshot = self.snapshots[1]
        modules = module_paths_map(snapshot)
        shared_writer = AnnotationStore(self.code, self.cache)
        shared_writer.apply([module_note(identifier, "已由另一个宿主完成") for identifier in modules],
                            live_files=snapshot.files, live_modules=modules,
                            structural_fp_fn=StructuralIndex(snapshot).fingerprint)
        mock = ScriptedProvider([])
        state = self._schedule(mock)
        self.assertEqual(state["state"], "ready", state)
        self.assertEqual(state["message"], "已有这版源码的白话解读")
        self.assertFalse(mock.calls)
        self.queue_publication.assert_not_called()

    def test_publishes_verified_graph_without_touching_main_session(self):
        session_dir = Path(self.session.dir)
        session_dir.mkdir(parents=True, exist_ok=True)
        sentinel = session_dir / "events.jsonl"
        sentinel.write_bytes(b"")
        messages = list(self.session.load().get("messages", []))
        paths = [session_dir / "context-requests", session_dir / "model-responses"]
        self.queue_publication.side_effect = preview._make_view
        mock = ScriptedProvider([
            [("read_file", {"path": "calc.py"}), ("read_file", {"path": "check.py"})],
            [save_notes(module_note(self.domain, "业务计算"),
                        {"targetType": "file", "target": "calc.py", "summary": "这里执行加法"},
                        {"targetType": "symbol", "target": "calc.py#add", "summary": "将两个数相加"},
                        {"targetType": "relation", "target": "check.py->calc.py", "summary": "检查会调用加法"})],
        ])
        state = self._schedule(mock)
        self.assertEqual(state["state"], "ready", state)
        self.assertEqual(state["revision"], self.snapshots[1].revision)
        self.assertEqual(self._module_note()["name"], "业务计算")
        self.assertEqual(self.annotations.load()["relations"]["check.py->calc.py"]["summary"], "检查会调用加法")
        shared = SharedProjects().read(SharedProjects.project_id(self.code))["graph"]
        card = next(item for item in shared["overview"]["files"] if item["path"] == "calc.py")
        symbol = next(item for item in shared["symbols"]["nodes"] if item["id"] == "calc.py#add")
        self.assertEqual((card["summary"], card["annotationSource"]), ("这里执行加法", "ai"))
        self.assertEqual((symbol["summary"], symbol["annotationSource"]), ("将两个数相加", "ai"))
        self.assertEqual(sentinel.read_bytes(), b"")
        self.assertEqual(self.session.load().get("messages", []), messages)
        self.assertFalse(any(path.exists() for path in paths))
        self.assertFalse(atlas_observations._path(self.auth).exists())

    def test_process_exit_dispatches_one_incremental_job_while_pending(self):
        from bin import server

        conversation = self.auth["conversationId"]
        process = SimpleNamespace(pid=4312, poll=lambda: 0)
        job = conversation, process.pid
        entered = Event()
        release = Event()

        def dispatch(directory, run_id):
            self.assertEqual((directory.name, run_id), (conversation, "run-written"))
            entered.set()
            if release.wait(5):
                sidecar.maybe_schedule(self.auth, mode="incremental", snapshots=self.snapshots)

        self.enterContext(patch.object(server, "_ATLAS_WRITEBACK_JOBS", set()))
        self.enterContext(patch.object(server.RT, "read", return_value={
            "pid": process.pid, "phase": "finished", "run_id": "run-written",
        }))
        trigger = self.enterContext(patch.object(native_atlas, "sidecar_after_writeback", side_effect=dispatch))
        self.enterContext(patch.object(sidecar, "_generate", return_value=("ready", self.snapshots[1].revision, None)))
        try:
            server._schedule_atlas_writeback(Path(self.session.dir), process)
            self.assertTrue(entered.wait(5))
            self.assertIn(job, server._ATLAS_WRITEBACK_JOBS)
            server._schedule_atlas_writeback(Path(self.session.dir), process)
            trigger.assert_called_once()
        finally:
            release.set()
        published = self._wait()
        self.assertEqual((published["state"], published["mode"], published["generation"]), ("ready", "incremental", 1))
        self.assertNotIn(job, server._ATLAS_WRITEBACK_JOBS)


    def test_registry_rejects_escape_secrets_write_shell_and_unproven_output(self):
        mock = ScriptedProvider([
            [("read_file", {"path": "../secret.py"}), ("read_file", {"path": ".env"}),
             ("run_project_shell", {"command": "unexpected"}), ("write_file", {"path": "calc.py"}),
             save_name(self.domain, "没有读源码")],
            [("read_file", {"path": "calc.py"}), ("read_file", {"path": "check.py"}),
             save_notes({"targetType": "relation", "target": "calc.py->check.py", "summary": "不存在的反向依赖"})],
        ])
        original = (self.code / "calc.py").read_bytes()
        self.assertEqual(self._schedule(mock)["state"], "error")
        self.assertEqual((self.code / "calc.py").read_bytes(), original)
        self.assertFalse(self.annotations.path.exists())
        tools = {row["name"] for row in mock.calls[0][1]}
        self.assertEqual(tools, {"read_file", "list_dir", "code_outline", "code_search", _SAVE})
        results = [json.loads(message.content) for message in mock.calls[-1][0] if message.role == "tool"]
        self.assertTrue(all(not row.get("ok") and "error" in row for row in results[:5]))
        self.assertIn("error", results[-1])

    def test_rejects_revocation_before_publishing_staged_annotation(self):
        def revoke(messages, should_stop):
            self.grant(permission="none")
            return []

        mock = ScriptedProvider([[("read_file", {"path": "calc.py"})],
                                 [save_name(self.domain, "权限变化")], revoke])
        self.assertEqual(self._schedule(mock)["state"], "error")
        self.assertFalse(self.annotations.path.exists())

    def test_rejects_drift_after_an_authorized_read(self):
        def edit(messages, should_stop):
            (self.code / "calc.py").write_text("def add(a,b):\n    return b\n", encoding="utf-8")
            return []

        mock = ScriptedProvider([[("read_file", {"path": "calc.py"})],
                                 [save_name(self.domain, "已过时")], edit])
        self.assertEqual(self._schedule(mock)["state"], "error")
        self.assertFalse(self.annotations.path.exists())

    def _load_working_graph(self):
        view = preview._make_view(self.auth)
        preview._remember(preview._view_key(self.auth), view)
        return view

    def _ask(self, view, question):
        url = f"/api/v2/conversations/threads/{self.t['id']}/atlas-preview/sidecar"
        params = dict(resourceId=self.r["id"], scopeRevision=self.auth["scopeRevision"])
        status, body = W.handle("POST", url, {}, dict(params, action="ask", question=question,
                                                     path="calc.py", revision=view.revision), self.sv)
        self.assertEqual(status, 200, body)
        query = {k: [v] for k, v in dict(params, details="1").items()}
        deadline = time.monotonic() + 5
        while body["details"]["questions"][-1]["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.01)
            status, body = W.handle("GET", url, query, {}, self.sv)
            self.assertEqual(status, 200, body)
        row = body["details"]["questions"][-1]
        self.assertNotEqual(row["state"], "running")
        return row

    def test_file_discussion_uses_selected_source_and_current_summary_across_graph_reload(self):
        summary = "计算入口的白话"
        note = dict(targetType="file", target="calc.py", summary=summary)
        saved = self._schedule(ScriptedProvider([[("read_file", {"path": "calc.py"})], [save_notes(note)], []]))
        self.assertEqual(saved["state"], "ready", saved)
        first = self._load_working_graph()
        provider = ScriptedProvider([[("read_file", {"path": "check.py"})], [], [], []])
        with patch.object(sidecar, "_provider", return_value=provider):
            answer = self._ask(first, "它的入口是什么？")
            self.assertEqual(answer["answer"], "done", answer)
            self.assertNotIn(_SAVE, {schema["name"] for schema in provider.calls[0][1]})
            self.assertIn(summary, provider.calls[0][0][-1].content)
            self.assertIn("return add(1, 2)", provider.calls[1][0][-1].content)
            refreshed = self._load_working_graph()
            self.assertNotEqual(first.revision, refreshed.revision)
            self.assertEqual(self._ask(refreshed, "继续说明")["state"], "ready")
            self.assertIn("它的入口是什么？", [msg.content for msg in provider.calls[2][0]])
            self.assertFalse(sidecar.status(self.auth, details=True)["details"]["questions"][0]["fileChanged"])
            (self.code / "calc.py").write_text("def newer(): return 123\n", encoding="utf-8")
            current = self._load_working_graph()
            self.assertEqual(self._ask(current, "现在呢？")["state"], "ready")
            questions = sidecar.status(self.auth, details=True)["details"]["questions"]
            self.assertEqual([q["fileChanged"] for q in questions], [True, True, False])
            self.assertEqual([m.role for m in provider.calls[3][0]], ["system", "user"])
            self.assertIn("def newer()", provider.calls[3][0][-1].content)
        self.assertNotIn("details", sidecar.status(self.auth))

    def test_question_not_sent_if_the_selected_file_or_graph_changed(self):
        view = self._load_working_graph()
        with patch.object(sidecar, "_provider") as connect:
            (self.code / "calc.py").write_text("def other(): return 42\n", encoding="utf-8")
            row = self._ask(view, "这是哪个版本？")
            self.assertEqual(row["state"], "error")
            self.assertIn("刷新图谱", row["message"])
            self._load_working_graph()
            with self.assertRaises(W.Problem) as problem:
                atlas_aside.ask(self.auth, "calc.py", "再看一次", view.revision)
            self.assertEqual(problem.exception.status, 409)
            connect.assert_not_called()

    def test_source_tools_redact_and_retain_precise_navigation(self):
        secret = "sanityCheckValue805396"
        (self.code / "sample.py").write_text(
            f'API_KEY = "{secret}"\n\ndef sample():\n    return 1\n' + "# marker\n" * 18,
            encoding="utf-8",
        )
        self.snapshots = preview.workspace_snapshots(self.auth)
        reader = sidecar._SourceReader(self.auth, self.snapshots[1], lambda: None)
        page = reader.read_file("sample.py")
        self.assertNotIn(secret, page["lines"][0])
        self.assertIn("凭据已遮", page["lines"][0])
        outline = reader.code_outline("sample.py")["symbols"]
        self.assertTrue(any(row.get("startLine") == 3 and row.get("endLine") == 4 for row in outline))
        self.assertEqual(reader.code_search(secret, "sample.py")["matches"], [])
        first = reader.code_search("marker", "sample.py")
        second = reader.code_search("marker", "sample.py", first["nextOffset"], first["nextLine"])
        self.assertEqual([row["line"] for row in first["matches"] + second["matches"]], list(range(5, 23)))
        self.assertEqual(reader.read_fingerprints, {"sample.py": self.snapshots[1].files["sample.py"]})

    def test_latest_request_is_single_flight_and_prevents_the_old_commit(self):
        parked = Event()
        lock = Lock()
        creations = []
        def park(messages, should_stop):
            parked.set()
            while True:
                should_stop()
                time.sleep(0.005)
        old = ScriptedProvider([[("read_file", {"path": "calc.py"})],
                                [save_name(self.domain, "旧请求")], park])
        new = ScriptedProvider([[("read_file", {"path": "calc.py"})],
                                [save_name(self.domain, "新请求")]])
        def create(guard):
            with lock:
                creations.append(guard)
                return old if len(creations) == 1 else new

        self.enterContext(patch.object(sidecar, "_provider", side_effect=create))
        sidecar.maybe_schedule(self.auth, snapshots=self.snapshots)
        self.assertTrue(parked.wait(3))
        self.assertEqual(sidecar.maybe_schedule(self.auth, snapshots=self.snapshots)["generation"], 1)
        self.assertEqual(sidecar.maybe_schedule(self.auth, snapshots=self.snapshots, force=True)["generation"], 2)
        self.assertEqual(self._wait()["state"], "ready")
        self.assertEqual(len(creations), 2)
        self.assertEqual(self._module_note()["summary"], "新请求")

    def test_missing_credentials_and_provider_failure_leave_static_graph_available(self):
        self.enterContext(patch.object(sidecar, "_provider", return_value=None))
        sidecar.maybe_schedule(self.auth, snapshots=self.snapshots)
        self.assertEqual(self._wait()["state"], "unavailable")
        self.assertFalse(self.annotations.path.exists())

        def fail(*args):
            raise RuntimeError("credential detail")
        with patch.object(sidecar, "_provider", side_effect=fail):
            sidecar.maybe_schedule(self.auth, snapshots=self.snapshots, force=True)
            state = self._wait()
        self.assertEqual(state["state"], "error")
        self.assertNotIn("credential", state["message"])
        self.assertFalse(self.annotations.path.exists())

    def test_cold_and_targeted_can_save_after_ten_rounds(self):
        paths = ("calc.py", "check.py", "api/entry.py", "service/entry.py", "storage/entry.py")
        reads = [[(tool, {"path": path})] for path in paths for tool in ("code_outline", "read_file")]
        for mode, target in (("cold", None), ("targeted", {"scope": "all"})):
            with self.subTest(mode=mode):
                summary = f"计算模块 {mode}"
                mock = ScriptedProvider([*reads, [save_name(self.domain, summary)], []])
                state = self._schedule(mock, mode=mode, target=target, force=True)
                self.assertEqual(state["state"], "ready", state)
                self.assertEqual(len(mock.calls), 12)
                self.assertEqual(self._module_note()["summary"], summary)
                steps = sidecar.status(self.auth, details=True)["details"]["steps"]
                self.assertTrue(any(s["kind"] == "read" and s.get("path") == "calc.py" for s in steps))
                self.assertTrue(any(s["kind"] == "save" and summary in s["text"] for s in steps))

    def test_incremental_can_save_another_batch_after_four_rounds(self):
        mock = ScriptedProvider([
            [("read_file", {"path": "calc.py"})],
            [save_name(self.domain, "业务计算")],
            [("code_outline", {"path": "calc.py"})],
            [("read_file", {"path": "check.py"})],
            [save_notes({"targetType": "file", "target": "calc.py", "summary": "执行加法"})],
            [],
        ])
        state = self._schedule(mock, mode="incremental", changed_files=("calc.py",))
        self.assertEqual(state["state"], "ready", state)
        self.assertEqual(len(mock.calls), 6)
        self.assertEqual(self._module_note()["summary"], "业务计算")
        self.assertEqual(self.annotations.load()["files"]["calc.py"]["summary"], "执行加法")

    def test_retained_count_matches_disk_after_rewriting_targets_and_replacing_groups(self):
        groups = [
            dict(id=f"{self.domain}::calculation", paths=["calc.py"], name="计算", summary="加法实现"),
            dict(id=f"{self.domain}::checks", paths=["check.py"], name="校验", summary="测试加法"),
        ]
        def group_note(rows):
            return dict(targetType="submodule", target=self.domain, submodules=rows)

        observed = []
        def finish(messages, _stop):
            observed.append(sidecar.status(self.auth)["message"])
            return []

        # Four save entries. The later module replaces the first, and the later
        # group list replaces the whole earlier list. Three explanations remain.
        mock = ScriptedProvider([
            [("read_file", {"path": "calc.py"})],
            [save_notes(module_note(self.domain, "初稿"), group_note(groups[:1]))],
            [save_notes(module_note(self.domain, "定稿"), group_note(groups))],
            finish,
        ])
        state = self._schedule(mock, force=True)
        self.assertEqual(state["state"], "ready", state)
        notes = self.annotations.load()
        self.assertEqual(self.annotations.count_entries(notes), 3)
        self.assertEqual(notes["modules"][self.domain]["summary"], "定稿")
        self.assertEqual(state["message"], "已保存 3 条白话标注")
        self.assertIn("已暂存 3 条", observed[0])
        self.assertEqual(json.loads(mock.calls[-1][0][-1].content)["saved"], 3)
        steps = sidecar.status(self.auth, details=True)["details"]["steps"]
        self.assertEqual(sum(row["kind"] == "save" for row in steps), 5)
        self.assertEqual(steps[-1]["text"], state["message"])

        # An update to one selected child carries its siblings, but should count only that child.
        changed = dict(groups[0], summary="两个数相加")
        followup = ScriptedProvider([
            [("read_file", {"path": "calc.py"})], [save_notes(group_note([changed]))], [],
        ])
        state = self._schedule(followup, mode="targeted", force=True,
                               target=dict(scope="node", layer="3d", targetId=changed["id"]))
        self.assertEqual(state["state"], "ready", state)
        self.assertEqual(state["message"], "已保存 1 条白话标注")
        steps = sidecar.status(self.auth, details=True)["details"]["steps"]
        self.assertEqual([s["text"] for s in steps if s["kind"] == "save"], ["暂存白话 · 计算 · 两个数相加"])
        notes = self.annotations.load()
        self.assertEqual(self.annotations.count_entries(notes), 3)
        self.assertCountEqual([g["summary"] for g in notes["submodules"][self.domain]], ["两个数相加", "测试加法"])

    def test_rejected_save_parameters_are_reported_in_status_and_steps(self):
        mock = ScriptedProvider([
            [("read_file", {"path": "calc.py"})],
            [(_SAVE, {"items": [module_note(self.domain, "未保存")]})],
            [],
        ])
        state = self._schedule(mock)
        self.assertEqual(state["state"], "error", state)
        self.assertIn("参数", state["message"])
        steps = sidecar.status(self.auth, details=True)["details"]["steps"]
        self.assertEqual([s["text"] for s in steps if s["kind"] == "error"], [state["message"]])
        self.assertIn("annotations", state["message"])
        self.assertFalse(self.annotations.path.exists())

    def test_plain_response_without_save_is_visible_only_in_the_side_panel(self):
        answer = Reply("这里提供加法函数。", reasoning="internal-trace")
        result = self._schedule(ScriptedProvider([[("read_file", {"path": "calc.py"})], answer]))
        self.assertEqual(result["state"], "error")
        self.assertIn("已读 1 个文件", result["message"])
        steps = sidecar.status(self.auth, details=True)["details"]["steps"]
        self.assertTrue(any("未写入图谱" in s["text"] and answer.text in s["text"] for s in steps))
        self.assertNotIn("internal-trace", str(steps))
        self.assertFalse(self.annotations.path.exists())

    def test_malformed_tool_arguments_can_be_resubmitted_then_read_until_model_finishes(self):
        api_key = "fixture%8/opaque+atlas-key"
        bad = '{"annotations":{"summary":"' + api_key + '",raw_invalid_marker'
        save, arguments = save_name(self.domain, "合法重提")
        read = {"path": "calc.py"}
        state, sent, executed = self._schedule_wire([
            wire_tool("initial-read", "read_file", json.dumps(read)),
            wire_tool("malformed-save", save, bad),
            wire_tool("corrected-save", save, json.dumps(arguments)),
            wire_tool("final-read", "read_file", json.dumps(read)),
            {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "已完成"}}]},
        ], api_key)

        self.assertEqual(state["state"], "ready", state)
        self.assertEqual(len(sent), 5)
        self.assertTrue(any(msg["role"] == "user" and "JSON" in msg["content"] for msg in sent[2]))
        self.assertEqual(executed, [("read_file", read), (save, arguments), ("read_file", read)])
        request_history = json.dumps(sent, ensure_ascii=False)
        self.assertNotIn(api_key, request_history)
        self.assertNotIn("raw_invalid_marker", request_history)
        self.assertNotIn("malformed-save", request_history)
        self.assertIn("corrected-save", request_history)
        persisted = self.annotations.path.read_text(encoding="utf-8")
        self.assertNotIn(api_key, persisted)
        self.assertEqual(self._module_note()["summary"], "合法重提")

    def test_repeated_malformed_tool_arguments_stop_after_two_attempts(self):
        api_key = "fixture%8/opaque+atlas-key"
        bad = '{"annotations":{"summary":"' + api_key + '",raw_invalid_marker'
        state, sent, executed = self._schedule_wire([
            wire_tool("malformed-save-one", _SAVE, bad),
            wire_tool("malformed-save-two", _SAVE, bad),
        ], api_key)

        self.assertEqual(state["state"], "error", state)
        self.assertEqual(len(sent), 2)
        self.assertFalse(executed)
        self.assertIn("JSON", state["message"])
        self.assertIn("重提", state["message"])
        self.assertNotIn(api_key, state["message"])
        self.assertNotIn("raw_invalid_marker", state["message"])
        request_history = json.dumps(sent, ensure_ascii=False)
        self.assertNotIn(api_key, request_history)
        self.assertNotIn("raw_invalid_marker", request_history)
        self.assertNotIn("malformed-save-one", request_history)
        self.assertFalse(any(msg["role"] == "tool" for msg in sent[1]))
        self.assertFalse(self.annotations.path.exists())

    def test_valid_json_resubmission_reports_the_save_rejection(self):
        save = _SAVE
        read = {"path": "calc.py"}
        incorrect = {"summary": "缺少 annotations 外层"}
        state, sent, executed = self._schedule_wire([
            wire_tool("initial-read", "read_file", json.dumps(read)),
            wire_tool("malformed-save", save, '{"annotations":'),
            wire_tool("invalid-save", save, json.dumps(incorrect)),
        ], "fixture-atlas-key")

        self.assertEqual(state["state"], "error", state)
        self.assertEqual(len(sent), 3)
        self.assertEqual(executed, [("read_file", read), (save, incorrect)])
        self.assertIn("请按当前工具声明传入顶层参数", state["message"])
        self.assertNotIn("partial", state)
        self.assertFalse(self.annotations.path.exists())


    def test_partial_publish_preserves_verified_annotations_when_supplementary_retry_fails(self):
        api_key = "fixture%8/opaque+partial-key"
        save, module_args = save_name(self.domain, "已验证架构")
        malformed = '{"annotations":[{"summary":"' + api_key + '",raw_invalid_marker'
        _, invalid_note = save_notes({"targetType": "symbol", "target": "check.py#nonexistent_symbol",
                                      "summary": "不存在的符号"})
        state, sent, executed = self._schedule_wire([
            wire_tool("read-1", "read_file", json.dumps({"path": "calc.py"})),
            wire_tool("read-2", "read_file", json.dumps({"path": "check.py"})),
            wire_tool("save-module", save, json.dumps(module_args)),
            wire_tool("bad-note", save, malformed),
            wire_tool("retry-note", save, json.dumps(invalid_note)),
        ], api_key, mode="cold", force=True)

        self.assertEqual(state["state"], "error", state)
        self.assertIs(state.get("partial"), True)
        self.assertEqual(state["revision"], self.snapshots[1].revision)
        self.assertIn("已保留通过校验的白话标注", state["message"])
        self.assertIn(_SAVE, state["message"])
        self.assertIn("JSON", state["message"])
        self.assertIn("没有匹配当前图谱", state["message"])
        self.assertNotIn(api_key, state["message"])
        self.assertNotIn("raw_invalid_marker", state["message"])
        self.assertEqual(len(sent), 5)
        self.assertEqual([name for name, _ in executed], ["read_file", "read_file", save, save])
        self.assertEqual(self._module_note()["summary"], "已验证架构")
        self.assertFalse(self.annotations.load()["symbols"])
        persisted = self.annotations.path.read_text(encoding="utf-8")
        self.assertNotIn(api_key, persisted)

        recovered = self._schedule(ScriptedProvider([
            [("read_file", {"path": "calc.py"})],
            [save_name(self.domain, "完整刷新")],
        ]), force=True)
        self.assertEqual(recovered["state"], "ready")
        self.assertNotIn("partial", recovered)


    def test_partial_publish_preserves_new_revision_notes_after_incremental_writeback(self):
        unchanged = self._module("api/entry.py")
        initial = ScriptedProvider([
            [("read_file", {"path": "calc.py"}), ("read_file", {"path": "api/entry.py"})],
            [save_notes(module_note(self.domain, "原始计算"), module_note(unchanged, "接口入口"))],
        ])
        with patch.object(sidecar, "_provider", return_value=initial):
            sidecar.maybe_schedule(self.auth, snapshots=self.snapshots)
            self.assertEqual(self._wait()["state"], "ready")

        (self.code / "calc.py").write_text("def add(a,b):\n    return 2 + a + b\n", encoding="utf-8")
        self.snapshots = preview.workspace_snapshots(self.auth)
        save, module_args = save_name(self.domain, "新版计算")
        state, sent, _ = self._schedule_wire([
            wire_tool("inc-read-1", "read_file", json.dumps({"path": "calc.py"})),
            wire_tool("inc-save", save, json.dumps(module_args)),
            wire_tool("inc-read-2", "read_file", json.dumps({"path": "check.py"})),
            wire_tool("inc-bad-save", save, '{"annotations":'),
            wire_tool("inc-bad-retry", save, '{"annotations":'),
        ], "fixture-inc-key", mode="incremental", changed_files=("calc.py",))

        self.assertEqual(len(sent), 5)
        self.assertEqual(state["state"], "error", state)
        self.assertIs(state.get("partial"), True)
        self.assertEqual(state["revision"], self.snapshots[1].revision)
        self.assertIn("已保留通过校验的白话标注", state["message"])
        self.assertIn("重提后仍失败", state["message"])
        self.assertEqual(self._module_note()["summary"], "新版计算")
        self.assertEqual(self._module_note(unchanged)["summary"], "接口入口")

    def test_fourth_round_malformed_save_can_retry_without_publishing_invalid_notes(self):
        read = {"path": "calc.py"}
        invalid_arch = {"summary": "缺少 annotations 外层"}
        state, sent, _ = self._schedule_wire([
            wire_tool("t1-read", "read_file", json.dumps(read)),
            wire_tool("t2-invalid", _SAVE, json.dumps(invalid_arch)),
            wire_tool("t3-invalid", _SAVE, json.dumps(invalid_arch)),
            wire_tool("t4-malformed", _SAVE, '{"annotations":'),
            wire_tool("t5-invalid", _SAVE, json.dumps(invalid_arch)),
        ], "fixture-fourth-turn-key", mode="incremental", changed_files=("calc.py",))

        self.assertEqual(len(sent), 5)
        self.assertEqual(state["state"], "error", state)
        self.assertNotIn("partial", state)
        self.assertIn("请按当前工具声明传入顶层参数", state["message"])
        self.assertFalse(self.annotations.path.exists())

    def test_partial_publish_protects_prior_architecture_and_enforces_authority_and_retry_wording(self):
        # 1. Seed a valid architecture on disk first (using scoped patch so _schedule_wire uses real _provider).
        with patch.object(sidecar, "_provider", return_value=ScriptedProvider([
            [("read_file", {"path": "calc.py"})],
            [save_name(self.domain, "已有白话")],
        ])):
            sidecar.maybe_schedule(self.auth, snapshots=self.snapshots)
            self.assertEqual(self._wait()["state"], "ready")

        # A failed update without any admitted annotation must leave prior notes intact.
        _, invalid_note = save_notes({"targetType": "symbol", "target": "check.py#nonexistent_symbol",
                                      "summary": "不存在的符号"})
        state, _, _ = self._schedule_wire([
            wire_tool("r1", "read_file", json.dumps({"path": "calc.py"})),
            wire_tool("unproven", _SAVE, json.dumps(invalid_note)),
            wire_tool("bad-note-1", _SAVE, '{"annotations":'),
            wire_tool("bad-note-2", _SAVE, '{"annotations":'),
        ], "fixture-protect-key", mode="cold", force=True)
        self.assertEqual(state["state"], "error", state)
        self.assertNotIn("partial", state)
        self.assertEqual(self._module_note()["summary"], "已有白话")

        # 3. If the first annotation used the retry, a later malformed batch reports quota exhausted
        # accurately and still publishes the verified architecture.
        save, arch_args = save_name(self.domain, "修复后的架构")
        state, _, _ = self._schedule_wire([
            wire_tool("r1", "read_file", json.dumps({"path": "calc.py"})),
            wire_tool("bad-arch", save, '{"annotations":'),
            wire_tool("good-arch", save, json.dumps(arch_args)),
            wire_tool("bad-flow-later", _SAVE, '{"annotations":'),
        ], "fixture-quota-key", mode="cold", force=True)
        self.assertEqual(state["state"], "error", state)
        self.assertIs(state.get("partial"), True)
        self.assertIn("重提机会已用完", state["message"])
        self.assertNotIn("重提后仍失败", state["message"])
        self.assertEqual(self._module_note()["summary"], "修复后的架构")

        # 4. Revocation before partial publish still blocks disk commit.
        save2, arch_args2 = save_name(self.domain, "撤权后不得发布")
        calls_seen = 0

        def revoke_on_fourth(_provider, request, should_stop):
            nonlocal calls_seen
            should_stop()
            calls_seen += 1
            if calls_seen == 1:
                return wire_tool("rev-r1", "read_file", json.dumps({"path": "calc.py"}))
            if calls_seen == 2:
                return wire_tool("rev-arch", save2, json.dumps(arch_args2))
            if calls_seen == 3:
                return wire_tool("rev-bad-flow", _SAVE, '{"annotations":')
            self.grant(permission="none")
            return wire_tool("rev-bad-flow-2", _SAVE, '{"annotations":')

        route = {"base_url": "https://atlas-wire.invalid/v1", "model": "atlas-wire", "api_key": "fixture-rev-key"}
        with (patch.object(sidecar.models, "resolve", return_value=route),
              patch.object(sidecar._SidecarProvider, "_read_creds", return_value={}),
              patch.dict(os.environ, {"HARNESS_ATLAS_CTX": "0", "HARNESS_ATLAS_REASONING": "none"}),
              patch.object(sidecar._SidecarProvider, "_once", revoke_on_fourth)):
            sidecar.maybe_schedule(self.auth, snapshots=self.snapshots, mode="cold", force=True)
            revoked_state = self._wait()
        self.assertEqual(revoked_state["state"], "error")
        self.assertNotIn("partial", revoked_state)
        persisted = self.annotations.path.read_text(encoding="utf-8")
        self.assertIn("修复后的架构", persisted)
        self.assertNotIn("撤权后不得发布", persisted)


    def test_incremental_retains_unchanged_notes_and_prioritizes_changed_modules(self):
        unchanged = self._module("api/entry.py")
        first = ScriptedProvider([
            [("read_file", {"path": "calc.py"}), ("read_file", {"path": "api/entry.py"})],
            [save_notes(module_note(self.domain, "原始计算"), module_note(unchanged, "接口入口"))],
        ])
        self.assertEqual(self._schedule(first)["state"], "ready")
        (self.code / "calc.py").write_text("def add(a,b):\n    return 1 + a + b\n", encoding="utf-8")
        self.snapshots = preview.workspace_snapshots(self.auth)
        second = ScriptedProvider([
            [("read_file", {"path": "calc.py"})],
            [save_name(self.domain, "新版计算")],
            [("code_outline", {"path": "api/entry.py"})],
        ])
        state = self._schedule(second, mode="incremental", changed_files=("calc.py",))
        self.assertEqual(state["state"], "ready", state)
        sent = json.loads(second.calls[0][0][1].content)
        self.assertEqual(sent["changedFiles"], ["calc.py"])
        self.assertEqual(sent["priorityReadPaths"], ["calc.py"])
        self.assertEqual([row["target"] for row in sent["annotationPlan"]["functional.modules"]], [self.domain])
        offered = [{tool["name"] for tool in schemas} for _, schemas in second.calls]
        self.assertEqual(len(offered), 4)
        self.assertEqual(offered[:2], [{"read_file", "code_outline"}, {_SAVE}])
        self.assertIn("code_outline", offered[2])
        self.assertIn(_SAVE, offered[2])
        self.assertEqual(offered[3], offered[2])
        saved = json.loads(second.calls[2][0][-1].content)
        self.assertEqual((saved["saved"], saved["staged"]), (1, True))
        self.assertEqual(self._module_note()["summary"], "新版计算")
        self.assertEqual(self._module_note(unchanged)["summary"], "接口入口")

    def test_incremental_reads_surviving_source_when_changed_path_was_deleted(self):
        (self.code / "calc.py").unlink()
        self.snapshots = preview.workspace_snapshots(self.auth)

        def read_fallback(messages, _should_stop):
            sent = json.loads(messages[1].content)
            self.assertEqual(sent["changedFiles"], ["calc.py"])
            self.assertEqual(sent["priorityReadPaths"], [])
            fallback = sent["fallbackReadPaths"][0]
            self.assertIn(fallback, self.snapshots[1].files)
            return [("read_file", {"path": fallback})]

        mock = ScriptedProvider([
            read_fallback,
            [save_name(self.domain, "原计算文件已经移除")],
        ])
        state = self._schedule(mock, mode="incremental", changed_files=("calc.py",))
        self.assertEqual(state["state"], "ready", state)
        self.assertEqual([tool["name"] for tool in mock.calls[1][1]], [_SAVE])
        self.assertEqual(self._module_note()["summary"], "原计算文件已经移除")

    def test_incremental_skips_writes_outside_the_graph(self):
        mock = ScriptedProvider([])
        state = self._schedule(mock, mode="incremental", changed_files=("excluded.bin",))
        self.assertEqual(state["state"], "ready", state)
        self.assertFalse(mock.calls)
        self.assertFalse(self.annotations.path.exists())

    def test_elapsed_time_between_tools_does_not_expire_the_whole_update(self):
        # Advance only the sidecar clock, leaving the test's own wait limit intact.
        elapsed = 0

        def after_read(messages, should_stop):
            nonlocal elapsed
            elapsed += 180
            should_stop()
            return [save_name(self.domain, "长任务计算")]

        mock = ScriptedProvider([[("read_file", {"path": "calc.py"})], after_read, []])
        with patch.object(sidecar, "time", wraps=time) as clock:
            clock.monotonic.side_effect = lambda: time.monotonic() + elapsed
            state = self._schedule(mock, force=True)
        self.assertEqual(state["state"], "ready", state)
        self.assertEqual(self._module_note()["summary"], "长任务计算")

    def test_real_provider_transport_keeps_request_timeout_and_can_be_cancelled(self):
        parked, release, exited = Event(), Event(), Event()
        timeouts = []

        class BlockedOpener:
            def open(self, request, timeout):
                timeouts.append(timeout)
                parked.set()
                try:
                    release.wait(4)
                    raise TimeoutError()
                finally:
                    exited.set()

        def provider(guard):
            instance = sidecar._SidecarProvider(base_url="https://example.invalid/v1", api_key="dummy",
                                                model="atlas-test", request_guard=guard)
            instance._opener = BlockedOpener()
            instance.timeout = 240
            return instance

        try:
            self.enterContext(patch.object(sidecar, "_provider", side_effect=provider))
            sidecar.maybe_schedule(self.auth, snapshots=self.snapshots, force=True)
            self.assertTrue(parked.wait(2))
            worker = sidecar._SLOTS[sidecar._key(self.auth)].worker
            self.assertEqual(sidecar.cancel(self.auth)["state"], "idle")
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            self.assertFalse(exited.is_set())
            self.assertEqual(timeouts, [240])
            self.assertFalse(self.annotations.path.exists())
        finally:
            release.set()
            self.assertTrue(exited.wait(1))

    def test_provider_respects_configured_context_before_dispatch(self):
        provider = sidecar._SidecarProvider(base_url="https://example.invalid/v1", api_key="dummy",
                                            model="atlas-test")
        provider.request_context_limit = 100
        with self.assertRaises(sidecar._RequestBudgetExceeded):
            provider._request({"messages": [{"role": "user", "content": "short"}], "max_tokens": 99})

    def test_model_factory_uses_independent_instances_and_optional_dedicated_route(self):
        main = {"base_url": "https://main.invalid", "api_key": "dummy", "model": "main"}
        dedicated = {"base_url": "https://atlas.invalid", "api_key": "dummy", "model": "atlas"}
        with patch.object(sidecar.models, "resolve", side_effect=lambda r: main if r == "main" else {}):
            first = sidecar._provider(lambda: None)
            second = sidecar._provider(lambda: None)
            self.assertIsNot(first, second)
            self.assertEqual((first.profile, first.model), ("HARNESS", "main"))
        with patch.object(sidecar.models, "resolve", side_effect=lambda r: main if r == "main" else dedicated):
            self.assertEqual(sidecar._provider(lambda: None).profile, "HARNESS_ATLAS")

    def test_model_config_can_save_dedicated_route_without_affecting_main(self):
        model_store = sidecar.models
        settings_path = Path(self.session.dir) / "test-sidecar-models.json"
        route_env = {prefix + "_" + field: "" for prefix in ("HARNESS", "HARNESS_ATLAS")
                     for field in ("BASE_URL", "API_KEY", "MODEL")}
        with (patch.dict(os.environ, {"HARNESS_MODELS": str(settings_path), **route_env}),
              patch.object(model_store, "_creds", return_value={})):
            settings = model_store.load()
            settings["profiles"] = [
                {"id": role, "name": role, "base_url": f"https://{role}.invalid/v1",
                 "api_key": f"fixture-{role}", "model": role} for role in ("main", "atlas")
            ]
            self.assertTrue(model_store.save(settings)["ok"])
            self.assertTrue(model_store.select("main", "main")["ok"])
            self.assertEqual(model_store.resolve("atlas")["source"], "none")
            self.assertEqual(sidecar._provider(lambda: None).model, "main")
            with patch.dict(os.environ, {"HARNESS_ATLAS_MODEL": "incomplete"}):
                self.assertIsNone(sidecar._provider(lambda: None))
            with patch.dict(os.environ, {"HARNESS_ATLAS_BASE_URL": "https://env.invalid/v1",
                                         "HARNESS_ATLAS_API_KEY": "fixture-env", "HARNESS_ATLAS_MODEL": "env-atlas"}):
                self.assertEqual(sidecar._provider(lambda: None).model, "env-atlas")
            self.assertTrue(model_store.select("atlas", "atlas")["ok"])
            self.assertEqual(model_store.resolve("main")["model"], "main")
            self.assertEqual(sidecar._provider(lambda: None).model, "atlas")


    def test_partial_read_labels_real_modules_and_skips_an_unread_file_or_symbol(self):
        other = self._module("api/entry.py")
        mock = ScriptedProvider([
            [("read_file", {"path": "calc.py"})],
            [save_notes(module_note(self.domain, "核心计算"), module_note(other, "外部模块"),
                        {"targetType": "file", "target": "calc.py", "summary": "加法实现"},
                        {"targetType": "file", "target": "api/entry.py", "summary": "未读文件"},
                        {"targetType": "symbol", "target": "api/entry.py#api_entry", "summary": "未读符号"})],
        ])
        state = self._schedule(mock)
        self.assertEqual(state["state"], "ready", state)
        self.assertEqual(self._module_note()["name"], "核心计算")
        self.assertEqual(self._module_note(other)["name"], "外部模块")
        notes = self.annotations.load()
        self.assertIn("calc.py", notes["files"])
        self.assertNotIn("api/entry.py", notes["files"])
        self.assertFalse(notes["symbols"])

    def test_targeted_node_filters_tool_targets(self):
        for name in [*(f"aa{index:02}" for index in range(20)), "zz_focus"]:
            (self.code / f"{name}.py").write_text("def example():\n    return 1\n", encoding="utf-8")
        self.snapshots = preview.workspace_snapshots(self.auth)
        target = {"scope": "node", "layer": "2d", "targetId": "zz_focus.py"}
        mock = ScriptedProvider([
            [("read_file", {"path": "zz_focus.py"}), ("read_file", {"path": "check.py"})],
            [save_notes({"targetType": "file", "target": "zz_focus.py", "summary": "当前节点的白话"},
                        {"targetType": "file", "target": "check.py", "summary": "其他文件"})],
        ])
        state = self._schedule(mock, mode="targeted", target=target)
        self.assertEqual((state["state"], state["mode"]), ("ready", "targeted"), state)
        prompt = json.loads(mock.calls[0][0][1].content)
        self.assertEqual(prompt["target"], target)
        self.assertFalse(prompt["annotationPlan"].get("code.files"))
        self.assertEqual(prompt["selectedTargets"], [
            {"targetType": "file", "target": "zz_focus.py", "samplePaths": ["zz_focus.py"]},
        ])
        self.assertEqual(set(self.annotations.load()["files"]), {"zz_focus.py"})

    def test_optional_interrupt_model_stream_idle_and_http_429_detail(self):
        import io
        import urllib.error
        from loop import control, provider as prov

        # 1. Optional interrupt_model vs original step-boundary stop
        control.request_stop(self.session.dir, why="原步边界插话", after_turn=True)
        watch = control.StopWatch(control.path(self.session.dir))
        self.assertTrue(watch())
        self.assertFalse(watch.immediate())
        self.assertFalse(watch.interrupt_model())

        control.request_stop(self.session.dir, why="立即打断重审", after_turn=True, interrupt_model=True)
        self.assertTrue(watch())
        self.assertFalse(watch.immediate())
        self.assertTrue(watch.interrupt_model())

        # 2. HTTP 429 preserves redacted upstream detail without leaking API keys
        body = json.dumps({
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": "Quota exceeded for gemini-4-neon with key AIzaSySecretKeyValue1234567890abcdef",
            }
        }).encode("utf-8")
        err = urllib.error.HTTPError("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                                     429, "Too Many Requests", {}, io.BytesIO(body))
        failure = prov._http_failure(err)
        self.assertEqual(failure.kind, "rate_limit")
        self.assertIn("RESOURCE_EXHAUSTED", str(failure))
        self.assertNotIn("AIzaSySecretKeyValue", str(failure))

        # 3. Stream idle timeout interrupts a silently stalled SSE connection
        class StalledStream:
            def __init__(self):
                self.release = Event()
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def __iter__(self):
                yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                self.release.wait(5)
            def close(self):
                self.release.set()

        from types import SimpleNamespace
        stream = StalledStream()
        client = prov.OpenAICompatProvider(base_url="https://example.invalid/v1", api_key="dummy", model="m")
        client.stream_idle_timeout = 0.25
        client._opener = type("O", (), {"open": lambda self, req, timeout: stream})()
        req = SimpleNamespace()
        with self.assertRaises(prov.ProviderError) as ctx:
            for raw_line in client._iter_lines(req):
                if b'"hi"' in raw_line:
                    req._stream_progress.mark_progress()
        self.assertEqual(ctx.exception.kind, "incomplete_stream")

    def test_live_step_progress_and_global_activity_summary(self):
        from loop import workbench

        observed = []
        gate = Event()
        reached = Event()

        def step_one(messages, should_stop):
            observed.append(sidecar.status(self.auth)["message"])
            return [("read_file", {"path": "calc.py"})]

        def step_two(messages, should_stop):
            status_now = sidecar.status(self.auth)
            summary_now = sidecar.active_summary()
            observed.append(status_now["message"])
            self.assertTrue(summary_now["active"])
            self.assertEqual(summary_now["state"], "running")
            self.assertIn("第 2 轮", summary_now["message"])
            reached.set()
            gate.wait(5)
            return [save_notes(module_note(self.domain, "核心计算"),
                               {"targetType": "file", "target": "calc.py", "summary": "核心加法实现"})]

        self.assertEqual(sidecar.active_summary(), {"active": False, "count": 0, "state": "idle", "message": ""})
        mock = ScriptedProvider([step_one, step_two])
        with patch.object(sidecar, "_provider", return_value=mock):
            sidecar.maybe_schedule(self.auth, snapshots=self.snapshots, force=True)
            self.assertTrue(reached.wait(5), "Sidecar did not reach turn 2")
            http_code, activity = workbench.handle("GET", "/api/v2/atlas/sidecar/activity", {}, {}, None)
            self.assertEqual(http_code, 200)
            self.assertTrue(activity["active"])
            self.assertEqual(activity["count"], 1)
            self.assertEqual(activity["state"], "running")
            gate.set()
            final = self._wait()
        self.assertEqual(final["state"], "ready", final)
        self.assertTrue(any("第 1 轮" in msg for msg in observed), observed)
        self.assertTrue(any("第 2 轮" in msg and "已读 1 个文件" in msg for msg in observed), observed)
        self.assertEqual(sidecar.active_summary()["active"], False)


if __name__ == "__main__":
    unittest.main()
