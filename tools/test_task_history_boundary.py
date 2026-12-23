import json
import tempfile
import unittest
from pathlib import Path

from loop import task_input
from loop.session import Session
from loop.task_selection import TaskSelection


class TaskHistoryBoundaryTests(unittest.TestCase):
    def test_followup_after_expired_approval_keeps_goal_and_completed_tool_turn(self):
        question = "你帮我找找bug"
        note = "继续，请在本轮已有的项目授权范围内核查，按实际证据回答。"
        expired = json.dumps({"ok": False, "code": "approval_expired"})
        messages = [dict(role="user", content="earlier task"), dict(role="user", content=question),
                    dict(role="assistant", tool_calls=[dict(id="call-1")]),
                    dict(role="tool", tool_call_id="call-1", content=expired)]
        original = dict(id="bug-hunt", revision=1, messageStart=1)
        checkpoint = dict(run_id="expired-run", status="needs_human", waitQuestion=False,
                          taskInput=original, msgs=messages,
                          effectiveRequirements=dict(taskId="bug-hunt", revision=1,
                                                     entries=[dict(kind="goal", text=question)]))
        for text in (note, "继续, 请查一下", "恢复上一轮，按现有授权继续", "Continue, stay within the project"):
            with self.subTest(text=text):
                kind = task_input.classify(text, checkpoint)
                self.assertEqual(kind, "select")
                binding, material = TaskSelection(checkpoint).resolve("amend:1", "next-run", text)
                self.assertEqual((binding["id"], binding["revision"]), ("bug-hunt", 2))
                self.assertEqual(material["entries"], [dict(kind="goal", text=question), dict(kind="amend", text=text)])
                # 新输入只追加本轮消息，既有审批回执仍在原任务的物理历史内。
                self.assertEqual(task_input.message_start(checkpoint, kind), len(messages))
                self.assertEqual(messages[task_input.message_start(checkpoint, "resume"):], messages[1:])

    def test_model_distinguishes_a_new_topic_from_mentions_of_a_new_topic(self):
        checkpoint = dict(run_id="old-run", status="success",
                          taskInput=dict(id="old-task", revision=1, messageStart=0),
                          effectiveRequirements=dict(taskId="old-task", revision=1,
                                                     entries=[dict(kind="goal", text="previous goal")]),
                          msgs=[dict(role="user", content="previous goal")])
        for text in ("新任务：看构建配置", "换个任务，整理文档", "继续，换个任务：解释配置",
                     "Continue, new task: review the build", "继续阅读另一个项目"):
            with self.subTest(text=text):
                kind = task_input.classify(text, checkpoint)
                self.assertEqual(kind, "select")
                self.assertEqual(task_input.message_start(checkpoint, kind), 1)
                binding, effective = TaskSelection(checkpoint).resolve("new", "next-run", text)
                self.assertEqual(binding["id"], "next-run")
                self.assertEqual(effective["entries"], [dict(kind="goal", text=text)])
        for text in ("继续，不要换题", "继续，检查新任务：按钮的文字"):
            self.assertEqual(task_input.classify(text, checkpoint), "select")
            binding, effective = TaskSelection(checkpoint).resolve("amend:1", "next-run", text)
            self.assertEqual(binding["id"], "old-task")
            self.assertEqual(effective["entries"][-1], dict(kind="amend", text=text))
        self.assertEqual(task_input.classify("继续，按原要求", {}), "new")

    def test_previous_public_exchange_contains_the_end_of_the_reply_and_user_question(self):
        options = "2D 绘图编辑器、DWG/DXF 查看转换、三维模型预览"
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            event = {"act": "user", "seq": 1, "run_id": "cad", "text": "CAD 插件怎么开工？"}
            (directory / "events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
            checkpoint = dict(run_id="cad", status="success", public_reply_persisted=True,
                              final="首版路线。" + ("构建环境需要确认。" * 220) + options,
                              taskInput={"userMessageSeq": 1, "readBindings": {"code": "version1"}},
                              effectiveRequirements={"entries": [{"text": "模型请求预置正文"}]})
            text, bindings = task_input.previous_public_exchange(checkpoint, directory)
        pair = json.loads(text)
        self.assertEqual(pair["上一条用户原话"], "CAD 插件怎么开工？")
        self.assertTrue(pair["上一轮公开答复"].endswith(options))
        self.assertIn("…", pair["上一轮公开答复"])
        self.assertLess(len(text), 2200)
        self.assertEqual(bindings, {"code": "version1"})
        self.assertIsNone(task_input.previous_public_exchange(dict(checkpoint, status="paused"), Path(".")))
        self.assertIsNone(task_input.previous_public_exchange(dict(checkpoint, public_reply_persisted=False), Path(".")))

    def test_new_task_and_resume_preserve_the_original_prefix_exactly_once(self):
        with tempfile.TemporaryDirectory() as folder:
            session = Session(Path(folder))
            original = [dict(role="user", content="old task"),
                        dict(role="assistant", content="old result")]
            session.save(msgs=original, taskInput=dict(id="first", kind="new"))
            start = task_input.message_start(session.load(), "new")
            self.assertEqual(start, 2)
            session.task_history_start = start
            new = [dict(role="user", content="new task")]
            session.save(msgs=new, taskInput=dict(id="second", messageStart=start))
            reopened = Session(Path(folder))
            for kind in ("resume", "amend", "answer", "answer_amend"):
                self.assertEqual(task_input.message_start(reopened.load(), kind), start)
            reopened.task_history_start = start
            reopened.save(msgs=[*new, dict(role="assistant", content="current")])
            self.assertEqual(reopened.load()["msgs"], original + new + [dict(role="assistant", content="current")])

    def test_old_checkpoint_with_prepared_user_text_can_find_the_current_goal(self):
        checkpoint = dict(msgs=[dict(role="user", content="old"), dict(role="assistant", content="done"),
                                dict(role="user", content="audit\n\nResource bundle", context_spans=[["task",0,5]])],
                          effectiveRequirements=dict(entries=[dict(kind="goal", text="audit")]))
        self.assertEqual(task_input.message_start(checkpoint, "resume"), 2)

    def test_repeated_legacy_goal_uses_the_run_event_and_its_original_call(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            rows = [dict(seq=1, act='user', text='inspect this', run_id='latest'),
                    dict(seq=2, act='tool', role='executor', tool='inspect', action_id='old',
                         call_id='second-call', run_id='latest')]
            (directory/'events.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
            checkpoint = dict(run_id='latest', taskInput=dict(id='latest'), msgs=[
                dict(role='user', content='inspect this'),
                dict(role='assistant', tool_calls=[dict(id='first-call')]),
                dict(role='user', content='inspect this'),
                dict(role='assistant', tool_calls=[dict(id='second-call')])],
                effectiveRequirements=dict(entries=[dict(kind='goal', text='inspect this')]))
            self.assertEqual(task_input.message_start(checkpoint, 'resume', directory), 2)
            (directory/'events.jsonl').unlink()
            self.assertEqual(task_input.message_start(checkpoint, 'resume', directory), 4)

    def test_resume_rechecks_read_identity_without_resetting_for_added_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            saved = dict(taskInput=dict(readBindings={"repo": "v1"}), msgs=[])
            self.assertFalse(task_input.lost_reads(saved, {"repo": "v1", "extra": "v2"}, Path(directory), 0))
            self.assertTrue(task_input.lost_reads(saved, {"repo": "v2"}, Path(directory), 0))
            self.assertTrue(task_input.lost_reads(saved, {}, Path(directory), 0))

    def test_identical_input_can_resume_amend_or_answer_the_actual_question(self):
        previous = dict(run_id="old-run", status="paused", msgs=[{}, {}, {}],
                        taskInput=dict(id="logical", revision=2, messageStart=1),
                        effectiveRequirements=dict(taskId="logical", revision=2,
                                                   entries=[dict(kind="goal", text="选择版本")]))
        for kind, state, steering in (
                ("resume", previous, False), ("amend", previous, True),
                ("answer", dict(previous, status="needs_human", waitQuestion="which tag?"), False)):
            with self.subTest(kind=kind):
                self.assertEqual(task_input.classify("继续", state, steering=steering), "select")
                bound, effective = TaskSelection(state).resolve(kind + ":1", "next-run", "继续")
                self.assertEqual((bound["kind"], bound["id"]), (kind, "logical"))
                self.assertEqual(bound["revision"], 3 if kind == "amend" else 2)
                self.assertEqual(bound.get("questionRunId"), "old-run" if kind == "answer" else None)
                if kind == "answer":
                    self.assertEqual(effective["entries"][-1]["question"], "which tag?")
        # 按钮等明确操作仍能用已有任务直接恢复。
        explicit = task_input.bind(previous["taskInput"], "resume", "next-run", previous)
        self.assertEqual((explicit["id"], explicit["revision"]), ("logical", 2))
        self.assertEqual(task_input.message_start(previous, "resume"), 1)

    def test_natural_language_never_selects_an_identity_by_punctuation_or_tool_activity(self):
        for status in ("paused", "success"):
            for tools in ([], [dict(role="assistant", tool_calls=[dict(id="call-1")]),
                               dict(role="tool", tool_call_id="call-1", content="ok")]):
                checkpoint = dict(run_id="prior-run", status=status,
                                  msgs=[dict(role="user", content="写第一章"), *tools],
                                  taskInput=dict(id="logical", revision=1, messageStart=0))
                for text in ("接着做", "重试", "继续完成", "keep going", "retry", "接着做，补上单测",
                             "重试：换一个接口", "你之前的任务没完成", "刚才怎么停了",
                             "新任务：修复上个任务没完成的文档", "帮我写个校验手机号的正则",
                             "继续", "继续，写第二章", "继续写第二章"):
                    with self.subTest(status=status, tools=bool(tools), text=text):
                        self.assertEqual(task_input.classify(text, checkpoint), "select")

    def test_recent_public_dialogue_keeps_multi_turn_history_unfinished_runs_and_respects_scope(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            rows = [
                {"seq": 1, "act": "user", "run_id": "r1", "text": "帮我总结 README"},
                {"seq": 2, "act": "say", "role": "executor", "run_id": "r1", "toolPrelude": True, "text": "先读取文件"},
                {"seq": 3, "act": "say", "role": "executor", "run_id": "r1", "text": "README 介绍了 Modot 的架构与功能。"},
                {"seq": 4, "act": "end", "run_id": "r1", "status": "success", "why": ""},
                {"seq": 5, "act": "user", "run_id": "r2", "text": "看一下私有笔记"},
                {"seq": 6, "act": "say", "role": "executor", "run_id": "r2", "text": "私有笔记包含机密内容 XYZ"},
                {"seq": 7, "act": "end", "run_id": "r2", "status": "success", "why": ""},
                {"seq": 8, "act": "user", "run_id": "r3", "text": "排查 10G 会话历史下 Modot 是否稳定"},
                {"seq": 9, "act": "end", "run_id": "r3", "status": "paused", "why": "上游暂不可用，进度已保留"},
                {"seq": 10, "act": "user", "run_id": "r4", "text": "还在吗"},
                {"seq": 11, "act": "say", "role": "executor", "run_id": "r4", "text": "在的，有什么我可以帮你的？"},
                {"seq": 12, "act": "end", "run_id": "r4", "status": "success", "why": ""},
                {"seq": 13, "act": "user", "run_id": "r5", "text": "你之前的任务没完成"},
            ]
            (directory / "events.jsonl").write_text(
                "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
            )
            scopes = {
                ("r1", "executor"): {"repo": "v1"},
                ("r2", "executor"): {"secret": "v1"},
                ("r3", "executor"): {"repo": "v1"},
                ("r4", "executor"): {"repo": "v1"},
            }
            checkpoint = dict(run_id="r4", status="success", public_reply_persisted=True,
                              final="在的，有什么我可以帮你的？",
                              taskInput={"id": "r4", "userMessageSeq": 10, "readBindings": {"repo": "v1"}})
            snapshots = directory / "context-requests"
            snapshots.mkdir()
            for (run, role), bindings in scopes.items():
                resources = [dict(id=rid, pathVersion=version) for rid, version in bindings.items()]
                snapshot = dict(runId=run, role=role, resourceScope=dict(resources=resources))
                (snapshots / f"{run}-1.json").write_text(json.dumps(snapshot), encoding="utf-8")
            entries = task_input.recent_public_dialogue(checkpoint, directory, exclude_run_ids={"r5"})
            self.assertEqual(len(entries), 4)
            rendered = task_input.render_recent_dialogue(entries, {"repo": "v1"})
            data = json.loads(rendered)["近期公开对话"]
            self.assertEqual([t["用户"] for t in data], [
                "帮我总结 README",
                "看一下私有笔记",
                "排查 10G 会话历史下 Modot 是否稳定",
                "还在吗",
            ])
            self.assertIn("Modot 的架构", data[0]["答复"])
            # Revoked resource reply from r2 must NEVER leak into rendered dialogue.
            self.assertNotIn("答复", data[1])
            self.assertNotIn("机密内容", rendered)
            # Unfinished r3 run is preserved with its status/reason even after r4 "还在吗" ping.
            self.assertEqual(data[2]["状态"], "paused")
            self.assertIn("进度已保留", data[2]["说明"])
            self.assertEqual(data[3]["答复"], "在的，有什么我可以帮你的？")
            # Current run r5 is excluded.
            self.assertNotIn("你之前的任务没完成", rendered)

    def test_context_view_projects_recent_public_dialogue_before_current_user_message(self):
        from unittest.mock import patch
        from loop import context_view
        from loop.context_manager import RequestBody

        with tempfile.TemporaryDirectory() as folder:
            session = Session(Path(folder))
            session.run_id = "r5"
            session.executor_core = object()
            session.task_input = {"id": "r5", "revision": 1, "kind": "new", "messageStart": 10}
            session.recent_public_dialogue = [
                ({"user": "排查 10G 会话历史稳定性", "status": "paused", "why": "上游暂不可用"}, {"repo": "v1"}),
                ({"user": "还在吗", "reply": "在的，有什么我可以帮你的？"}, {"repo": "v1"}),
                ({"user": "看私有文档", "reply": "已撤权机密内容"}, {"revoked": "v1"}),
            ]
            source = RequestBody(
                {
                    "model": "fixture",
                    "messages": [
                        {"role": "system", "content": "system prompt"},
                        {"role": "user", "content": "新任务：接着刚才那个 10G 会话问题排查"},
                    ],
                },
                {0: (("system", "system prompt"),), 1: (("currentSend", "新任务：接着刚才那个 10G 会话问题排查"),)},
            )
            with (
                patch("loop.projects.history_read_resources", return_value={"repo": {"id": "repo", "revision": "v1"}}),
                patch("loop.projects.read_bindings", return_value={"repo": "v1"}),
                patch("loop.workspace_instructions.filter_authorized", side_effect=lambda _s, body: body),
            ):
                projected = context_view.project(session, "executor", source)
            messages = projected["messages"]
            self.assertEqual(len(messages), 3)
            self.assertEqual(messages[0]["role"], "system")
            self.assertEqual(messages[1]["role"], "user")
            self.assertIn("[model-context:recent-public-dialogue]", messages[1]["content"])
            self.assertIn("排查 10G 会话历史稳定性", messages[1]["content"])
            self.assertIn("在的，有什么我可以帮你的？", messages[1]["content"])
            self.assertNotIn("已撤权机密内容", messages[1]["content"])
            self.assertEqual(messages[2]["content"], "新任务：接着刚才那个 10G 会话问题排查")
