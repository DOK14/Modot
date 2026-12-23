"""Stage summaries report observed roles and coverage, never model confidence."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch
from tools.test_conversations import ConversationFixture


class StageProgressTests(ConversationFixture, unittest.TestCase):
    def saved_completion_view(self, verify, *, session_run="test-run"):
        _, thread = self.call("POST")
        directory = self.root / thread["id"]
        (directory / "events.jsonl").write_text(
            json.dumps(dict(seq=1, run_id="test-run", act="end", status="success")) + "\n",
            encoding="utf-8",
        )
        (directory / "session.json").write_text(json.dumps(dict(
            run_id=session_run, verify=verify,
            executorCompletion=dict(runId="test-run", completion=dict(
                status="completed", label="本轮已结束", completed=[], pending=[],
            )),
        )), encoding="utf-8")
        code, result = self.call("GET", "/" + thread["id"] + "/progress")
        self.assertEqual(code, 200, result)
        return result["completion"]

    def test_native_completion_shows_check_facts_alongside_run_and_acceptance(self):
        completion = self.saved_completion_view(dict(ok=False, verifierOk=True, codeChecks=dict(
            status="incomplete", resources=[dict(status="incomplete", checks=[
                dict(operationId="a", purpose="acceptance", status="passed"),
                dict(operationId="b", purpose="acceptance", status="failed"),
                dict(operationId="c", purpose="acceptance", status="failed", replaced=True),
                dict(operationId="d", purpose="exploration", status="failed", environmentBlocker="missing runtime"),
            ], pending=[dict(operationId="b", status="failed"), dict(operationId="e", status="stale")])],
        )))
        self.assertEqual(completion["status"], "completed")
        self.assertEqual(completion["pending"], [])
        self.assertEqual(completion["facts"], dict(
            run="本轮已结束", checks="交付检查 · 1 项通过、1 项失败、1 项待复验。探索检查 · 1 项受阻",
            acceptance="未配置运行内验收",
        ))

    def test_native_completion_only_uses_same_run_acceptance_evidence(self):
        for verify, expected in [
            (None, "尚无本轮验收记录"),
            (dict(ok=True, contract=dict(total=0)), "未配置运行内验收"),
            (dict(ok=False, contract=dict(total=0)), "验收证据不足"),
            (dict(ok=False, verifierOk=True, contract=dict(total=2)), "已配置的验收条件通过"),
            (dict(ok=False, acceptance=dict(ok=True, requirements=[dict(status="confirmed")])), "已配置的验收条件通过"),
            (dict(ok=False, acceptance=dict(ok=False, requirements=[dict(status="failed")])), "验收未通过"),
            (dict(ok=False, acceptance=dict(ok=False, requirements=[dict(status="unverified")])), "验收证据不足"),
            (dict(ok=False, blocked=True), "验收受阻"),
        ]:
            with self.subTest(verify=verify):
                facts = self.saved_completion_view(verify)["facts"]
                self.assertEqual(facts["checks"], "尚无本轮检查回执")
                self.assertEqual(facts["acceptance"], expected)
        different_run = self.saved_completion_view(dict(ok=True, contract=dict(total=2)), session_run="new-run")
        self.assertNotIn("facts", different_run)

    def test_default_l0_completion_never_uses_an_old_role_record(self):
        from loop.filelock import atomic_json

        _, thread = self.call('POST')
        directory = self.root / thread['id']
        run_id = 'e' * 32
        rows = [dict(seq=1, act='run_config', crew='l0',
                     requestedRoles=dict(planner=False, executor=True, reviewer=False)),
                dict(seq=2, act='end', status='success')]
        (directory / 'events.jsonl').write_text(''.join(json.dumps(dict(row, run_id=run_id)) + '\n'
                                                         for row in rows), 'utf8')
        atomic_json(directory / 'role-runs' / (run_id + '.json'), dict(runId=run_id, executorLed=True,
            completion=dict(status='completed', label='LEGACY_ONLY_COMPLETION', completed=[], pending=[])))
        route = '/' + thread['id'] + '/progress'
        code, progress = self.call('GET', route)
        self.assertEqual(code, 200, progress)
        self.assertIsNone(progress['completion'])
        self.assertFalse(progress['checksMissing'])
        self.assertNotIn('复核', progress['summary']['text'])

        native = dict(status='completed', label='原生 L0 已结束', completed=[], pending=[])
        atomic_json(directory / 'session.json', dict(run_id=run_id, executorCompletion=dict(
            runId=run_id, completion=native)))
        self.assertEqual(self.call('GET', route)[1]['completion']['label'], native['label'])

    def test_progress_batches_action_reads_and_reloads_changed_completion(self):
        from loop.filelock import atomic_json

        _, thread = self.call("POST")
        root = self.root / thread["id"]
        events = root / "events.jsonl"
        session = root / "session.json"
        route = "/" + thread["id"] + "/progress"
        rows = [dict(act="action", action_id=f"{i:032x}", tool="check", state="failed",
                     seq=i, run_id="run") for i in range(1, 51)]
        events.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        native = dict(status="completed", label="one", pending=[], completed=[])
        saved = dict(run_id="run", executorCompletion=dict(runId="run", completion=native))
        atomic_json(session, saved)
        self.assertEqual(self.call("GET", route)[1]["run"]["failedActions"], 50)
        opens = []
        original = Path.open

        def count(path, *args, **kwargs):
            opens.append(path.name)
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", count):
            self.assertEqual(self.call("GET", route)[1]["completion"]["label"], "one")
        self.assertEqual(opens.count("session.json"), 0)
        self.assertEqual(opens.count("events.jsonl"), 2)
        native["label"] = "two"
        atomic_json(session, saved)
        self.assertEqual(self.call("GET", route)[1]["completion"]["label"], "two")
        with events.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(rows[-1], action_id="f"*32, seq=51)) + "\n")
        self.assertEqual(self.call("GET", route)[1]["run"]["failedActions"], 51)

    def test_simple_chat_skip_reports_no_missing_independent_check(self):
        _, thread = self.call("POST")
        p = self.root / thread["id"] / "events.jsonl"
        rows = [
            dict(act="user", text="简单问答"),
            dict(act="end", status="success"),
            dict(act="benni", skipped=True, ok=False,
                 skipKind="no_checkable_work", reason="没有独立可核查的测试内容"),
        ]
        p.write_text("".join(json.dumps(dict(row, seq=i, run_id="r")) + "\n"
                             for i, row in enumerate(rows, 1)), encoding="utf-8")
        _, value = self.call("GET", "/" + thread["id"] + "/progress")
        self.assertEqual(value["run"]["roles"]["reviewer"]["state"], "skipped")
        self.assertFalse(value["checksMissing"])
        self.assertIn("无需独立检查", value["summary"]["text"])

    def test_review_skip_is_per_attempt_and_order_independent(self):
        cases = [
            (
                [
                    dict(seq=1, running=True, attempt_id="a"),
                    dict(seq=2, ok=True, attempt_id="a"),
                    dict(seq=3, skipped=True, attempt_id="b"),
                ],
                "skipped",
            ),
            (
                [
                    dict(seq=2, skipped=True, attempt_id="a"),
                    dict(seq=1, running=True, attempt_id="a"),
                ],
                "failed",
            ),
            (
                [
                    dict(seq=1, running=True, attempt_id="a"),
                    dict(seq=2, skipped=True, attempt_id="a"),
                ],
                "failed",
            ),
            (
                [
                    dict(seq=1, running=True, attempt_id="a"),
                    dict(seq=2, paused=True, attempt_id="a"),
                ],
                "paused",
            ),
        ]
        for rows, expected in cases:
            with self.subTest(expected=expected, rows=rows):
                _, thread = self.call("POST")
                (self.root / thread["id"] / "events.jsonl").write_text(
                    "".join(
                        json.dumps(dict(row, act="benni", run_id="r")) + "\n"
                        for row in rows
                    )
                )
                code, value = self.call("GET", "/" + thread["id"] + "/progress")
                self.assertEqual(code, 200, value)
                self.assertEqual(value["run"]["roles"]["reviewer"]["state"], expected)

    def test_failures_and_skipped_review_are_not_summarized_as_passed(self):
        _, thread = self.call("POST")
        p = self.root / thread["id"] / "events.jsonl"
        rows = [
            dict(
                act="run_config",
                crew="l0",
                requestedRoles={"planner": False, "executor": True, "reviewer": False},
            ),
            dict(act="user", text="修复计算错误"),
            dict(act="role_phase", role="executor", state="running"),
            dict(act="action", action_id="a" * 32, tool="check", state="failed"),
            dict(act="action", action_id="b" * 32, tool="check", state="failed"),
            dict(act="say", role="executor", text="一切都通过了"),
            dict(act="end", status="success"),
            dict(act="benni", skipped=True, ok=False, reason="本轮未启用检查者"),
        ]
        p.write_text(
            "".join(
                json.dumps(dict(row, seq=i, run_id="run-one")) + "\n"
                for i, row in enumerate(rows, 1)
            ),
            encoding="utf-8",
        )
        code, value = self.call("GET", "/" + thread["id"] + "/progress")
        self.assertEqual(code, 200, value)
        self.assertEqual(value["run"]["roles"]["reviewer"]["state"], "skipped")
        self.assertEqual(value["run"]["roles"]["planner"]["state"], "not_run")
        self.assertEqual(value["run"]["failedActions"], 2)
        self.assertTrue(value["checksMissing"])
        self.assertNotIn("一切都通过", value["summary"]["text"])
        self.assertEqual(value["summary"]["kind"], "structured-facts")
        self.assertEqual(value["evidenceRange"]["throughPosition"], 8)
        with p.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    dict(
                        seq=9,
                        run_id="run-one",
                        act="role_phase",
                        role="reviewer",
                        state="failed",
                        reason="检查启动失败",
                    )
                )
                + "\n"
            )
        _, updated = self.call("GET", "/" + thread["id"] + "/progress")
        self.assertTrue(updated["previousSummaryStale"])
        self.assertEqual(updated["run"]["roles"]["reviewer"]["state"], "failed")
        self.assertEqual(updated["evidenceRange"]["throughPosition"], 9)

    def test_display_goal_keeps_original_request_and_rejects_stale_binding(self):
        from loop import projects

        _, thread = self.call("POST")
        directory = self.root / thread["id"]
        original = "整理这份报告"
        prepared = projects.prepare_turn(directory, original)
        display_text, parts = projects.display_input(directory, prepared, with_parts=True)
        self.assertEqual(display_text, original)
        self.assertEqual(parts[0], ("task", original))
        self.assertTrue(any(kind == "system" and "[[action:编号]]" in text for kind, text in parts))
        self.assertEqual(projects.display_input(directory, prepared), original)
        self.assertIsNone(projects.display_input(directory, prepared + "另一轮文本"))

        next_goal = "提炼报告的结论"
        next_turn = projects.prepare_turn(directory, next_goal)
        self.assertEqual(projects.display_input(directory, next_turn), next_goal)
        self.assertIsNone(projects.display_input(directory, prepared))

    def test_current_owner_without_facts_does_not_reuse_previous_completed_run(self):
        import os
        from loop import runtime

        _, thread = self.call("POST")
        directory = self.root / thread["id"]
        (directory / "events.jsonl").write_text(
            json.dumps(dict(seq=1, run_id="old", act="end", status="success")) + "\n"
        )
        self.assertEqual(
            self.call("GET", "/" + thread["id"] + "/progress")[1]["run"]["id"], "old"
        )
        runtime.register(directory, os.getpid())
        code, value = self.call("GET", "/" + thread["id"] + "/progress")
        self.assertEqual(code, 200, value)
        self.assertIsNone(value["run"])
        self.assertIsNone(value["summary"])
        self.assertTrue(value["currentRunPending"])

    def test_out_of_order_starts_fields_and_unknown_roles_keep_their_source_order(self):
        _, thread = self.call("POST")
        p = self.root / thread["id"] / "events.jsonl"
        rows = [
            dict(seq=20, act="end", status="success"),
            dict(
                seq=3,
                act="role_phase",
                role="executor",
                state="completed",
                attempt_id="a",
            ),
            dict(
                seq=1,
                act="role_phase",
                role="executor",
                state="running",
                attempt_id="a",
            ),
            dict(seq=10, act="end", status="failed"),
            dict(seq=8, act="user", text="后来的要求"),
            dict(seq=2, act="user", text="最早的目标"),
            dict(seq=18, act="verify", ok=True),
            dict(seq=5, act="verify", ok=False),
        ]
        p.write_text("".join(json.dumps(dict(row, run_id="r")) + "\n" for row in rows))
        code, value = self.call("GET", "/" + thread["id"] + "/progress")
        self.assertEqual(code, 200, value)
        run = value["run"]
        self.assertEqual(run["roles"]["executor"]["state"], "completed")
        self.assertEqual(run["roles"]["executor"]["attempts"], 1)
        self.assertEqual(run["roles"]["planner"]["state"], "unknown")
        self.assertEqual(run["roles"]["reviewer"]["state"], "unknown")
        self.assertEqual(run["outcome"], "success")
        self.assertEqual(run["goal"], "最早的目标")
        self.assertTrue(run["terminationCheck"]["ok"])

    def test_dead_owner_with_running_fact_is_unknown_not_active(self):
        _, thread = self.call("POST")
        directory = self.root / thread["id"]
        (directory / "runtime.json").write_text(
            json.dumps(
                dict(run_id="r", pid=999999999, identity="dead", state="running")
            )
        )
        (directory / "events.jsonl").write_text(
            json.dumps(
                dict(
                    seq=1,
                    run_id="r",
                    act="role_phase",
                    role="executor",
                    state="running",
                )
            )
            + "\n"
        )
        code, value = self.call("GET", "/" + thread["id"] + "/progress")
        self.assertEqual(code, 200, value)
        phase = value["run"]["roles"]["executor"]
        self.assertEqual(phase["state"], "unknown")
        self.assertEqual(phase["lastObservedState"], "running")
        self.assertFalse(value["runtime"]["active"])

    def test_progress_sources_reject_middle_rewrites_even_with_same_anchors(self):
        _, thread = self.call("POST")
        p = self.root / thread["id"] / "events.jsonl"
        role = json.dumps(
            dict(
                seq=2,
                run_id="r",
                act="role_phase",
                role="reviewer",
                state="completed",
                reason="x",
            )
        )
        original = (
            json.dumps(dict(seq=1, act="note", padding="x" * 5000))
            + "\n"
            + role
            + "\n"
            + json.dumps(dict(seq=3, act="note", padding="y" * 5000))
            + "\n"
        )
        p.write_text(original)
        self.assertEqual(
            self.call("GET", "/" + thread["id"] + "/progress")[1]["run"]["roles"][
                "reviewer"
            ]["state"],
            "completed",
        )
        changed = role.replace("completed", "failed").replace(
            '"reason": "x"', '"reason": "xxxx"'
        )
        self.assertEqual(len(role), len(changed))
        p.write_text(
            original.replace(role, changed) + json.dumps(dict(seq=4, act="note")) + "\n"
        )
        self.assertEqual(self.call("GET", "/" + thread["id"] + "/progress")[0], 409)
        self.assertEqual(
            self.call("GET", "/" + thread["id"] + "/progress")[1]["run"]["roles"][
                "reviewer"
            ]["state"],
            "failed",
        )

    def test_session_save_binds_resume_to_verified_owner_and_loop_ignores_foreign_token(
        self,
    ):
        import os
        from loop import runtime, loop as L
        from loop.session import Session
        from loop.provider import MockProvider
        from loop.tools import Registry

        _, thread = self.call("POST")
        directory = self.root / thread["id"]
        (directory / "session.json").write_text(
            json.dumps(dict(run_id="previous", status="success"))
        )
        owned = runtime.register(directory, os.getpid())
        session = Session(directory)
        session.save(status="success")
        self.assertEqual(session.load()["run_id"], owned["run_id"])
        (directory / "runtime.json").write_text(
            json.dumps(
                dict(run_id="foreign", pid=999999999, identity="dead", state="running")
            )
        )
        foreign = Session(directory)
        L.run(
            "hello",
            MockProvider([{"text": "done"}]),
            Registry(),
            lambda _: {"ok": True},
            session=foreign,
            max_turns=1,
        )
        events = [
            json.loads(line)
            for line in (directory / "events.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        self.assertTrue(all(e.get("run_id") != "foreign" for e in events))
        self.assertNotEqual(foreign.load()["run_id"], "foreign")
