"""Local scheduled plan and history contracts through the workbench API."""

from datetime import datetime, time, timezone
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from loop import managed_checkouts, projects, scheduled_tasks, workbench
from tools.test_conversations import ConversationFixture


BASE = "/api/v2/scheduled-tasks"


class ScheduledTasksTests(ConversationFixture, TestCase):
    def request(self, method, path="", body=None, query=None):
        return workbench.handle(method, BASE + path, query or {}, body or {}, self.sv)

    def create_plan(self, **overrides):
        body = {
            "title": "每日工作记录",
            "instructions": "汇总独立会话的任务",
            "timing": {"frequency": "daily", "time": "09:00", "timezone": "Asia/Hong_Kong"},
            "target": {"projectId": None},
            "authority": {"mode": "ask", "expectedRevision": 1},
            "confirm": True,
        }
        body.update(overrides)
        code, plan = self.request("POST", body=body)
        self.assertEqual(code, 201, plan)
        return plan

    def test_saving_immediately_exposes_one_dedicated_conversation(self):
        plan = self.create_plan()
        conversation = plan.get("conversationId")
        self.assertTrue(conversation, "saving a plan must return its dedicated conversation")
        code, listing = self.call("GET")
        self.assertEqual(code, 200, listing)
        self.assertEqual([(row["id"], row["scheduledPlanId"]) for row in listing["threads"]],
                         [(conversation, plan["id"])])
        self.assertEqual(self.call("GET", f"/{conversation}/scope")[1]["projectId"], None)
        self.assertEqual(self.request("GET", f"/{plan['id']}/runs")[1]["runs"], [])

    def checkout_plan(self, *, attached=False):
        self.enterContext(patch.object(managed_checkouts, "checkout_root", return_value=self.root / "trees"))
        repo = self.root / "repo"
        repo.mkdir()
        (repo / "note.txt").write_text("local")
        ws = dict(path=str(repo))
        workbench.safe_git(ws, ["init", "-b", "dev"])
        workbench.safe_git(ws, ["add", "note.txt"])
        workbench.safe_git(ws, ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                "commit", "-m", "initial"])
        primary = self.root / "primary" if attached else repo
        if attached:
            primary.mkdir()
        status, project = workbench.handle("POST", "/api/v2/projects", {},
                                           dict(path=str(primary), confirm=True), self.sv)
        self.assertEqual(status, 200, project)
        origin = project["folderResourceId"]
        status, owner = self.call("POST", body=dict(projectId=project["id"], worktreeMode="local"))
        self.assertEqual(status, 200, owner)
        if attached:
            status, extra = workbench.handle("POST", "/api/v2/workroom/attach-repository", {}, dict(
                conversationId=owner["id"], path=str(repo), confirm=True,
                scopeRevision=projects.scope(owner["id"])["revision"]), self.sv)
            self.assertEqual(status, 200, extra)
            origin = extra["resourceId"]
        route = f"/{owner['id']}/worktree-session"
        code, first = self.call("POST", route, dict(resourceId=origin, operation="create", name="A"))
        self.assertEqual(code, 200, first)
        target = dict(projectId=project["id"], resourceId=origin, checkoutConversationId=owner["id"])
        plan = self.create_plan(target=target)
        self.assertEqual(plan["target"]["checkoutResourceId"], first["current"])
        path = Path(plan["target"]["path"])
        (path / "note.txt").write_text("A")
        code, second = self.call("POST", route, dict(resourceId=origin, operation="create", name="B"))
        self.assertEqual(code, 200, second)
        current = next(r for r in projects.scope(owner["id"])["resources"] if r["id"] == second["current"])
        (Path(current["path"]) / "note.txt").write_text("B")
        return plan, path, second["current"]

    def dispatch_plan(self, plan):
        route = "/" + plan["id"]
        status, receipt = self.request("POST", route + "/run-now",
                                       dict(expectedRevision=plan["revision"], requestId="manual-after-switch"))
        self.assertEqual(status, 202, receipt)
        runner = scheduled_tasks.Scheduler(self.sv)
        record = runner._take()
        self.assertEqual(record["id"], receipt["id"])
        runner._dispatch(record)
        return self.request("GET", route + "/runs/" + record["id"])[1]

    def test_scheduled_run_uses_confirmed_checkout_after_owner_switch(self):
        plan, path, second = self.checkout_plan()
        target = plan["target"]
        self.sv.PROCS = {}

        def launch(directory, text, **options):
            self.assertTrue(options["scheduled_start"])
            self.assertEqual(directory.name, plan["conversationId"])
            workbench.RT.register(directory, os.getpid())
            selected = projects.snapshot(directory.name)["resources"]
            self.assertEqual([r["id"] for r in selected], [target["checkoutResourceId"]])
            self.assertEqual((Path(selected[0]["path"]) / "note.txt").read_text(), "A")
            return 200, dict(pid=os.getpid())

        with patch.object(self.sv, "_continue", side_effect=launch) as send:
            result = self.dispatch_plan(plan)
        self.assertEqual(result["dispatchState"], "accepted", result)
        send.assert_called_once()
        self.assertEqual(result["execution"]["path"], str(path))
        self.assertEqual(result["execution"]["resourceId"], target["checkoutResourceId"])
        self.assertEqual(projects.scope(target["checkoutConversationId"])["resources"][0]["id"], second)

    def test_scheduled_checkout_is_not_replaced_by_the_current_one_when_missing(self):
        plan, path, _ = self.checkout_plan()
        path.rename(path.with_name("moved"))
        with patch.object(self.sv, "_continue") as send:
            result = self.dispatch_plan(plan)
        self.assertEqual(result["reasonCode"], "schedule_checkout_changed", result)
        send.assert_not_called()

    def test_scheduled_checkout_still_requires_live_directory_permission(self):
        # 主目录权限随会话预设。使用可单独撤权的附加仓库。
        plan, _, _ = self.checkout_plan(attached=True)
        target = plan["target"]
        route = f"/api/v2/projects/{target['projectId']}/resources/{target['resourceId']}/permission"
        status, grant = workbench.handle("POST", route, {}, dict(permission="none"), self.sv)
        self.assertEqual(status, 200, grant)
        self.assertEqual(grant["permission"], "none")
        with patch.object(self.sv, "_continue") as send:
            result = self.dispatch_plan(plan)
        self.assertEqual(result["reasonCode"], "schedule_access_revoked", result)
        send.assert_not_called()

    def test_saved_calendar_plan_and_stale_revision(self):
        plan = self.create_plan()
        self.assertEqual(plan["revision"], 1)
        local = datetime.fromtimestamp(plan["nextRunAt"], timezone.utc).astimezone(ZoneInfo("Asia/Hong_Kong"))
        self.assertEqual(local.time(), time(9))
        self.assertEqual(self.request("GET", "/" + plan["id"]), (200, plan))
        path = "/" + plan["id"] + "/enabled"
        code, paused = self.request("POST", path, {"enabled": False, "expectedRevision": 1})
        self.assertEqual(code, 200, paused)
        self.assertEqual(paused["revision"], 2)
        self.assertIsNone(paused["nextRunAt"])
        self.assertEqual(self.request("POST", path, {"enabled": True, "expectedRevision": 1})[1]["code"],
                         "schedule_changed")
        self.assertEqual(self.request("GET")[1]["plans"], [paused])

    def test_manual_receipts_deduplicate_and_history_cursor_keeps_position(self):
        plan = self.create_plan()
        path = "/" + plan["id"]
        body = {"expectedRevision": 1, "requestId": "same-manual-click"}
        code, first = self.request("POST", path + "/run-now", body)
        self.assertEqual(code, 202, first)
        self.assertEqual(first["dispatchState"], "queued")
        self.assertEqual(self.request("POST", path + "/run-now", body), (200, first))
        for key in ("second-click", "third-click"):
            code, skipped = self.request("POST", path + "/run-now", dict(body, requestId=key))
            self.assertEqual((code, skipped["state"], skipped["reasonCode"]), (202, "skipped", "overlap"))
        page = self.request("GET", path + "/runs", query={"limit": ["1"]})[1]
        self.assertEqual(page["runs"], [skipped])
        self.request("POST", path + "/run-now", dict(body, requestId="fourth-click"))
        second = self.request("GET", path + "/runs", query={"cursor": [page["nextCursor"]]})[1]["runs"]
        self.assertEqual(len(second), 2)
        self.assertEqual(second[-1], first)
        self.assertEqual(self.request("GET", path)[1]["nextRunAt"], plan["nextRunAt"])

    def test_calendar_handles_daylight_saving_and_rejects_unconfirmed_authority(self):
        spring = datetime(2026, 3, 7, 12, tzinfo=timezone.utc).timestamp()
        with patch("loop.scheduled_tasks.time.time", return_value=spring):
            daily = self.create_plan(timing={"frequency": "daily", "time": "02:30",
                                             "timezone": "America/New_York"})
            self.assertEqual(daily["nextRunAt"], datetime(2026, 3, 9, 6, 30, tzinfo=timezone.utc).timestamp())
        autumn = datetime(2026, 10, 31, 23, tzinfo=timezone.utc).timestamp()
        with patch("loop.scheduled_tasks.time.time", return_value=autumn):
            weekly = self.create_plan(timing={"frequency": "weekly", "weekday": 0, "time": "01:30",
                                              "timezone": "America/New_York"})
            self.assertEqual(weekly["nextRunAt"], datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc).timestamp())
        body = {
            "title": "权限核对",
            "instructions": "检查当前范围",
            "timing": {"frequency": "daily", "time": "08:00", "timezone": "UTC"},
            "target": {"projectId": None},
            "authority": {"mode": "full", "expectedRevision": 1},
            "confirm": True,
        }
        code, error = self.request("POST", body=body)
        self.assertEqual((code, error["code"]), (403, "schedule_authority_exceeded"))
        body["authority"]["mode"] = "ask"
        body["confirm"] = False
        code, error = self.request("POST", body=body)
        self.assertEqual((code, error["code"]), (403, "confirmation"))

    def test_owned_process_exits_after_its_terminal_receipt(self):
        plan = self.create_plan()
        _, run = self.request("POST", f"/{plan['id']}/run-now",
                              {"expectedRevision": 1, "requestId": "terminal-before-exit"})
        with scheduled_tasks._database(write=True) as db:
            scheduled_tasks._put_run(db, run, state="completed", dispatchState="accepted")

        scheduler = scheduled_tasks.Scheduler(self.sv)
        process = Mock()
        process.poll.side_effect = [None, 0]
        scheduler.handles[run["id"]] = process
        scheduler._observe(False)
        self.assertIn(run["id"], scheduler.handles)
        scheduler._observe(False)
        self.assertNotIn(run["id"], scheduler.handles)

    def _dispatch_with_decision(self, ident, operation, tool_name, args, decision="allow", *, expected_kind=None, extra_payload=None):
        import threading
        import time as pytime
        from loop import agent_gateway, permissions

        run_id = "run-" + operation
        permissions.freeze(run_id, ident)
        body = dict(
            operation=operation,
            context=dict(sessionId=ident, runId=run_id, actionId="act-" + operation, tool=tool_name,
                         nativeExecutor=True, role="executor"),
            args=args,
        )
        seen = {}
        done = threading.Event()

        def responder():
            deadline = pytime.time() + 5.0
            while pytime.time() < deadline and not done.is_set():
                rows = permissions.listing(session=ident)
                pending = [r for r in rows if r["runId"] == run_id and r["state"] == "pending"]
                if pending:
                    req = pending[0]
                    seen["request"] = req
                    if expected_kind is not None:
                        seen["kind_match"] = req["action"].get("kind") == expected_kind
                    payload = {"decision": decision, "fingerprint": req["fingerprint"]}
                    if decision == "deny":
                        payload["note"] = "不想现在建"
                    if isinstance(extra_payload, dict):
                        payload.update(extra_payload)
                    permissions.route("POST", [req["id"]], payload)
                    return
                pytime.sleep(0.02)

        worker = threading.Thread(target=responder, daemon=True)
        worker.start()
        try:
            res = agent_gateway.dispatch(ident, body, lambda: None, self.sv)
        finally:
            done.set()
            worker.join(timeout=2)
        return res, seen

    def test_agent_schedule_tools_require_human_approval_even_in_full_mode(self):
        from loop import agent_gateway, permissions

        # 切换到完全访问模式，验证定时任务依然强制要求用户亲自批准（human_only=True）。
        prof = permissions.default_profile()
        permissions.route("POST", [], {"mode": "full", "expectedRevision": prof["revision"], "confirm": True})
        status, chat = self.call("POST", body={"title": "定时任务测试会话"})
        self.assertEqual(status, 200, chat)
        cid = chat["id"]

        # 1. 只读列表无需审批。
        permissions.freeze("run-list", cid)
        listed = agent_gateway.dispatch(
            cid,
            dict(
                operation="schedule-list",
                context=dict(sessionId=cid, runId="run-list", actionId="act-list",
                             tool="list_scheduled_tasks", nativeExecutor=True, role="executor"),
                args={},
            ),
            lambda: None,
            self.sv,
        )
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["plans"], [])
        self.assertEqual(listed["defaultPermissionMode"], "full")
        self.assertTrue(listed["localTimezone"])

        # 2. 用户拒绝创建 -> 不落库、不建会话。
        create_args = dict(
            title="每日巡检测试",
            instructions="检查服务状态并汇报",
            frequency="daily",
            time="09:30",
            timezone="Asia/Shanghai",
            write=False,
            execute=False,
        )
        with self.assertRaises(workbench.Problem) as denied_err:
            self._dispatch_with_decision(cid, "schedule-create", "create_scheduled_task", create_args,
                                         decision="deny", expected_kind="scheduled-task-create")
        self.assertEqual(denied_err.exception.status, 403)
        self.assertEqual(self.request("GET")[1]["plans"], [])

        # 3. 用户批准创建 -> 落库并物化专属定时会话。
        created, seen_create = self._dispatch_with_decision(
            cid, "schedule-create", "create_scheduled_task", create_args,
            decision="allow", expected_kind="scheduled-task-create",
        )
        self.assertTrue(seen_create.get("kind_match"), seen_create)
        self.assertTrue(created["ok"])
        plan = created["plan"]
        self.assertEqual(plan["title"], "每日巡检测试")
        self.assertTrue(plan["conversationId"])
        self.assertEqual(plan["authority"], {"mode": "full", "write": False, "execute": False})

        # 4. 立即试跑同样强制人工批准，批准后进入 queued 状态。
        triggered, seen_run = self._dispatch_with_decision(
            cid, "schedule-run-now", "run_scheduled_task_now",
            dict(plan_id=plan["id"], expected_revision=plan["revision"]),
            decision="allow", expected_kind="scheduled-task-run",
        )
        self.assertTrue(seen_run.get("kind_match"), seen_run)
        self.assertTrue(triggered["ok"])
        self.assertEqual(triggered["run"]["state"], "queued")
        self.assertEqual(triggered["run"]["source"], "manual")

        # 5. 暂停计划同样强制人工批准。
        paused, seen_toggle = self._dispatch_with_decision(
            cid, "schedule-toggle", "toggle_scheduled_task",
            dict(plan_id=plan["id"], enabled=False, expected_revision=plan["revision"]),
            decision="allow", expected_kind="scheduled-task-toggle",
        )
        self.assertTrue(seen_toggle.get("kind_match"), seen_toggle)
        self.assertTrue(paused["ok"])
        self.assertFalse(paused["plan"]["enabled"])
        self.assertIsNone(paused["plan"]["nextRunAt"])

        # 6. list_scheduled_tasks(plan_id=...) 能读回运行记录。
        detail = agent_gateway.dispatch(
            cid,
            dict(
                operation="schedule-list",
                context=dict(sessionId=cid, runId="run-list", actionId="act-list-2",
                             tool="list_scheduled_tasks", nativeExecutor=True, role="executor"),
                args=dict(plan_id=plan["id"]),
            ),
            lambda: None,
            self.sv,
        )
        self.assertTrue(detail["ok"])
        self.assertEqual(len(detail["runs"]), 1)
        self.assertEqual(detail["runs"][0]["id"], triggered["run"]["id"])

    def test_agent_schedule_tools_block_recursion_overprivilege_and_preload_intent(self):
        from loop import agent_gateway, executor_core, permissions

        # 1. 预加载意图匹配。
        preloaded = executor_core._infer_preloaded_tool_groups(
            "你可以顺便帮我测试一下modot的定时任务功能是否可用吗",
            {"schedules": {"list_scheduled_tasks", "create_scheduled_task"}},
        )
        self.assertIn("schedules", preloaded)

        # 2. 超权提案（全局 ask 但要求 full）在弹窗前即直接 403 拦截。
        status, chat = self.call("POST", body={"title": "普通会话"})
        self.assertEqual(status, 200, chat)
        cid = chat["id"]
        permissions.freeze("run-over", cid)
        with self.assertRaises(workbench.Problem) as over_err:
            agent_gateway.dispatch(
                cid,
                dict(
                    operation="schedule-create",
                    context=dict(sessionId=cid, runId="run-over", actionId="act-over",
                                 tool="create_scheduled_task", nativeExecutor=True, role="executor"),
                    args=dict(title="超权计划", instructions="尝试提权", frequency="daily", time="10:00",
                              timezone="UTC", mode="full"),
                ),
                lambda: None,
                self.sv,
            )
        self.assertEqual((over_err.exception.status, over_err.exception.code), (403, "schedule_authority_exceeded"))
        self.assertEqual(permissions.listing(session=cid), [])

        # 3. 定时任务专属会话内禁止递归调用定时任务工具。
        plan = self.create_plan()
        sched_cid = plan["conversationId"]
        permissions.freeze("run-rec", sched_cid)
        with self.assertRaises(workbench.Problem) as rec_err:
            agent_gateway.dispatch(
                sched_cid,
                dict(
                    operation="schedule-create",
                    context=dict(sessionId=sched_cid, runId="run-rec", actionId="act-rec",
                                 tool="create_scheduled_task", nativeExecutor=True, role="executor"),
                    args=dict(title="套娃计划", instructions="再建一个定时任务", frequency="daily", time="11:00",
                              timezone="UTC"),
                ),
                lambda: None,
                self.sv,
            )
        self.assertEqual((rec_err.exception.status, rec_err.exception.code), (403, "schedule_agent_denied"))

    def test_per_plan_model_override_resolution_and_missing_profile_guard(self):
        import json
        from loop import agent_gateway, models, permissions, provider, scheduled_execution

        models_file = self.root / "models.json"
        models_file.write_text(json.dumps({
            "version": 1,
            "main": "p-expensive",
            "review": "",
            "plan": "",
            "vision": "",
            "atlas": "",
            "profiles": [
                {
                    "id": "p-expensive",
                    "name": "Flagship Grok",
                    "base_url": "https://api.x.ai/v1",
                    "api_key": "sk-expensive-secret-1234",
                    "model": "grok-4.7",
                    "reasoningEffort": "high",
                },
                {
                    "id": "p-cheap",
                    "name": "Cheap DeepSeek",
                    "base_url": "https://api.deepseek.com/v1",
                    "api_key": "sk-cheap-secret-5678",
                    "model": "deepseek-chat",
                    "capabilities": {"source": "endpoint", "reasoningEfforts": ["low", "medium", "high"]},
                    "reasoningEffort": "low",
                },
            ],
        }), encoding="utf-8")

        with patch.dict(os.environ, {"HARNESS_MODELS": str(models_file)}, clear=False):
            status, chat = self.call("POST", body={"title": "定时模型测试"})
            self.assertEqual(status, 200, chat)
            cid = chat["id"]

            # 1. list_scheduled_tasks 暴露安全模型列表（绝不泄露 api_key）。
            permissions.freeze("run-m-list", cid)
            listed = agent_gateway.dispatch(
                cid,
                dict(
                    operation="schedule-list",
                    context=dict(sessionId=cid, runId="run-m-list", actionId="act-m-list",
                                 tool="list_scheduled_tasks", nativeExecutor=True, role="executor"),
                    args={},
                ),
                lambda: None,
                self.sv,
            )
            self.assertEqual(len(listed["availableModels"]), 2)
            self.assertNotIn("sk-cheap-secret-5678", json.dumps(listed))
            self.assertNotIn("sk-expensive-secret-1234", json.dumps(listed))

            # 2. 通过模型名绑定廉价模型档案，审批卡带 modelLabel，落库绑定 modelProfileId。
            created, seen = self._dispatch_with_decision(
                cid,
                "schedule-create",
                "create_scheduled_task",
                dict(
                    title="低成本巡检",
                    instructions="检查仓库状态",
                    frequency="daily",
                    time="08:30",
                    timezone="Asia/Shanghai",
                    model_profile_id="deepseek-chat",
                ),
                decision="allow",
                expected_kind="scheduled-task-create",
            )
            self.assertTrue(created["ok"])
            self.assertEqual(seen["request"]["action"]["modelProfileId"], "p-cheap")
            self.assertIn("deepseek-chat", seen["request"]["action"]["modelLabel"])
            plan = self.request("GET", "/" + created["plan"]["id"])[1]
            self.assertEqual(plan["modelProfileId"], "p-cheap")
            self.assertEqual(plan["model"]["model"], "deepseek-chat")

            # 2b. 模型未指定任务模型时，用户可在审核卡片上直接改选廉价模型落地。
            overridden, seen_override = self._dispatch_with_decision(
                cid,
                "schedule-create",
                "create_scheduled_task",
                dict(
                    title="审核卡直选模型",
                    instructions="核对内存状态",
                    frequency="daily",
                    time="08:00",
                    timezone="Asia/Shanghai",
                ),
                decision="allow",
                expected_kind="scheduled-task-create",
                extra_payload={"modelProfileId": "p-cheap"},
            )
            self.assertTrue(overridden["ok"])
            self.assertIsNone(seen_override["request"]["action"]["modelProfileId"])
            self.assertEqual(overridden["plan"]["modelProfileId"], "p-cheap")
            self.assertEqual(overridden["plan"]["model"]["model"], "deepseek-chat")

            # 3. 调度派发时将 modelProfileId 写入 scheduledRun 与 execution.model。
            _, run_rec = self.request("POST", f"/{plan['id']}/run-now",
                                      {"expectedRevision": plan["revision"], "requestId": "cheap-model-run"})
            _, _, _, execution = scheduled_execution.prepare(run_rec, plan["conversationId"], self.sv)
            self.assertEqual(execution["model"]["profileId"], "p-cheap")
            self.assertEqual(
                workbench.registry()["threads"][plan["conversationId"]]["scheduledRun"]["modelProfileId"],
                "p-cheap",
            )

            # 4. 子进程拿到 HARNESS_MAIN_PROFILE_ID 时严格路由到廉价档案，不受主模型或外层 HARNESS_MODEL 干扰。
            with patch.dict(os.environ, {
                "HARNESS_MAIN_PROFILE_ID": "p-cheap",
                "HARNESS_MODEL": "should-not-override",
                "HARNESS_BASE_URL": "https://wrong.example/v1",
                "HARNESS_API_KEY": "sk-wrong-key",
                "HARNESS_REASONING": "high",
            }, clear=False):
                resolved = models.resolve("main")
                self.assertEqual(resolved["source"], "profile_override")
                self.assertEqual(resolved["model"], "deepseek-chat")
                self.assertEqual(resolved["api_key"], "sk-cheap-secret-5678")
                prov = provider.OpenAICompatProvider(profile="HARNESS")
                self.assertEqual(prov.model, "deepseek-chat")
                self.assertEqual(prov.base_url, "https://api.deepseek.com/v1")
                self.assertEqual(prov.api_key, "sk-cheap-secret-5678")
                self.assertEqual(prov.reasoning_effort, "low")

            # 5. 删除廉价档案后，派发与解析均拒绝静默回退到昂贵主模型。
            models.remove("p-cheap")
            with self.assertRaises(workbench.Problem) as missing_err:
                scheduled_execution.prepare(run_rec, plan["conversationId"], self.sv)
            self.assertEqual((missing_err.exception.status, missing_err.exception.code),
                             (409, "schedule_model_unavailable"))
            with patch.dict(os.environ, {"HARNESS_MAIN_PROFILE_ID": "p-cheap"}, clear=False):
                missing_resolved = models.resolve("main")
                self.assertEqual(missing_resolved["source"], "profile_missing")
                self.assertEqual(missing_resolved["model"], "")
                self.assertEqual(missing_resolved["api_key"], "")

    def test_delete_plan_and_conversation_flows(self):
        # 1. 创建两个计划：一个连带删除会话，一个保留历史会话
        p1 = self.create_plan(title="待整删计划")
        p2 = self.create_plan(title="保留会话计划")
        c1, c2 = p1["conversationId"], p2["conversationId"]
        self.assertIn(c1, workbench.registry()["threads"])
        self.assertIn(c2, workbench.registry()["threads"])

        # 2. 有在途运行时拒绝删除（409 schedule_active_run）
        _, queued_run = self.request("POST", f"/{p1['id']}/run-now",
                                     {"expectedRevision": p1["revision"], "requestId": "block-delete-run"})
        self.assertEqual(queued_run["state"], "queued")
        active_status, active_body = self.request(
            "POST", f"/{p1['id']}/delete",
            {"confirm": True, "expectedRevision": p1["revision"], "deleteConversation": True},
        )
        self.assertEqual((active_status, active_body.get("code")), (409, "schedule_active_run"))
        # 标记运行结束后再删除
        with scheduled_tasks._database(write=True) as db:
            scheduled_tasks._put_run(db, queued_run, state="completed", dispatchState="accepted")

        # 3. 连带删除计划与定时会话
        status, res1 = self.request("POST", f"/{p1['id']}/delete",
                                    {"confirm": True, "expectedRevision": p1["revision"], "deleteConversation": True})
        self.assertEqual(status, 200, res1)
        self.assertTrue(res1["ok"])
        self.assertTrue(res1["conversationDeleted"])
        self.assertNotIn(c1, workbench.registry()["threads"])
        gone_status, _ = self.request("GET", f"/{p1['id']}")
        self.assertEqual(gone_status, 404)

        # 4. 仅删除计划、保留会话时：解除 scheduledPlanId 绑定，且用户可继续归档并删除该普通会话
        status2, res2 = self.request("POST", f"/{p2['id']}/delete",
                                     {"confirm": True, "expectedRevision": p2["revision"], "deleteConversation": False})
        self.assertEqual(status2, 200, res2)
        self.assertTrue(res2["ok"])
        self.assertFalse(res2["conversationDeleted"])
        kept = workbench.registry()["threads"][c2]
        self.assertNotIn("scheduledPlanId", kept)
        workbench.change_registry(lambda d: d["threads"][c2].update(archived=True))
        from loop import archived_conversations
        del_status, del_res = archived_conversations.delete(c2, {"confirm": True})
        self.assertEqual(del_status, 200)
        self.assertTrue(del_res["ok"])
        self.assertNotIn(c2, workbench.registry()["threads"])

    def test_agent_delete_requires_human_approval_and_override(self):
        from loop import permissions
        permissions.change_preset({
            "mode": "full",
            "expectedRevision": permissions.default_profile()["revision"],
            "confirm": True,
        })
        status_chat, chat = self.call("POST", body={"title": "删除定时任务测试会话"})
        self.assertEqual(status_chat, 200, chat)
        cid = chat["id"]
        p1 = self.create_plan(title="模型申请删除1", authority={"mode": "ask", "expectedRevision": permissions.default_profile()["revision"]})
        p2 = self.create_plan(title="模型申请删除2", authority={"mode": "ask", "expectedRevision": permissions.default_profile()["revision"]})

        # 1. 即使在 full 权限下，delete_scheduled_task 仍必须弹人工审批卡；默认连带删会话
        deleted1, seen1 = self._dispatch_with_decision(
            cid,
            "schedule-delete",
            "delete_scheduled_task",
            dict(plan_id=p1["id"]),
            decision="allow",
            expected_kind="scheduled-task-delete",
        )
        self.assertTrue(deleted1["ok"])
        self.assertTrue(deleted1["conversationDeleted"])
        self.assertEqual(seen1["request"]["action"]["title"], "模型申请删除1")
        self.assertNotIn(p1["conversationId"], workbench.registry()["threads"])

        # 2. 用户可在审批卡上取消勾选连带删会话（humanOverrides.deleteConversation=False）
        deleted2, _ = self._dispatch_with_decision(
            cid,
            "schedule-delete",
            "delete_scheduled_task",
            dict(plan_id=p2["id"], delete_conversation=True),
            decision="allow",
            expected_kind="scheduled-task-delete",
            extra_payload={"deleteConversation": False},
        )
        self.assertTrue(deleted2["ok"])
        self.assertFalse(deleted2["conversationDeleted"])
        self.assertIn(p2["conversationId"], workbench.registry()["threads"])
        self.assertNotIn("scheduledPlanId", workbench.registry()["threads"][p2["conversationId"]])
