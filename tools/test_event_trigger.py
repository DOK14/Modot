"""Tests for approval-expiry settlement, force-stop deletion, authority override, and generic event wakeup."""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from loop import agent_gateway, permissions, projects, runtime as RT, scheduled_tasks, workbench
from tools.test_conversations import ConversationFixture


SCHED_BASE = "/api/v2/scheduled-tasks"
EVENTS_TRIGGER = "/api/v2/events/trigger"


class EventTriggerAndScheduleFixTests(ConversationFixture, TestCase):
    def sched(self, method, path="", body=None, query=None):
        return workbench.handle(method, SCHED_BASE + path, query or {}, body or {}, self.sv)

    def create_plan(self, **overrides):
        prof = permissions.default_profile()
        body = {
            "title": "通用巡检计划",
            "instructions": "检查当前任务状态并汇报",
            "timing": {"frequency": "daily", "time": "09:00", "timezone": "Asia/Shanghai"},
            "target": {"projectId": None},
            "authority": {"mode": prof["mode"], "expectedRevision": prof["revision"]},
            "confirm": True,
        }
        body.update(overrides)
        code, plan = self.sched("POST", body=body)
        self.assertEqual(code, 201, plan)
        return plan

    def _insert_run(self, plan, **fields):
        record = dict(
            id="run" + os.urandom(14).hex(),
            planId=plan["id"],
            planRevision=plan["revision"],
            plan=plan,
            source="scheduled",
            scheduledAt=time.time() - 60,
            missedRunId=None,
            triggeredAt=time.time() - 60,
            startedAt=time.time() - 55,
            endedAt=None,
            conversationId=plan["conversationId"],
            runId="native-run-1",
            activeRunId="native-run-1",
            dispatchReceiptId="schedule_test",
            dispatchState="accepted",
            state="running",
            reasonCode=None,
            reason=None,
            execution=None,
        )
        record.update(fields)
        with scheduled_tasks._database(write=True) as db:
            db.execute(
                "INSERT INTO runs(id,plan_id,trigger_key,state,data) VALUES(?,?,?,?,?)",
                (record["id"], plan["id"], "test:" + record["id"], record["state"], json.dumps(record, ensure_ascii=False)),
            )
        return record

    def _write_exited_runtime(self, directory, *, run_id, state="waiting_approval", outcome="needs_human",
                              checkpoint_status="needs_human", task_id=None, checkpoint_extra=None):
        directory = Path(directory)
        rt_data = {
            "run_id": run_id,
            "pid": 99999999,
            "identity": "dead-proc-id",
            "phase": "finished",
            "state": state,
            "outcome": outcome,
            "started_at": time.time() - 30,
            "finished_at": time.time() - 5,
        }
        (directory / "runtime.json").write_text(json.dumps(rt_data), encoding="utf-8")
        session_data = {
            "run_id": run_id,
            "status": checkpoint_status,
            "taskInput": {"id": task_id or run_id},
        }
        if isinstance(checkpoint_extra, dict):
            session_data.update(checkpoint_extra)
        (directory / "session.json").write_text(json.dumps(session_data), encoding="utf-8")

    # ── 1. 审批超时自动结 failed (approval_expired) + 手动回复收敛 ──

    def test_approval_expired_in_db_settles_waiting_to_failed(self):
        plan = self.create_plan(title="审批超时自动结束")
        conv_dir = self.sv._resolve_sid(plan["conversationId"])
        run_id = "native-expired-db"
        self._write_exited_runtime(conv_dir, run_id=run_id, outcome="needs_human", checkpoint_status="needs_human")
        sched_run = self._insert_run(plan, runId=run_id, activeRunId=run_id, state="waiting")

        # 写入一条已过期的审批记录到 permissions 数据库
        permissions.freeze(run_id, plan["conversationId"])
        req_row = {
            "id": "req-expired-1",
            "runId": run_id,
            "sessionId": plan["conversationId"],
            "action": {"kind": "host-shell", "argv": ["echo", "hi"]},
            "fingerprint": "fp-exp-1",
            "revision": permissions.default_profile()["revision"],
            "mode": "ask",
            "createdAt": time.time() - 400,
            "expiresAt": time.time() - 10,
            "state": "pending",
            "reason": "等待批准",
            "reviewer": "human",
        }
        with permissions.database() as db:
            db.execute("INSERT INTO requests VALUES(?,?,?)", (req_row["id"], run_id, json.dumps(req_row)))

        scheduler = scheduled_tasks.Scheduler(self.sv)
        scheduler._observe(False)

        code, updated = self.sched("GET", f"/{plan['id']}/runs/{sched_run['id']}")
        self.assertEqual(code, 200)
        self.assertEqual(updated["state"], "failed")
        self.assertEqual(updated["reasonCode"], "approval_expired")
        self.assertIn("审批超时", updated["reason"])
        self.assertIsNotNone(updated["endedAt"])

    def test_approval_expired_in_events_jsonl_settles_to_failed(self):
        plan = self.create_plan(title="事件日志审批超时")
        conv_dir = self.sv._resolve_sid(plan["conversationId"])
        run_id = "native-expired-jsonl"
        self._write_exited_runtime(conv_dir, run_id=run_id, outcome="needs_human", checkpoint_status="needs_human")
        (conv_dir / "events.jsonl").write_text(
            json.dumps({"seq": 1, "run_id": run_id, "act": "needs_human", "code": "approval_expired", "why": "超时"}) + "\n",
            encoding="utf-8",
        )
        sched_run = self._insert_run(plan, runId=run_id, activeRunId=run_id, state="running")

        scheduler = scheduled_tasks.Scheduler(self.sv)
        scheduler._observe(False)

        _, updated = self.sched("GET", f"/{plan['id']}/runs/{sched_run['id']}")
        self.assertEqual(updated["state"], "failed")
        self.assertEqual(updated["reasonCode"], "approval_expired")

    def test_manual_followup_reply_converges_waiting_run_without_unknown_lock(self):
        plan = self.create_plan(title="手动回复收敛测试")
        conv_dir = self.sv._resolve_sid(plan["conversationId"])

        # 原定时运行处于 waiting，随后用户在关联会话手动回复并完成新轮次 native-followup-ok
        sched_run = self._insert_run(plan, runId="native-old-1", activeRunId="native-old-1", state="waiting")
        self._write_exited_runtime(
            conv_dir,
            run_id="native-followup-ok",
            state="completed",
            outcome="success",
            checkpoint_status="success",
            task_id="manual-task-2",
        )

        scheduler = scheduled_tasks.Scheduler(self.sv)
        scheduler._observe(False)

        _, updated = self.sched("GET", f"/{plan['id']}/runs/{sched_run['id']}")
        self.assertEqual(updated["state"], "completed", updated)
        self.assertIsNotNone(updated["endedAt"])

        # 若后续回复失败，也收敛为 failed 而不是 unknown
        sched_run_fail = self._insert_run(plan, runId="native-old-2", activeRunId="native-old-2", state="waiting")
        self._write_exited_runtime(
            conv_dir,
            run_id="native-followup-err",
            state="failed",
            outcome="error",
            checkpoint_status="error",
            task_id="manual-task-3",
        )
        scheduler._observe(False)
        _, updated_fail = self.sched("GET", f"/{plan['id']}/runs/{sched_run_fail['id']}")
        self.assertEqual(updated_fail["state"], "failed", updated_fail)
        self.assertEqual(updated_fail["reasonCode"], "followup_failed")

    # ── 2. 删除自动清理僵尸 waiting、forceStop=True 强停删除与 dismiss-waiting ──

    def test_delete_auto_clears_inactive_zombie_waiting_and_unknown(self):
        plan = self.create_plan(title="僵尸等待自动放行删除")
        conv_dir = self.sv._resolve_sid(plan["conversationId"])
        self._write_exited_runtime(conv_dir, run_id="dead-wait-1", outcome="needs_human", checkpoint_status="needs_human")
        self._insert_run(plan, runId="dead-wait-1", activeRunId="dead-wait-1", state="waiting")
        self._insert_run(plan, runId="dead-unk-2", activeRunId="dead-unk-2", state="unknown")

        # 普通删除（forceStop=False）应自动结算非活跃僵尸记录并删除成功
        code, res = self.sched("POST", f"/{plan['id']}/delete", {
            "confirm": True,
            "expectedRevision": plan["revision"],
            "deleteConversation": True,
        })
        self.assertEqual(code, 200, res)
        self.assertTrue(res["ok"])
        self.assertTrue(res["conversationDeleted"])
        self.assertNotIn(plan["conversationId"], workbench.registry()["threads"])

    def test_force_stop_deletes_active_running_plan_cleanly(self):
        plan = self.create_plan(title="强停删除活跃计划")
        conv_id = plan["conversationId"]
        conv_dir = self.sv._resolve_sid(conv_id)
        # 注册当前进程 PID 模拟正在活跃运行
        RT.register(conv_dir, os.getpid())
        self._insert_run(plan, runId=RT.read(conv_dir)["run_id"], activeRunId=RT.read(conv_dir)["run_id"], state="running")
        self._insert_run(plan, state="queued", dispatchState="queued", runId=None, activeRunId=None)

        # forceStop=False 必须保持返回 409 schedule_active_run
        code_block, err_block = self.sched("POST", f"/{plan['id']}/delete", {
            "confirm": True,
            "expectedRevision": plan["revision"],
            "deleteConversation": True,
        })
        self.assertEqual((code_block, err_block.get("code")), (409, "schedule_active_run"))

        # 当调用 stop 时，模拟子进程在收到停止指令后退出（把 runtime.json 改成已退出 PID）
        stop_called = []
        orig_conv_route = workbench.conversation_route

        def intercept_stop(method, parts, q, b, sv, **kw):
            if method == "POST" and parts[-1] == "stop":
                stop_called.append((parts[2], b))
                self._write_exited_runtime(conv_dir, run_id=RT.read(conv_dir).get("run_id", "r"),
                                           state="interrupted", outcome="paused", checkpoint_status="paused")
                return 200, {"ok": True, "state": "stopping"}
            return orig_conv_route(method, parts, q, b, sv, **kw)

        with patch.object(workbench, "conversation_route", side_effect=intercept_stop):
            code_force, res_force = self.sched("POST", f"/{plan['id']}/delete", {
                "confirm": True,
                "expectedRevision": plan["revision"],
                "deleteConversation": True,
                "forceStop": True,
            })
        self.assertEqual(code_force, 200, res_force)
        self.assertTrue(res_force["ok"])
        self.assertTrue(res_force["conversationDeleted"])
        self.assertEqual(len(stop_called), 1)
        self.assertEqual(stop_called[0][0], conv_id)
        self.assertNotIn(conv_id, workbench.registry()["threads"])
        self.assertEqual(self.sched("GET", f"/{plan['id']}")[0], 404)

    def test_dismiss_waiting_and_conversation_scheduled_waiting_surface(self):
        plan = self.create_plan(title="一键结束等待测试")
        conv_id = plan["conversationId"]
        conv_dir = self.sv._resolve_sid(conv_id)
        self._write_exited_runtime(conv_dir, run_id="wait-r1", outcome="needs_human", checkpoint_status="needs_human")
        sched_run = self._insert_run(
            plan,
            runId="wait-r1",
            activeRunId="wait-r1",
            state="waiting",
            reasonCode="response_required",
            reason="请在关联会话继续",
        )

        # 会话列表和单会话接口均透出 scheduledWaiting
        code_list, listing = self.call("GET")
        self.assertEqual(code_list, 200)
        row = next(t for t in listing["threads"] if t["id"] == conv_id)
        self.assertEqual(row["scheduledWaiting"], {
            "planId": plan["id"],
            "runId": sched_run["id"],
            "activeRunId": "wait-r1",
            "reasonCode": "response_required",
            "reason": "请在关联会话继续",
        })

        code_single, detail = self.call("GET", f"/{conv_id}")
        self.assertEqual(code_single, 200, detail)
        self.assertEqual(detail["scheduledWaiting"], row["scheduledWaiting"])

        # 一键结束本次等待
        code_dismiss, dismissed = self.sched("POST", f"/{plan['id']}/dismiss-waiting", {})
        self.assertEqual(code_dismiss, 200, dismissed)
        self.assertEqual(dismissed, {"ok": True, "dismissed": 1})

        # 运行已结为 stopped，scheduledWaiting 变回 null
        _, run_after = self.sched("GET", f"/{plan['id']}/runs/{sched_run['id']}")
        self.assertEqual(run_after["state"], "stopped")
        self.assertEqual(run_after["reasonCode"], "user_stopped")
        _, detail_after = self.call("GET", f"/{conv_id}")
        self.assertIsNone(detail_after["scheduledWaiting"])

        # 重复调用幂等返回 dismissed: 0
        self.assertEqual(self.sched("POST", f"/{plan['id']}/dismiss-waiting", {}), (200, {"ok": True, "dismissed": 0}))

        # 若进程仍在活跃运行（例如实时等待审批），dismiss-waiting 应拒绝 409 schedule_active_run
        RT.register(conv_dir, os.getpid())
        live_run_id = RT.read(conv_dir)["run_id"]
        self._insert_run(plan, runId=live_run_id, activeRunId=live_run_id, state="waiting")
        c_busy, e_busy = self.sched("POST", f"/{plan['id']}/dismiss-waiting", {})
        self.assertEqual((c_busy, e_busy["code"]), (409, "schedule_active_run"))
        # 活跃状态下 scheduledWaiting 为 None（仅进程已退的等待态露出「结束本次等待」）
        _, detail_live = self.call("GET", f"/{conv_id}")
        self.assertIsNone(detail_live["scheduledWaiting"])

    # ── 3. 审批卡修改权限上限（authority override）校验与生效 ──

    def _run_agent_create_with_decision(self, cid, args, decision_payload, *, use_requests_alias=False):
        run_id = "run-create-" + os.urandom(4).hex()
        permissions.freeze(run_id, cid)
        body = dict(
            operation="schedule-create",
            context=dict(sessionId=cid, runId=run_id, actionId="act-" + run_id,
                         tool="create_scheduled_task", nativeExecutor=True, role="executor"),
            args=args,
        )
        seen = {}
        done = threading.Event()

        def responder():
            deadline = time.time() + 5.0
            while time.time() < deadline and not done.is_set():
                rows = permissions.listing(session=cid)
                pending = [r for r in rows if r["runId"] == run_id and r["state"] == "pending"]
                if pending:
                    req = pending[0]
                    seen["request"] = req
                    payload = dict(decision="allow", fingerprint=req["fingerprint"], **decision_payload)
                    route_parts = ["requests", req["id"], "decide"] if use_requests_alias else [req["id"]]
                    try:
                        seen["decide_result"] = permissions.route("POST", route_parts, payload)
                    except workbench.Problem as err:
                        seen["decide_error"] = (err.status, err.code, err.message)
                        # 拒绝以便主线程快速退出等待
                        permissions.route("POST", [req["id"]], {"decision": "deny", "fingerprint": req["fingerprint"]})
                    return
                time.sleep(0.02)

        worker = threading.Thread(target=responder, daemon=True)
        worker.start()
        try:
            res = agent_gateway.dispatch(cid, body, lambda: None, self.sv)
        finally:
            done.set()
            worker.join(timeout=2)
        return res, seen

    def test_approval_authority_override_validation_and_application(self):
        prof = permissions.default_profile()
        permissions.change_preset({"mode": "full", "expectedRevision": prof["revision"], "confirm": True})

        _, chat = self.call("POST", body={"title": "权限覆盖测试会话"})
        cid = chat["id"]

        # 1. 非法 overrides.authority 枚举 / 多余字段均在 decide 阶段被 400 拦截
        for bad_overrides in (
            {"authority": {"mode": "root", "write": False, "execute": False}},
            {"authority": {"mode": "auto", "write": "yes", "execute": False}},
            {"authority": {"mode": "auto", "write": False, "execute": False, "extra": True}},
            {"authority": {"mode": "auto"}},
            {"unknownField": 1},
        ):
            with self.assertRaises(workbench.Problem):
                self._run_agent_create_with_decision(
                    cid,
                    dict(title="非法覆盖测试", instructions="测试校验", frequency="daily", time="10:00", timezone="UTC", mode="ask"),
                    {"overrides": bad_overrides},
                    use_requests_alias=True,
                )
            # 直接对 permissions.decide 断言返回 400
            with self.assertRaises(workbench.Problem) as err_ctx:
                permissions.decide("nonexistent", {"decision": "allow", "fingerprint": "x", "overrides": bad_overrides})
            self.assertEqual(err_ctx.exception.status, 400)

        # 2. 无项目普通会话：审批卡 action 包含 hasProject=False；即使用户传入 write=True/execute=True，也安全收紧为 False 且保留 mode="auto"
        res_ordinary, seen_ord = self._run_agent_create_with_decision(
            cid,
            dict(title="无项目权限改档", instructions="汇总记录", frequency="daily", time="10:00", timezone="Asia/Shanghai", mode="ask"),
            {"overrides": {"authority": {"mode": "auto", "write": True, "execute": True}}},
            use_requests_alias=True,
        )
        self.assertTrue(res_ordinary["ok"])
        self.assertIs(seen_ord["request"]["action"]["hasProject"], False)
        self.assertEqual(res_ordinary["authority"], {"mode": "auto", "write": False, "execute": False})
        self.assertEqual(res_ordinary["plan"]["authority"], {"mode": "auto", "write": False, "execute": False})
        self.assertTrue(res_ordinary["authorityOverridden"])

        # 3. 绑定项目目录且项目有写入/执行授权：hasProject=True，审批卡修改 write=True 生效
        proj_dir = self.root / "demo-project"
        proj_dir.mkdir()
        st_p, proj = workbench.handle("POST", "/api/v2/projects", {}, {"path": str(proj_dir), "confirm": True}, self.sv)
        self.assertEqual(st_p, 200, proj)
        res_id = proj["folderResourceId"]
        # 为项目目录授予 write/execute
        def grant_rw(data):
            data["projects"][proj["id"]]["resources"][res_id]["write"] = True
            data["projects"][proj["id"]]["resources"][res_id]["execute"] = True
        workbench.change_registry(grant_rw)

        res_proj, seen_proj = self._run_agent_create_with_decision(
            cid,
            dict(
                title="项目权限改档",
                instructions="执行代码检查",
                frequency="daily",
                time="11:00",
                timezone="Asia/Shanghai",
                target_scope="project",
                project_id=proj["id"],
                mode="ask",
                write=False,
                execute=False,
            ),
            {"overrides": {"authority": {"mode": "auto", "write": True, "execute": False}}},
        )
        self.assertTrue(res_proj["ok"])
        self.assertIs(seen_proj["request"]["action"]["hasProject"], True)
        self.assertEqual(res_proj["authority"], {"mode": "auto", "write": True, "execute": False})
        self.assertTrue(res_proj["authorityOverridden"])

        # 4. 非 scheduled-task-create 审批不允许传 authority 覆盖 -> 400
        with permissions.database() as db:
            db.execute("INSERT INTO requests VALUES(?,?,?)", (
                "req-shell-1", "run-s", json.dumps({
                    "id": "req-shell-1", "runId": "run-s", "sessionId": cid,
                    "action": {"kind": "host-shell", "argv": ["echo", "1"]},
                    "fingerprint": "fp-shell", "revision": permissions.default_profile()["revision"],
                    "mode": "ask", "createdAt": time.time(), "expiresAt": time.time() + 120,
                    "state": "pending", "reason": "等待批准", "reviewer": "human",
                }),
            ))
        with self.assertRaises(workbench.Problem) as wrong_kind_err:
            permissions.route("POST", ["req-shell-1"], {
                "decision": "allow",
                "fingerprint": "fp-shell",
                "overrides": {"authority": {"mode": "auto", "write": False, "execute": False}},
            })
        self.assertEqual(wrong_kind_err.exception.status, 400)

        # 5. 同时覆盖 modelProfileId 与 authority 时互不覆写，双双生效
        models_file = self.root / "models.json"
        models_file.write_text(json.dumps({
            "version": 1, "main": "p1", "review": "", "plan": "", "vision": "", "atlas": "",
            "profiles": [
                {"id": "p1", "name": "Main", "base_url": "https://api.example.invalid/v1", "api_key": "sk-test-1", "model": "model-a"},
                {"id": "p2", "name": "Light", "base_url": "https://api.example.invalid/v1", "api_key": "sk-test-2", "model": "model-b"},
            ],
        }), encoding="utf-8")
        with patch.dict(os.environ, {"HARNESS_MODELS": str(models_file)}, clear=False):
            res_both, _ = self._run_agent_create_with_decision(
                cid,
                dict(title="模型与权限双改", instructions="执行汇总", frequency="event", event_topic="report.ready", mode="ask"),
                {"overrides": {"modelProfileId": "p2", "authority": {"mode": "auto", "write": False, "execute": False}}},
            )
            self.assertTrue(res_both["ok"])
            self.assertEqual(res_both["plan"]["modelProfileId"], "p2")
            self.assertEqual(res_both["authority"], {"mode": "auto", "write": False, "execute": False})
            self.assertTrue(res_both["authorityOverridden"])

        # 6. 全局档位为 ask 且发起会话也为 ask 时：
        #    (a) 模型主动提案 mode="full" 仍在弹窗前被 403 schedule_authority_exceeded 拦截；
        #    (b) 用户本人在强制 human_only 审批卡上显式把权限上调到 full，应允许独立生效（independent=True）。
        prof_now = permissions.default_profile()
        permissions.change_preset({"mode": "ask", "expectedRevision": prof_now["revision"]})
        _, ask_chat = self.call("POST", body={"title": "低权发起会话"})
        cid_ask = ask_chat["id"]
        self.assertEqual(permissions.profile(cid_ask)["mode"], "ask")
        with self.assertRaises(workbench.Problem) as agent_over_err:
            agent_gateway.dispatch(
                cid_ask,
                dict(
                    operation="schedule-create",
                    context=dict(
                        sessionId=cid_ask,
                        runId="run-agent-over",
                        actionId="act-agent-over",
                        tool="create_scheduled_task",
                        nativeExecutor=True,
                        role="executor",
                    ),
                    args=dict(
                        title="模型越权提案",
                        instructions="未获授权尝试提权",
                        frequency="daily",
                        time="12:00",
                        timezone="UTC",
                        mode="full",
                    ),
                ),
                lambda: None,
                self.sv,
            )
        self.assertEqual((agent_over_err.exception.status, agent_over_err.exception.code), (403, "schedule_authority_exceeded"))

        res_indep, _ = self._run_agent_create_with_decision(
            cid_ask,
            dict(title="人工审批独立提权", instructions="测试独立权限上限", frequency="daily", time="12:00", timezone="UTC", mode="ask"),
            {"overrides": {"authority": {"mode": "full", "write": False, "execute": False}}},
        )
        self.assertTrue(res_indep["ok"])
        self.assertEqual(
            res_indep["authority"],
            {"mode": "full", "write": False, "execute": False, "independent": True},
        )
        self.assertTrue(res_indep["authorityOverridden"])

    def test_independent_scheduled_authority_creation_edit_and_runtime_execution(self):
        from loop import permissions, scheduled_execution, scheduled_tasks, workbench

        # 1. 全局默认权限设为 ask
        prof0 = permissions.default_profile()
        permissions.change_preset({"mode": "ask", "expectedRevision": prof0["revision"]})
        self.assertEqual(permissions.default_profile()["mode"], "ask")

        # 2. 发起会话切到 full：模型省略 mode 时默认继承当前会话的 full + independent=True
        status, chat = self.call("POST", body={"title": "高权限主会话"})
        self.assertEqual(status, 200, chat)
        cid = chat["id"]
        chat_prof = permissions.profile(cid)
        permissions.change_preset({"mode": "full", "confirm": True, "expectedRevision": chat_prof["revision"]}, session=cid)
        self.assertEqual(permissions.profile(cid)["mode"], "full")

        res_inherit, seen_inherit = self._run_agent_create_with_decision(
            cid,
            dict(title="继承会话全权计划", instructions="自动巡检并派发", frequency="event", event_topic="batch.done"),
            {},
        )
        self.assertTrue(res_inherit["ok"])
        self.assertEqual(seen_inherit["request"]["action"]["authority"]["mode"], "full")
        self.assertEqual(
            res_inherit["authority"],
            {"mode": "full", "write": False, "execute": False, "independent": True},
        )

        # 3. 计划表单 API：不带 independent=True 时全局 ask 仍 403；显式带 independent=True 放行保存
        rev = permissions.default_profile()["revision"]
        code_reject, err_reject = self.sched("POST", body={
            "title": "未声明独立上限",
            "instructions": "test",
            "timing": {"frequency": "event"},
            "target": {"projectId": None},
            "authority": {"mode": "full", "expectedRevision": rev, "write": False, "execute": False},
            "confirm": True,
        })
        self.assertEqual((code_reject, err_reject["code"]), (403, "schedule_authority_exceeded"))

        code_ok, indep_plan = self.sched("POST", body={
            "title": "独立全权定时计划",
            "instructions": "无人值守执行受控宿主写操作",
            "timing": {"frequency": "event", "eventTopic": "night.job"},
            "target": {"projectId": None},
            "authority": {"mode": "full", "expectedRevision": rev, "write": False, "execute": False, "independent": True},
            "confirm": True,
        })
        self.assertEqual(code_ok, 201, indep_plan)
        self.assertEqual(indep_plan["authority"]["mode"], "full")
        self.assertTrue(indep_plan["authority"].get("independent"))

        # 4. 真正半夜运行时（全局默认仍为 ask）：
        #    prepare() + freeze() + profile() 均保持 full，非破坏性回环宿主写操作免弹窗直通，破坏性操作仍强拦！
        record = {"id": "runindep000000000000000000000001", "plan": indep_plan}
        ident, _, _, execution = scheduled_execution.prepare(record, indep_plan["conversationId"], self.sv)
        self.assertEqual(execution["authority"]["mode"], "full")
        self.assertTrue(execution["authority"].get("independent"))
        self.assertEqual(permissions.profile(ident)["mode"], "full")

        frozen = permissions.freeze("exec-run-indep-1", ident)
        self.assertEqual(frozen["mode"], "full")
        self.assertEqual(frozen["parentCeiling"], "full")
        with patch("loop.tools.current_call", return_value={"sessionId": ident, "runId": "exec-run-indep-1", "actionId": "act-mcp-write"}):
            self.assertEqual(permissions.effective_mode(), "full")
            # 非破坏性回环宿主 MCP 写操作（human_only=False）应直接返回 None，不弹审批卡！
            grant = permissions.authorize(
                {
                    "kind": "remote-plugin",
                    "pluginId": "local-host",
                    "server": "host-ops",
                    "tool": "dispatch_batch",
                    "loopback": True,
                    "hostTrusted": True,
                    "readonly": False,
                    "destructive": False,
                },
                human_only=False,
            )
            self.assertIsNone(grant)
            self.assertEqual(permissions.listing(session=ident), [])

        # 5. 编辑已有 ask 计划升级为 independent full，空闲时立即同步 thread["scheduledRun"]["authority"]
        ask_plan = self.create_plan(
            title="旧低权计划升级",
            timing={"frequency": "event"},
            authority={"mode": "ask", "expectedRevision": permissions.default_profile()["revision"], "write": False, "execute": False},
        )
        self.assertEqual(permissions.profile(ask_plan["conversationId"])["mode"], "ask")
        code_upd, updated = self.sched("POST", f"/{ask_plan['id']}", body={
            "title": ask_plan["title"],
            "instructions": ask_plan["instructions"],
            "timing": ask_plan["timing"],
            "target": {"projectId": None},
            "authority": {
                "mode": "full",
                "expectedRevision": permissions.default_profile()["revision"],
                "write": False,
                "execute": False,
                "independent": True,
            },
            "expectedRevision": ask_plan["revision"],
            "confirm": True,
        })
        self.assertEqual(code_upd, 200, updated)
        self.assertEqual(permissions.profile(ask_plan["conversationId"])["mode"], "full")

    # ── 4. frequency == "event" 计划创建、时序隔离与 Agent 创建 ──

    def test_event_frequency_plan_creation_summary_and_no_clock_trigger(self):
        plan_topic = self.create_plan(
            title="构建完成自动汇总",
            timing={"frequency": "event", "eventTopic": "build.finished"},
        )
        self.assertIsNone(plan_topic["nextRunAt"])
        self.assertEqual(plan_topic["timing"]["frequency"], "event")
        self.assertEqual(plan_topic["timing"]["eventTopic"], "build.finished")
        self.assertNotIn("time", plan_topic["timing"])
        self.assertEqual(scheduled_tasks._format_timing_summary(plan_topic["timing"]), "事件触发 · build.finished")

        plan_manual_only = self.create_plan(
            title="仅按计划ID触发",
            timing={"frequency": "event"},
        )
        self.assertIsNone(plan_manual_only["nextRunAt"])
        self.assertEqual(scheduled_tasks._format_timing_summary(plan_manual_only["timing"]), "仅外部事件/手动触发")

        # 暂停再启用事件计划应成功且 nextRunAt 保持 None
        c1, paused = self.sched("POST", f"/{plan_topic['id']}/enabled", {"enabled": False, "expectedRevision": 1})
        self.assertEqual((c1, paused["enabled"], paused["nextRunAt"]), (200, False, None))
        c2, resumed = self.sched("POST", f"/{plan_topic['id']}/enabled", {"enabled": True, "expectedRevision": 2})
        self.assertEqual((c2, resumed["enabled"], resumed["nextRunAt"]), (200, True, None))

        # 时钟轮询 _claim_due 永不触发事件型计划
        scheduler = scheduled_tasks.Scheduler(self.sv)
        scheduler._claim_due(time.time() + 999999)
        self.assertEqual(self.sched("GET", f"/{plan_topic['id']}/runs")[1]["runs"], [])

        # 非法 eventTopic 拒绝 400
        bad_code, bad_err = self.sched("POST", body={
            "title": "非法主题",
            "instructions": "test",
            "timing": {"frequency": "event", "eventTopic": "bad topic with spaces!"},
            "target": {"projectId": None},
            "authority": {"mode": "ask", "expectedRevision": permissions.default_profile()["revision"]},
            "confirm": True,
        })
        self.assertEqual((bad_code, bad_err["code"]), (400, "invalid_schedule"))

        # Agent 创建 frequency="event" + event_topic 计划（无须 time）
        _, chat = self.call("POST", body={"title": "创建事件计划会话"})
        res_evt, seen_evt = self._run_agent_create_with_decision(
            chat["id"],
            dict(
                title="Agent事件计划",
                instructions="收到批处理完成后整理报告",
                frequency="event",
                event_topic="batch.completed",
            ),
            {},
        )
        self.assertTrue(res_evt["ok"])
        self.assertEqual(res_evt["plan"]["timing"]["frequency"], "event")
        self.assertEqual(res_evt["plan"]["timing"]["eventTopic"], "batch.completed")
        self.assertEqual(seen_evt["request"]["action"]["timingSummary"], "事件触发 · batch.completed")

    # ── 5. POST /api/v2/events/trigger 三路路由、幂等去重、排队与单计划快捷触发 ──

    def _mock_plan_launcher(self, captured):
        self.sv.PROCS = {}

        def launch(directory, text, **options):
            captured.append({"dir": directory.name, "text": text, "options": options})
            RT.register(directory, os.getpid())
            return 200, {"pid": os.getpid()}

        return patch.object(self.sv, "_continue", side_effect=launch)

    def test_events_trigger_three_routes_idempotency_and_zombie_cleanup(self):
        # 校验：三者皆缺 -> 400；非法 payload / 超 32KiB -> 400
        self.assertEqual(workbench.handle("POST", EVENTS_TRIGGER, {}, {}, self.sv)[0], 400)
        self.assertEqual(
            workbench.handle("POST", EVENTS_TRIGGER, {}, {"event": "task.done", "payload": "not-json-obj"}, self.sv)[0],
            400,
        )
        self.assertEqual(
            workbench.handle("POST", EVENTS_TRIGGER, {}, {"event": "task.done", "payload": {"big": "x" * 34000}}, self.sv)[0],
            400,
        )

        # 路由 1：按 planId 触发 + 自动清理僵尸 waiting 不误报 overlap + 校验结构化块与 source="event"
        plan1 = self.create_plan(title="外部触发单计划", timing={"frequency": "event", "eventTopic": "job.done"})
        conv1_dir = self.sv._resolve_sid(plan1["conversationId"])
        self._write_exited_runtime(conv1_dir, run_id="zombie-r1", outcome="needs_human", checkpoint_status="needs_human")
        zombie_run = self._insert_run(plan1, runId="zombie-r1", activeRunId="zombie-r1", state="waiting")

        captured = []
        with self._mock_plan_launcher(captured):
            code, resp = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                "event": "job.done",
                "eventId": "evt-plan-001",
                "source": "ci-runner",
                "planId": plan1["id"],
                "message": "构建任务已全部完成",
                "payload": {"buildNumber": 42, "status": "passed"},
            }, self.sv)
        self.assertEqual(code, 200, resp)
        self.assertTrue(resp["ok"])
        self.assertFalse(resp["deduplicated"])
        self.assertEqual(resp["eventId"], "evt-plan-001")
        self.assertEqual(len(resp["dispatched"]), 1)
        item = resp["dispatched"][0]
        self.assertEqual(item["kind"], "plan")
        self.assertEqual(item["targetId"], plan1["id"])
        self.assertEqual(item["state"], "running")
        self.assertTrue(item.get("runId"))
        self.assertTrue(item.get("scheduledRunId"))
        self.assertEqual(len(captured), 1)
        sent_text = captured[0]["text"]
        self.assertIn("[外部事件触发]", sent_text)
        self.assertIn("event: job.done", sent_text)
        self.assertIn("source: ci-runner", sent_text)
        self.assertIn("eventId: evt-plan-001", sent_text)
        self.assertIn("构建任务已全部完成", sent_text)
        self.assertIn('"buildNumber": 42', sent_text)
        self.assertIn(plan1["instructions"], sent_text)

        # 原僵尸 waiting 已被自动结为 stopped；新运行 source == "event"
        _, old_after = self.sched("GET", f"/{plan1['id']}/runs/{zombie_run['id']}")
        self.assertEqual(old_after["state"], "stopped")
        _, new_run = self.sched("GET", f"/{plan1['id']}/runs/{item['scheduledRunId']}")
        self.assertEqual(new_run["source"], "event")

        # 幂等去重：同 eventId 再次调用返回 deduplicated=True 且绝不二次派发
        with self._mock_plan_launcher(captured):
            code_dup, resp_dup = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                "event": "job.done",
                "eventId": "evt-plan-001",
                "planId": plan1["id"],
            }, self.sv)
        self.assertEqual(code_dup, 200, resp_dup)
        self.assertTrue(resp_dup["deduplicated"])
        self.assertEqual(resp_dup["dispatched"], resp["dispatched"])
        self.assertEqual(len(captured), 1)

        # 路由 3：按 event 主题广播（仅命中 enabled=True 且 frequency="event" 且 eventTopic 匹配的计划）
        plan_a = self.create_plan(title="订阅者A", timing={"frequency": "event", "eventTopic": "batch.completed"})
        plan_b = self.create_plan(title="订阅者B", timing={"frequency": "event", "eventTopic": "batch.completed"})
        plan_disabled = self.create_plan(
            title="已暂停订阅者",
            timing={"frequency": "event", "eventTopic": "batch.completed"},
            enabled=False,
        )
        plan_other = self.create_plan(title="其他主题", timing={"frequency": "event", "eventTopic": "other.topic"})
        self.create_plan(title="定时计划非事件")

        broadcast_captured = []
        with self._mock_plan_launcher(broadcast_captured):
            code_bc, resp_bc = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                "event": "batch.completed",
                "eventId": "evt-broadcast-1",
                "source": "scheduler-hook",
                "payload": {"count": 10},
            }, self.sv)
        self.assertEqual(code_bc, 200, resp_bc)
        self.assertEqual(len(resp_bc["dispatched"]), 2)
        dispatched_targets = {d["targetId"] for d in resp_bc["dispatched"]}
        self.assertEqual(dispatched_targets, {plan_a["id"], plan_b["id"]})
        self.assertNotIn(plan_disabled["id"], dispatched_targets)
        self.assertNotIn(plan_other["id"], dispatched_targets)
        self.assertEqual(len(broadcast_captured), 2)

        # 快捷接口 POST /api/v2/scheduled-tasks/<planId>/trigger 复用同一幂等表
        plan_short = self.create_plan(title="快捷触发计划", timing={"frequency": "event", "eventTopic": "deploy.ready"})
        short_captured = []
        with self._mock_plan_launcher(short_captured):
            c_s1, r_s1 = self.sched("POST", f"/{plan_short['id']}/trigger", {
                "eventId": "evt-shortcut-1",
                "source": "pipeline",
                "message": "制品已就绪",
                "payload": {"tag": "v1.2.3"},
            })
            c_s2, r_s2 = self.sched("POST", f"/{plan_short['id']}/trigger", {
                "eventId": "evt-shortcut-1",
            })
        self.assertEqual(c_s1, 200, r_s1)
        self.assertEqual(r_s1["event"], "deploy.ready")
        self.assertFalse(r_s1["deduplicated"])
        self.assertEqual(c_s2, 200, r_s2)
        self.assertTrue(r_s2["deduplicated"])
        self.assertEqual(len(short_captured), 1)
        self.assertIn("deploy.ready", short_captured[0]["text"])
        self.assertIn('"tag": "v1.2.3"', short_captured[0]["text"])

    def test_events_trigger_conversation_idle_running_queue_and_guards(self):
        _, chat = self.call("POST", body={"title": "事件唤醒目标会话"})
        cid = chat["id"]

        # 1. 空闲会话立刻启动并注入 [外部事件唤醒] 块
        sent_calls = []

        def fake_continue(directory, text, **kwargs):
            sent_calls.append((directory.name, text, kwargs))
            RT.register(directory, os.getpid())
            return 200, {"pid": os.getpid()}

        with patch.object(self.sv, "_continue", side_effect=fake_continue):
            code1, r1 = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                "conversationId": cid,
                "event": "task.finished",
                "eventId": "evt-conv-idle-1",
                "source": "worker",
                "message": "异步计算完成",
                "payload": {"rows": 128},
            }, self.sv)
        self.assertEqual(code1, 200, r1)
        self.assertEqual(r1["dispatched"][0]["kind"], "conversation")
        self.assertEqual(r1["dispatched"][0]["targetId"], cid)
        self.assertFalse(r1["dispatched"][0]["queued"])
        self.assertEqual(r1["dispatched"][0]["state"], "running")
        self.assertEqual(len(sent_calls), 1)
        self.assertIn("[外部事件唤醒]", sent_calls[0][1])
        self.assertIn("event: task.finished", sent_calls[0][1])
        self.assertIn('"rows": 128', sent_calls[0][1])

        # 2. 运行中会话按默认 mode="queued" 排队，绝不丢事件
        queued_calls = []

        class FakeProc:
            pid = os.getpid()

        self.sv._active_proc = lambda d: FakeProc() if d.name == cid else None
        self.sv._queue_pending = lambda d, proc, kind, req: (queued_calls.append((d.name, kind, req)) or True)
        code2, r2 = workbench.handle("POST", EVENTS_TRIGGER, {}, {
            "conversationId": cid,
            "event": "task.followup",
            "eventId": "evt-conv-busy-2",
            "message": "第二批数据到达",
            "payload": {"batch": 2},
        }, self.sv)
        self.assertEqual(code2, 200, r2)
        self.assertTrue(r2["dispatched"][0]["queued"])
        self.assertEqual(r2["dispatched"][0]["state"], "queued")
        self.assertEqual(len(queued_calls), 1)
        self.assertEqual(queued_calls[0][1], "say")
        self.assertIn("[外部事件唤醒]", queued_calls[0][2]["text"])
        self.assertIn('"batch": 2', queued_calls[0][2]["text"])

        # 3. 归档 / 只读 / 子任务会话拒绝唤醒
        _, arch = self.call("POST", body={"title": "已归档会话"})
        workbench.change_registry(lambda d: d["threads"][arch["id"]].update(archived=True))
        c_arch, e_arch = workbench.handle("POST", EVENTS_TRIGGER, {}, {"conversationId": arch["id"]}, self.sv)
        self.assertEqual((c_arch, e_arch["code"]), (409, "archived_conversation"))

        _, ro = self.call("POST", body={"title": "只读会话"})
        workbench.change_registry(lambda d: d["threads"][ro["id"]].update(readonlyEvidence=True))
        c_ro, e_ro = workbench.handle("POST", EVENTS_TRIGGER, {}, {"conversationId": ro["id"]}, self.sv)
        self.assertEqual((c_ro, e_ro["code"]), (403, "readonly_question"))

        _, sub = self.call("POST", body={"title": "子任务会话"})
        workbench.change_registry(lambda d: d["threads"][sub["id"]].update(subtaskOf={"parentId": cid, "runId": "r"}))
        c_sub, e_sub = workbench.handle("POST", EVENTS_TRIGGER, {}, {"conversationId": sub["id"]}, self.sv)
        self.assertEqual((c_sub, e_sub["code"]), (403, "managed_child"))

    def test_event_idempotency_concurrency_and_table_pruning(self):
        plan = self.create_plan(title="并发去重计划", timing={"frequency": "event", "eventTopic": "sync.done"})
        captured = []
        with self._mock_plan_launcher(captured):
            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [
                    pool.submit(
                        workbench.handle,
                        "POST",
                        EVENTS_TRIGGER,
                        {},
                        {"event": "sync.done", "eventId": "evt-concurrent-same", "planId": plan["id"]},
                        self.sv,
                    )
                    for _ in range(4)
                ]
                results = [f.result(timeout=10) for f in futs]
        self.assertTrue(all(code == 200 for code, _ in results), results)
        self.assertEqual(len(captured), 1)
        self.assertEqual(sum(1 for _, body in results if not body["deduplicated"]), 1)
        self.assertEqual(sum(1 for _, body in results if body["deduplicated"]), 3)

        # 验证 event_triggers 表定期裁剪上限
        with patch.object(scheduled_tasks, "EVENT_TRIGGERS_MAX_ROWS", 5):
            for i in range(8):
                c, _ = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                    "event": "unmatched.topic",
                    "eventId": f"evt-prune-{i}",
                }, self.sv)
                self.assertEqual(c, 200)
        with scheduled_tasks._database() as db:
            count = db.execute("SELECT COUNT(*) FROM event_triggers").fetchone()[0]
        self.assertEqual(count, 5)

    def test_event_dispatch_concurrent_with_scheduler_observe_never_marks_unknown(self):
        """回归验证 P0 竞态：事件派发进行中 Scheduler._observe(False) 绝不能把 dispatching 覆写为 unknown。"""
        plan = self.create_plan(title="并发巡检抗竞态计划", timing={"frequency": "event", "eventTopic": "race.check"})
        scheduler = scheduled_tasks.Scheduler(self.sv)
        self.sv.PROCS = {}
        entered_launch = threading.Event()
        release_launch = threading.Event()
        observed_during_dispatch = threading.Event()

        def slow_launch(directory, text, **options):
            entered_launch.set()
            release_launch.wait(timeout=5.0)
            RT.register(directory, os.getpid())
            return 200, {"pid": os.getpid()}

        def observer_loop():
            if entered_launch.wait(timeout=5.0):
                # 在 operations.finish() 尚未写入前反复执行 _observe(False)
                for _ in range(5):
                    scheduler._observe(False)
                observed_during_dispatch.set()
                release_launch.set()

        obs_thread = threading.Thread(target=observer_loop, daemon=True)
        obs_thread.start()
        try:
            with patch.object(self.sv, "_continue", side_effect=slow_launch):
                code, resp = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                    "event": "race.check",
                    "eventId": "evt-race-001",
                    "planId": plan["id"],
                }, self.sv)
        finally:
            release_launch.set()
            obs_thread.join(timeout=5)

        self.assertTrue(observed_during_dispatch.is_set())
        self.assertEqual(code, 200, resp)
        item = resp["dispatched"][0]
        self.assertEqual(item["state"], "running", resp)
        self.assertTrue(item.get("runId"))
        self.assertNotIn("error", item)
        _, stored_run = self.sched("GET", f"/{plan['id']}/runs/{item['scheduledRunId']}")
        self.assertEqual(stored_run["state"], "running")
        self.assertEqual(stored_run["dispatchState"], "accepted")
        self.assertEqual(scheduled_tasks._ACTIVE_DISPATCH_RUN_IDS, set())

    def test_delete_closes_warm_pool_revokes_media_and_fails_closed_on_force_stop_timeout(self):
        from loop import cli_warm_pool, media_stream

        # 1. forceStop=False 正常删除也必须关闭主会话暖池并吊销 media_stream
        plan_idle = self.create_plan(title="空闲删除清理暖池")
        conv_idle = plan_idle["conversationId"]
        closed_pools = []
        revoked_streams = []
        with (
            patch.object(cli_warm_pool, "close_conversation_everywhere",
                         side_effect=lambda cid, graceful=False: closed_pools.append((cid, graceful))),
            patch.object(media_stream, "revoke_conversation",
                         side_effect=lambda cid: revoked_streams.append(cid)),
        ):
            code, res = self.sched("POST", f"/{plan_idle['id']}/delete", {
                "confirm": True,
                "expectedRevision": plan_idle["revision"],
                "deleteConversation": True,
            })
        self.assertEqual(code, 200, res)
        self.assertTrue(res["conversationDeleted"])
        self.assertIn((conv_idle, False), closed_pools)
        self.assertIn(conv_idle, revoked_streams)

        # 2. forceStop=True 超时后进程仍活跃：依次升级 terminate -> kill，仍未退出则拒绝删库返回 409 且计划已禁用
        plan_stuck = self.create_plan(title="强停超时保底保护")
        conv_stuck = plan_stuck["conversationId"]
        conv_dir = self.sv._resolve_sid(conv_stuck)
        RT.register(conv_dir, os.getpid())
        self._insert_run(
            plan_stuck,
            runId=RT.read(conv_dir)["run_id"],
            activeRunId=RT.read(conv_dir)["run_id"],
            state="running",
        )

        class StubbornProc:
            def __init__(self):
                self.terminated = False
                self.killed = False
            def poll(self):
                return None
            def terminate(self):
                self.terminated = True
            def kill(self):
                self.killed = True

        stubborn = StubbornProc()
        self.sv.PROCS = {conv_stuck: stubborn}
        with (
            patch.object(scheduled_tasks, "FORCE_STOP_TIMEOUT_SECONDS", 0.25),
            patch.object(workbench, "conversation_route", return_value=(200, {"ok": True, "state": "stopping"})),
        ):
            code_to, err_to = self.sched("POST", f"/{plan_stuck['id']}/delete", {
                "confirm": True,
                "expectedRevision": plan_stuck["revision"],
                "deleteConversation": True,
                "forceStop": True,
            })
        self.assertEqual((code_to, err_to.get("code")), (409, "schedule_active_run"))
        self.assertTrue(stubborn.terminated)
        self.assertTrue(stubborn.killed)
        # 计划未被孤立删库，且已禁用不再触发
        code_get, still_there = self.sched("GET", f"/{plan_stuck['id']}")
        self.assertEqual(code_get, 200)
        self.assertFalse(still_there["enabled"])
        self.assertIsNone(still_there["nextRunAt"])
        self.assertIn(conv_stuck, workbench.registry()["threads"])

    def test_event_idempotency_recovers_stale_in_progress_sentinel_after_crash(self):
        plan = self.create_plan(title="崩溃恢复占位测试", timing={"frequency": "event", "eventTopic": "crash.recover"})

        # 1. 模拟已死亡进程遗留的 _in_progress 占位（即使 created_at 刚写入，也应立即可接管，不卡 5s）
        with scheduled_tasks._database(write=True) as db:
            db.execute(
                "INSERT INTO event_triggers(event_id, event_name, created_at, result_json) VALUES(?,?,?,?)",
                (
                    "evt-dead-owner",
                    "crash.recover",
                    time.time(),
                    json.dumps({"_in_progress": True, "ownerPid": 99999999, "ownerIdentity": "dead-owner"}),
                ),
            )
            # 2. 模拟超时 (>60s) 遗留的旧格式 _in_progress 占位
            db.execute(
                "INSERT INTO event_triggers(event_id, event_name, created_at, result_json) VALUES(?,?,?,?)",
                (
                    "evt-ttl-expired",
                    "crash.recover",
                    time.time() - 120,
                    json.dumps({"_in_progress": True}),
                ),
            )

        captured = []
        with self._mock_plan_launcher(captured):
            t0 = time.monotonic()
            c1, r1 = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                "event": "crash.recover",
                "eventId": "evt-dead-owner",
                "planId": plan["id"],
            }, self.sv)
            elapsed1 = time.monotonic() - t0

        self.assertEqual(c1, 200, r1)
        self.assertFalse(r1["deduplicated"])
        self.assertLess(elapsed1, 2.0)

        # 清理上一轮运行状态再测试 TTL 过期接管
        with scheduled_tasks._database(write=True) as db:
            scheduled_tasks._settle_runs(db, plan["id"], ("running",), reason_code="test", reason="test")
        conv_dir = self.sv._resolve_sid(plan["conversationId"])
        self._write_exited_runtime(conv_dir, run_id="done-1", state="completed", outcome="success", checkpoint_status="success")

        with self._mock_plan_launcher(captured):
            t1 = time.monotonic()
            c2, r2 = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                "event": "crash.recover",
                "eventId": "evt-ttl-expired",
                "planId": plan["id"],
            }, self.sv)
            elapsed2 = time.monotonic() - t1

        self.assertEqual(c2, 200, r2)
        self.assertFalse(r2["deduplicated"])
        self.assertLess(elapsed2, 2.0)
        self.assertEqual(len(captured), 2)
