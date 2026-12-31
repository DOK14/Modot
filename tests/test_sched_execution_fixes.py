"""Comprehensive regression suite for Modot scheduled-task execution, permission, target, and lifecycle fixes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import (  # noqa: E402
    agent_gateway,
    baseline,
    cli_engines,
    code_service,
    conversation_access,
    executor_core,
    local_file_access,
    modot_mcp_server,
    permissions,
    project_download,
    project_processes,
    project_shell,
    projects,
    runtime as RT,
    scheduled_execution,
    scheduled_tasks,
    session as SESS,
    tools as T,
    workbench as W,
)
from loop.engines import mcp_bridge  # noqa: E402
from tools.test_conversations import ConversationFixture  # noqa: E402


SCHED_BASE = "/api/v2/scheduled-tasks"


class ScheduledExecutionFixesTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        p_env = patch.dict(
            os.environ,
            {"HARNESS_DATA": str(self.root), "HARNESS_USER_DATA": str(self.root)},
            clear=False,
        )
        p_env.start()
        self.addCleanup(p_env.stop)

    def sched(self, method, path="", body=None, query=None):
        return W.handle(method, SCHED_BASE + path, query or {}, body or {}, self.sv)

    def _set_global_mode(self, mode: str) -> dict:
        cur = permissions.default_profile()
        if cur["mode"] == mode:
            return cur
        payload = {"mode": mode, "expectedRevision": cur["revision"]}
        if mode == "full":
            payload["confirm"] = True
        return permissions.change_preset(payload)

    def _create_plan(self, **overrides) -> dict:
        prof = permissions.default_profile()
        body = {
            "title": "Regression Schedule",
            "instructions": "Run deterministic local check",
            "timing": {"frequency": "daily", "time": "09:30", "timezone": "Asia/Shanghai"},
            "target": {"projectId": None},
            "authority": {
                "mode": prof["mode"],
                "expectedRevision": prof["revision"],
                "write": True,
                "execute": True,
            },
            "enabled": True,
            "confirm": True,
        }
        body.update(overrides)
        code, plan = self.sched("POST", body=body)
        self.assertEqual(code, 201, plan)
        return plan

    def _make_ordinary_chat(self, title: str = "ordinary-chat", mode: str = "full") -> str:
        code, chat = self.call("POST", body={"title": title})
        self.assertEqual(code, 200, chat)
        cid = chat["id"]
        cprof = permissions.profile(cid)
        if cprof["mode"] != mode:
            payload = {"mode": mode, "expectedRevision": cprof["revision"]}
            if mode == "full":
                payload["confirm"] = True
            permissions.change_preset(payload, session=cid)
        return cid

    def _prepare_sched_ctx(self, plan: dict, *, tool: str = "run_project_shell", register_runtime: bool = False):
        conv_id = plan["conversationId"]
        rec = {"id": uuid.uuid4().hex, "planId": plan["id"], "plan": plan}
        ident, route_path, body, execution = scheduled_execution.prepare(rec, conv_id, self.sv)
        projects.snapshot(conv_id)
        if register_runtime:
            rt = RT.register(self.sv._resolve_sid(conv_id), os.getpid(), policy="workspace")
            rid = rt["run_id"]
        else:
            rid = uuid.uuid4().hex
        frozen = permissions.freeze(rid, conv_id)
        permissions.bind_intent(rid, conv_id, plan["instructions"], verified=True)
        thread = projects.conversation(conv_id)
        ws_path = W.workspace(thread["workspaceId"])["path"]
        call_ctx = {
            "sessionId": conv_id,
            "runId": rid,
            "actionId": uuid.uuid4().hex[:16],
            "tool": tool,
            "role": "executor",
            "nativeExecutor": True,
            "logicalTaskId": rid,
            "demandRevision": 1,
        }
        return conv_id, rid, ws_path, execution, frozen, call_ctx

    def _run_agent_schedule_op(
        self,
        cid: str,
        operation: str,
        tool_name: str,
        args: dict,
        *,
        decision: str = "allow",
        overrides: dict | None = None,
    ):
        run_id = "run-" + uuid.uuid4().hex[:10]
        permissions.freeze(run_id, cid)
        permissions.bind_intent(run_id, cid, "scheduled task management", verified=True)
        body = dict(
            operation=operation,
            context=dict(
                sessionId=cid,
                runId=run_id,
                actionId="act-" + run_id,
                tool=tool_name,
                nativeExecutor=True,
                role="executor",
            ),
            args=args,
        )
        seen = {}
        done = threading.Event()

        def responder():
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not done.is_set():
                pending = [
                    r for r in permissions.listing(session=cid)
                    if r["runId"] == run_id and r["state"] == "pending"
                ]
                if pending:
                    req = pending[0]
                    seen["request"] = req
                    payload = {"decision": decision, "fingerprint": req["fingerprint"]}
                    if overrides is not None:
                        payload["overrides"] = overrides
                    try:
                        seen["decide"] = permissions.route("POST", [req["id"]], payload)
                    except W.Problem as err:
                        seen["decide_error"] = (err.status, err.code, err.message)
                        permissions.route("POST", [req["id"]], {"decision": "deny", "fingerprint": req["fingerprint"]})
                    return
                time.sleep(0.02)

        worker = threading.Thread(target=responder, daemon=True)
        worker.start()
        try:
            res = agent_gateway.dispatch(cid, body, lambda: None, self.sv)
        finally:
            done.set()
            worker.join(timeout=3.0)
        return res, seen

    def _insert_run(self, plan: dict, **fields) -> dict:
        record = dict(
            id="run" + uuid.uuid4().hex[:24],
            planId=plan["id"],
            planRevision=plan["revision"],
            plan=plan,
            source="scheduled",
            scheduledAt=int(time.time()) - 3600,
            missedRunId=None,
            triggeredAt=time.time() - 3600,
            startedAt=time.time() - 3599,
            endedAt=None,
            conversationId=plan["conversationId"],
            runId="dead-native-01",
            activeRunId="dead-native-01",
            dispatchReceiptId="schedule_dead_01",
            dispatchState="accepted",
            state="waiting",
            reasonCode="response_required",
            reason="waiting for reply",
            execution=None,
        )
        record.update(fields)
        with scheduled_tasks._database(write=True) as db:
            db.execute(
                "INSERT INTO runs(id,plan_id,trigger_key,state,data) VALUES(?,?,?,?,?)",
                (
                    record["id"],
                    plan["id"],
                    "seed:" + record["id"],
                    record["state"],
                    json.dumps(record, ensure_ascii=False),
                ),
            )
        return record

    # ── 1. P0-1 & P0-2: Real local script execution in ordinary full scheduled run ──

    def test_p0_1_p0_2_ordinary_full_executes_real_script_and_writes_output(self):
        self._set_global_mode("full")
        task_dir = (self.root / "local-runner").resolve()
        task_dir.mkdir(parents=True, exist_ok=True)
        out_file = task_dir / "output.txt"
        script_file = task_dir / "runner.py"
        script_file.write_text(
            "from pathlib import Path\n"
            "Path('output.txt').write_text('SCRIPT_RAN_OK', encoding='utf-8')\n"
            "print('RUNNER_STDOUT_OK')\n",
            encoding="utf-8",
        )

        plan = self._create_plan(
            title="Full Ordinary Script Execution",
            instructions=f"Execute {script_file}",
            target={"projectId": None},
            authority={
                "mode": "full",
                "expectedRevision": permissions.default_profile()["revision"],
                "write": True,
                "execute": True,
            },
        )
        self.assertEqual(plan["authority"]["sandboxMode"], "danger-full-access")

        conv_id, _, ws_path, execution, frozen, call_ctx = self._prepare_sched_ctx(plan, register_runtime=True)
        self.assertEqual(execution["authority"]["sandboxMode"], "danger-full-access")
        self.assertEqual(frozen["sandboxMode"], "danger-full-access")

        tok = T.set_call(call_ctx)
        try:
            self.assertEqual(permissions.effective_mode(), "full")
            self.assertEqual(permissions.effective_sandbox(), "danger-full-access")

            # 1a. Execute real Python script in external local folder via project_shell.run
            shell_res = project_shell.run(
                ws_path,
                cwd=str(task_dir),
                argv=[sys.executable, str(script_file)],
            )
            self.assertTrue(shell_res.get("ok"), shell_res)
            self.assertEqual(shell_res.get("exitCode"), 0, shell_res)
            self.assertEqual(shell_res.get("sandboxMode"), "danger-full-access", shell_res)
            self.assertIn("RUNNER_STDOUT_OK", shell_res.get("output", "") + shell_res.get("stdout", ""))
            self.assertTrue(out_file.is_file(), "Script output file must be written on host filesystem (no AppContainer hijack)")
            self.assertEqual(out_file.read_text(encoding="utf-8"), "SCRIPT_RAN_OK")

            # 1b. Execute inside own workResource (no cwd)
            own_res = project_shell.run(
                ws_path,
                argv=[sys.executable, "-c", "print('OWN_DIR_OK')"],
            )
            self.assertTrue(own_res.get("ok"), own_res)
            self.assertIn("OWN_DIR_OK", own_res.get("output", "") + own_res.get("stdout", ""))

            # 1c. project_processes.start is no longer blocked by 403 shell_scope
            proc_res = project_processes.start(
                ws_path,
                call_ctx,
                {
                    "argv": [sys.executable, "-c", "print('PROC_START_OK')"],
                    "timeout": 15,
                    "yield_time_ms": 5000,
                    "outside_reason": "run local script",
                    "cwd": str(task_dir),
                },
                self.sv._resolve_sid(conv_id),
                lambda: None,
            )
            self.assertTrue(proc_res.get("ok"), proc_res)
            self.assertIn("PROC_START_OK", proc_res.get("output", ""))
        finally:
            T.reset_call(tok)

        # 1d. Execute-only (write=False, execute=True) still runs shell commands while blocking writes
        exec_only = self._create_plan(
            title="Full Execute Only",
            target={"projectId": None},
            authority={
                "mode": "full",
                "expectedRevision": permissions.default_profile()["revision"],
                "write": False,
                "execute": True,
            },
        )
        _, _, ws_eo, _, _, ctx_eo = self._prepare_sched_ctx(exec_only)
        tok_eo = T.set_call(ctx_eo)
        try:
            eo_res = project_shell.run(ws_eo, argv=[sys.executable, "-c", "print('EXEC_ONLY_OK')"])
            self.assertTrue(eo_res.get("ok"), eo_res)
            self.assertIn("EXEC_ONLY_OK", eo_res.get("output", "") + eo_res.get("stdout", ""))
        finally:
            T.reset_call(tok_eo)

    # ── 2. P0-2 & P2-8b: 3x3 global x plan matrix (mode + sandboxMode) & independent survival ──

    def test_p0_2_p2_8b_three_by_three_matrix_sandbox_parity_and_independent_survival(self):
        modes = ("ask", "auto", "full")
        for g_mode in modes:
            gp = self._set_global_mode(g_mode)
            for p_mode in modes:
                with self.subTest(global_mode=g_mode, plan_mode=p_mode):
                    ind = permissions.RANK[p_mode] > permissions.RANK[g_mode]
                    plan = self._create_plan(
                        title=f"mat-{g_mode}-{p_mode}",
                        target={"projectId": None},
                        authority={
                            "mode": p_mode,
                            "expectedRevision": gp["revision"],
                            "write": True,
                            "execute": True,
                            **({"independent": True} if ind else {}),
                        },
                    )
                    expected_sb = "danger-full-access" if p_mode == "full" else "workspace-write"
                    self.assertEqual(plan["authority"]["mode"], p_mode)
                    self.assertEqual(plan["authority"]["sandboxMode"], expected_sb)

                    cid, _, _, execution, frozen, ctx = self._prepare_sched_ctx(plan)
                    self.assertEqual(execution["authority"]["mode"], p_mode)
                    self.assertEqual(execution["authority"]["sandboxMode"], expected_sb)

                    # Zero "full" leak to external CLIs via permissions.profile(cid) when plan < global!
                    prof = permissions.profile(cid)
                    self.assertEqual(prof["mode"], p_mode)
                    self.assertEqual(prof["sandboxMode"], expected_sb)
                    self.assertEqual(frozen["mode"], p_mode)
                    self.assertEqual(frozen["sandboxMode"], expected_sb)

                    tok = T.set_call(ctx)
                    try:
                        self.assertEqual(permissions.effective_mode(), p_mode)
                        self.assertEqual(permissions.effective_sandbox(), expected_sb)
                    finally:
                        T.reset_call(tok)

        # Read-only matrix spot-check: write=False and execute=False -> sandboxMode="read-only"
        gp = self._set_global_mode("full")
        ro_plan = self._create_plan(
            title="matrix-readonly",
            authority={
                "mode": "full",
                "expectedRevision": gp["revision"],
                "write": False,
                "execute": False,
            },
        )
        self.assertEqual(ro_plan["authority"]["sandboxMode"], "read-only")
        cid_ro, _, _, exec_ro, frz_ro, ctx_ro = self._prepare_sched_ctx(ro_plan)
        self.assertEqual(exec_ro["authority"]["sandboxMode"], "read-only")
        self.assertEqual(permissions.profile(cid_ro)["sandboxMode"], "read-only")
        self.assertEqual(frz_ro["sandboxMode"], "read-only")
        tok_ro = T.set_call(ctx_ro)
        try:
            self.assertEqual(permissions.effective_sandbox(), "read-only")
        finally:
            T.reset_call(tok_ro)

        # P2-8b: independent=True saved while global==full MUST persist and survive global drop full->ask
        gp = self._set_global_mode("full")
        indep_plan = self._create_plan(
            title="indep-under-full",
            authority={
                "mode": "full",
                "expectedRevision": gp["revision"],
                "write": True,
                "execute": True,
                "independent": True,
            },
        )
        self.assertIs(indep_plan["authority"].get("independent"), True)
        self.assertEqual(indep_plan["authority"]["sandboxMode"], "danger-full-access")

        self._set_global_mode("ask")
        cid_i, _, _, exec_i, frz_i, ctx_i = self._prepare_sched_ctx(indep_plan)
        self.assertEqual(exec_i["authority"]["mode"], "full")
        self.assertEqual(exec_i["authority"]["sandboxMode"], "danger-full-access")
        self.assertIs(exec_i["authority"].get("independent"), True)
        self.assertEqual(permissions.profile(cid_i)["mode"], "full")
        self.assertEqual(permissions.profile(cid_i)["sandboxMode"], "danger-full-access")
        self.assertEqual(frz_i["mode"], "full")
        self.assertEqual(frz_i["sandboxMode"], "danger-full-access")
        tok_i = T.set_call(ctx_i)
        try:
            self.assertEqual(permissions.effective_mode(), "full")
            self.assertEqual(permissions.effective_sandbox(), "danger-full-access")
        finally:
            T.reset_call(tok_i)

    # ── 3. P0-3: Ordinary approval preserves write/execute, defaults, overrides, CLI & MCP schema ──

    def test_p0_3_approval_preserves_write_execute_overrides_cli_and_mcp_schema(self):
        self._set_global_mode("full")
        cid = self._make_ordinary_chat("ordinary-full-chat", mode="full")
        custom_dir = (self.root / "approval-folder").resolve()
        custom_dir.mkdir(parents=True, exist_ok=True)

        # 3a. Omitting write/execute under mode="full" defaults to True/True; approving identical authority
        #     preserves write=True, execute=True with authorityOverridden NOT set!
        res1, seen1 = self._run_agent_schedule_op(
            cid,
            "schedule-create",
            "create_scheduled_task",
            {
                "title": "Ordinary Full Default",
                "instructions": "Run routine check",
                "frequency": "daily",
                "time": "10:00",
                "timezone": "Asia/Shanghai",
            },
            overrides={"authority": {"mode": "full", "write": True, "execute": True}},
        )
        self.assertTrue(res1["ok"], res1)
        self.assertEqual(seen1["request"]["action"]["authority"], {"mode": "full", "write": True, "execute": True})
        self.assertEqual(res1["authority"], {"mode": "full", "write": True, "execute": True})
        self.assertFalse(res1.get("authorityOverridden"), res1)

        # 3b. Explicit write=False / execute=False MUST still be respected even under full/auto
        res_explicit_false, seen_ef = self._run_agent_schedule_op(
            cid,
            "schedule-create",
            "create_scheduled_task",
            {
                "title": "Explicit Read Only",
                "instructions": "Read only check",
                "frequency": "daily",
                "time": "10:15",
                "timezone": "Asia/Shanghai",
                "mode": "auto",
                "write": False,
                "execute": False,
            },
        )
        self.assertTrue(res_explicit_false["ok"], res_explicit_false)
        self.assertEqual(seen_ef["request"]["action"]["authority"], {"mode": "auto", "write": False, "execute": False})
        self.assertEqual(res_explicit_false["authority"], {"mode": "auto", "write": False, "execute": False})

        # 3c. overrides.enabled (True/False) and overrides.workingDirectory + independent on approval card
        res_ov, _ = self._run_agent_schedule_op(
            cid,
            "schedule-create",
            "create_scheduled_task",
            {
                "title": "Approval Overrides Plan",
                "instructions": "Run inside overridden folder",
                "frequency": "daily",
                "time": "11:00",
                "timezone": "Asia/Shanghai",
                "enabled": True,
                "mode": "full",
            },
            overrides={
                "enabled": False,
                "workingDirectory": str(custom_dir),
                "authority": {"mode": "full", "write": True, "execute": True, "independent": True},
            },
        )
        self.assertTrue(res_ov["ok"], res_ov)
        self.assertFalse(res_ov["plan"]["enabled"])
        self.assertIsNone(res_ov["plan"]["nextRunAt"])
        self.assertEqual(res_ov["plan"]["target"]["workingDirectory"], str(custom_dir))
        self.assertEqual(res_ov["plan"]["target"]["path"], str(custom_dir))
        self.assertIs(res_ov["authority"].get("independent"), True)
        thread_ov = W.registry()["threads"][res_ov["plan"]["conversationId"]]
        self.assertEqual(thread_ov["workResource"]["path"], str(custom_dir))

        # Toggle enabled False -> True via approval override
        res_enable, _ = self._run_agent_schedule_op(
            cid,
            "schedule-create",
            "create_scheduled_task",
            {
                "title": "Enable On Approve",
                "instructions": "Start active",
                "frequency": "daily",
                "time": "11:30",
                "timezone": "Asia/Shanghai",
                "enabled": False,
                "working_directory": str(custom_dir),
            },
            overrides={"enabled": True, "workingDirectory": None},
        )
        self.assertTrue(res_enable["ok"], res_enable)
        self.assertTrue(res_enable["plan"]["enabled"])
        self.assertIsNotNone(res_enable["plan"]["nextRunAt"])
        self.assertNotIn("workingDirectory", res_enable["plan"]["target"])

        # 3d. _resolve_agent_model_profile & approval accept cli:<id> engines
        fake_probe = {"installed": True, "name": "DemoCLI", "defaultModel": "demo-v1", "defaultEffort": "medium"}
        with patch.object(cli_engines, "probe_engine", return_value=fake_probe):
            res_cli, seen_cli = self._run_agent_schedule_op(
                cid,
                "schedule-create",
                "create_scheduled_task",
                {
                    "title": "CLI Engine Plan",
                    "instructions": "Use CLI engine",
                    "frequency": "daily",
                    "time": "12:00",
                    "timezone": "Asia/Shanghai",
                    "model_profile_id": "cli:demo:fast",
                },
            )
            self.assertTrue(res_cli["ok"], res_cli)
            self.assertEqual(seen_cli["request"]["action"]["modelProfileId"], "cli:demo:fast")
            self.assertEqual(res_cli["plan"]["modelProfileId"], "cli:demo:fast")

        # 3e. MCP server inputSchema declares all required parameters & mcp_bridge forwards working_directory
        sched_tools = {t["name"]: t for t in modot_mcp_server.enabled_tools(["schedules"])}
        self.assertIn("modot_create_scheduled_task", sched_tools)
        props = sched_tools["modot_create_scheduled_task"]["inputSchema"]["properties"]
        for key in ("mode", "write", "execute", "target_scope", "use_current_worktree", "working_directory"):
            self.assertIn(key, props, f"Missing {key!r} in modot_create_scheduled_task schema")

        captured_bridge = {}

        def fake_agent_invoke(conv_id, op, mapped, sv, validate_live):
            captured_bridge["op"] = op
            captured_bridge["mapped"] = dict(mapped)
            return {"ok": True}

        with patch.object(scheduled_tasks, "agent_invoke", side_effect=fake_agent_invoke):
            bridge_res = mcp_bridge.dispatch_mcp_call(
                {"conversationId": cid, "runId": "mcp-run-1", "groups": ["schedules"], "external": True, "token": ""},
                {
                    "tool": "modot_create_scheduled_task",
                    "arguments": {
                        "title": "MCP Bridge Forward",
                        "instructions": "Check forwarding",
                        "frequency": "daily",
                        "time": "12:30",
                        "working_directory": str(custom_dir),
                        "mode": "full",
                        "write": True,
                        "execute": True,
                    },
                    "conversationId": cid,
                    "runId": "mcp-run-1",
                },
                self.sv,
            )
        self.assertTrue(bridge_res.get("ok"), bridge_res)
        self.assertEqual(captured_bridge["mapped"].get("working_directory"), str(custom_dir))
        self.assertEqual(captured_bridge["mapped"].get("mode"), "full")
        self.assertIs(captured_bridge["mapped"].get("write"), True)
        self.assertIs(captured_bridge["mapped"].get("execute"), True)

    # ── 4. P0-4: projects.open_folder primary folder allows write=True, execute=True ──

    def test_p0_4_opened_folder_project_allows_write_execute_and_runs_script(self):
        gp = self._set_global_mode("full")
        proj_dir = (self.root / "opened-project").resolve()
        proj_dir.mkdir(parents=True, exist_ok=True)
        script_file = proj_dir / "job.py"
        script_file.write_text(
            "from pathlib import Path\n"
            "Path('ran.txt').write_text('OPENED_FOLDER_OK', encoding='utf-8')\n"
            "print('PROJ_SCRIPT_OK')\n",
            encoding="utf-8",
        )

        opened = projects.open_folder(str(proj_dir), confirm=True)
        proj_id = opened["id"]
        primary_rid = opened["folderResourceId"]
        # Confirm open_folder left legacy flags False on primary resource
        self.assertFalse(opened["resources"][primary_rid].get("write"))
        self.assertFalse(opened["resources"][primary_rid].get("execute"))

        # Creating scheduled plan with write=True, execute=True MUST succeed (no 403 schedule_authority_exceeded!)
        plan = self._create_plan(
            title="Opened Project Full Plan",
            instructions="Run job.py in project",
            target={"projectId": proj_id},
            authority={
                "mode": "full",
                "expectedRevision": gp["revision"],
                "write": True,
                "execute": True,
            },
        )
        self.assertEqual(plan["target"]["projectId"], proj_id)
        self.assertTrue(plan["authority"]["write"])
        self.assertTrue(plan["authority"]["execute"])

        conv_id, _, ws_path, execution, _, ctx = self._prepare_sched_ctx(plan)
        self.assertTrue(execution["authority"]["write"])
        self.assertTrue(execution["authority"]["execute"])
        scope = projects.scope(conv_id)
        primary_scoped = next(r for r in scope["resources"] if r["id"] == primary_rid)
        self.assertTrue(primary_scoped["write"])
        self.assertTrue(primary_scoped["execute"])

        tok = T.set_call(ctx)
        try:
            res = project_shell.run(ws_path, resource_id=primary_rid, argv=[sys.executable, "job.py"])
            self.assertTrue(res.get("ok"), res)
            self.assertIn("PROJ_SCRIPT_OK", res.get("output", "") + res.get("stdout", ""))
            self.assertEqual((proj_dir / "ran.txt").read_text(encoding="utf-8"), "OPENED_FOLDER_OK")

            wres = code_service.invoke(
                ws_path, "write", primary_rid, relative_path="written.txt", text="WRITE_OK", create=True
            )
            self.assertTrue(wres.get("ok"), wres)
            self.assertEqual((proj_dir / "written.txt").read_text(encoding="utf-8"), "WRITE_OK")
        finally:
            T.reset_call(tok)

        # Contrast: non-primary secondary attached resource without write/execute STILL blocks under auto mode
        extra_dir = (self.root / "secondary-ro").resolve()
        extra_dir.mkdir(parents=True, exist_ok=True)
        _, extra_res = projects.route(
            "POST", ["projects", proj_id, "resources"], {"path": str(extra_dir), "kind": "code"}
        )
        projects.route(
            "POST",
            ["projects", proj_id, "resources", extra_res["id"], "permission"],
            {"permission": "read", "confirm": True},
        )
        self._set_global_mode("auto")
        code_rej, err_rej = self.sched("POST", body={
            "title": "Secondary RO Reject",
            "instructions": "should reject",
            "timing": {"frequency": "daily", "time": "13:00", "timezone": "UTC"},
            "target": {"projectId": proj_id, "resourceId": extra_res["id"]},
            "authority": {
                "mode": "auto",
                "expectedRevision": permissions.default_profile()["revision"],
                "write": True,
                "execute": False,
            },
            "confirm": True,
        })
        self.assertEqual((code_rej, err_rej.get("code")), (403, "schedule_authority_exceeded"))

    # ── 5. P1-5: read_local_file & execution tools work in scheduled runs; anti-recursion stays blocked ──

    def test_p1_5_read_local_file_works_while_schedule_crud_anti_recursion_stays_blocked(self):
        self._set_global_mode("full")
        ext_file = (self.root / "outside-note.txt").resolve()
        ext_file.write_text("LOCAL_READ_CONTENT_OK\n", encoding="utf-8")

        plan = self._create_plan(title="Execution Tools Parity")
        conv_id, _, ws_path, _, _, ctx = self._prepare_sched_ctx(plan, tool="read_local_file")
        s_dir = self.sv._resolve_sid(conv_id)
        rt = RT.register(s_dir, os.getpid(), policy="workspace")
        rid = rt["run_id"]
        permissions.freeze(rid, conv_id)
        permissions.bind_intent(rid, conv_id, "read external file", verified=True)

        sess_obj = SESS.Session(s_dir)
        sess_obj.run_id = rid
        sess_obj.task_input = {"id": rid, "revision": 1, "kind": "new", "title": "test"}
        sess_obj.context_sources = []
        sess_obj.context_preferences = {"effective": {"skills": False, "facts": False}}

        reg = T.default_registry(Path(ws_path), no_stage=True, policy_mode="workspace")
        with patch.dict(os.environ, {"MODOT_DISABLE_DESKTOP_TOOLS": ""}, clear=False):
            core = executor_core.ExecutorCore(sess_obj, Path(ws_path))
            core.install(reg)

        installed = set(reg.names())
        self.assertIn("read_local_file", installed)
        self.assertIn("download_project_file", installed)
        self.assertIn("open_workroom_file", installed)
        self.assertIn("export_artifact_to_project", installed)
        self.assertIn("run_project_shell", installed)

        # Schedule CRUD anti-recursion tools MUST remain excluded
        for forbidden in (
            "list_scheduled_tasks",
            "create_scheduled_task",
            "run_scheduled_task_now",
            "toggle_scheduled_task",
            "delete_scheduled_task",
        ):
            self.assertNotIn(forbidden, installed)

        # Interactive management guard still rejects scheduled threads; execution guard allows them
        sched_thread = projects.conversation(conv_id)
        self.assertFalse(project_download.accepts_thread(sched_thread))

        tok = T.set_call({**ctx, "runId": rid, "tool": "read_local_file"})
        try:
            # live_guard no longer blindly throws 403 approval_revoked
            conversation_access.live_guard(sess_obj, full=False)

            # Invoking read_local_file reads real local file cleanly
            read_tool = reg.get("read_local_file")
            read_out = read_tool.fn(local_path=str(ext_file))
            self.assertTrue(read_out.get("ok"), read_out)
            self.assertIn("LOCAL_READ_CONTENT_OK", read_out.get("text", ""))
        finally:
            T.reset_call(tok)

        # Direct schedule-create dispatch from inside scheduled conversation MUST still fail 403
        with self.assertRaises(W.Problem) as rec_err:
            agent_gateway.dispatch(
                conv_id,
                {
                    "operation": "schedule-create",
                    "context": {
                        "sessionId": conv_id,
                        "runId": rid,
                        "actionId": "act-rec",
                        "tool": "create_scheduled_task",
                        "nativeExecutor": True,
                        "role": "executor",
                    },
                    "args": {
                        "title": "Recursive Plan",
                        "instructions": "must fail",
                        "frequency": "daily",
                        "time": "10:00",
                        "timezone": "UTC",
                    },
                },
                lambda: None,
                self.sv,
            )
        self.assertEqual((rec_err.exception.status, rec_err.exception.code), (403, "schedule_agent_denied"))

    # ── 6. P1-6 & P2-8a: workingDirectory target, protected rejection, target rebind, enabled edit ──

    def test_p1_6_p2_8a_working_directory_target_rebind_and_enabled_edit(self):
        gp = self._set_global_mode("full")
        dir_a = (self.root / "wd-alpha").resolve()
        dir_b = (self.root / "wd-beta").resolve()
        proj_dir = (self.root / "wd-project").resolve()
        for d in (dir_a, dir_b, proj_dir):
            d.mkdir(parents=True, exist_ok=True)
        not_a_dir = (self.root / "plain.txt").resolve()
        not_a_dir.write_text("file", encoding="utf-8")

        # 6a. Protected baseline path & invalid workingDirectory rejected
        with patch.object(baseline, "hit", return_value={"why": "protected system path"}):
            c_prot, e_prot = self.sched("POST", body={
                "title": "Protected WD",
                "instructions": "test",
                "timing": {"frequency": "daily", "time": "09:00", "timezone": "UTC"},
                "target": {"projectId": None, "workingDirectory": str(dir_a)},
                "authority": {"mode": "full", "expectedRevision": gp["revision"], "write": True, "execute": True},
                "confirm": True,
            })
            self.assertEqual((c_prot, e_prot.get("code")), (403, "resource_denied"))

        c_file, e_file = self.sched("POST", body={
            "title": "File Not Dir",
            "instructions": "test",
            "timing": {"frequency": "daily", "time": "09:00", "timezone": "UTC"},
            "target": {"projectId": None, "workingDirectory": str(not_a_dir)},
            "authority": {"mode": "full", "expectedRevision": gp["revision"], "write": True, "execute": True},
            "confirm": True,
        })
        self.assertEqual((c_file, e_file.get("code")), (400, "invalid_schedule_target"))

        # 6b. Create paused ordinary plan, seed conversation history, then rebind across targets!
        plan = self._create_plan(
            title="Rebind Lifecycle Plan",
            enabled=False,
            target={"projectId": None},
        )
        conv_id = plan["conversationId"]
        conv_dir = self.sv._resolve_sid(conv_id)
        marker_line = json.dumps({"seq": 1, "act": "user", "text": "HISTORY_MUST_SURVIVE"}) + "\n"
        (conv_dir / "events.jsonl").write_text(marker_line, encoding="utf-8")

        # P2-8a: Editing paused plan WITHOUT enabled keeps paused; WITH enabled=True activates with nextRunAt!
        c_keep, kept = self.sched("POST", f"/{plan['id']}", body={
            "expectedRevision": plan["revision"],
            "title": plan["title"],
            "instructions": plan["instructions"],
            "timing": plan["timing"],
            "target": {"projectId": None, "workingDirectory": str(dir_a)},
            "authority": {"mode": "full", "expectedRevision": gp["revision"], "write": True, "execute": True},
            "confirm": True,
        })
        self.assertEqual(c_keep, 200, kept)
        self.assertFalse(kept["enabled"])
        self.assertIsNone(kept["nextRunAt"])
        self.assertEqual(kept["target"]["workingDirectory"], str(dir_a))
        self.assertEqual(W.registry()["threads"][conv_id]["workResource"]["path"], str(dir_a))

        # Verify prepare() works immediately after rebind to dir_a
        _, _, _, exec_a, _, _ = self._prepare_sched_ctx(kept)
        self.assertEqual(exec_a["path"], str(dir_a))

        # Rebind dir_a -> dir_b AND enable via edit payload (P2-8a!)
        c_b, plan_b = self.sched("POST", f"/{plan['id']}", body={
            "expectedRevision": kept["revision"],
            "title": kept["title"],
            "instructions": kept["instructions"],
            "timing": kept["timing"],
            "enabled": True,
            "target": {"projectId": None, "workingDirectory": str(dir_b)},
            "authority": {"mode": "full", "expectedRevision": gp["revision"], "write": True, "execute": True},
            "confirm": True,
        })
        self.assertEqual(c_b, 200, plan_b)
        self.assertTrue(plan_b["enabled"])
        self.assertIsNotNone(plan_b["nextRunAt"])
        self.assertEqual(plan_b["target"]["workingDirectory"], str(dir_b))
        _, _, _, exec_b, _, _ = self._prepare_sched_ctx(plan_b)
        self.assertEqual(exec_b["path"], str(dir_b))

        # Rebind dir_b -> registered project
        opened = projects.open_folder(str(proj_dir), confirm=True)
        c_p, plan_p = self.sched("POST", f"/{plan['id']}", body={
            "expectedRevision": plan_b["revision"],
            "title": plan_b["title"],
            "instructions": plan_b["instructions"],
            "timing": plan_b["timing"],
            "enabled": True,
            "target": {"projectId": opened["id"]},
            "authority": {"mode": "full", "expectedRevision": gp["revision"], "write": True, "execute": True},
            "confirm": True,
        })
        self.assertEqual(c_p, 200, plan_p)
        self.assertEqual(plan_p["target"]["projectId"], opened["id"])
        self.assertEqual(W.registry()["threads"][conv_id]["projectId"], opened["id"])
        self.assertNotIn("workResource", W.registry()["threads"][conv_id])
        _, _, _, exec_p, _, _ = self._prepare_sched_ctx(plan_p)
        self.assertEqual(exec_p["projectId"], opened["id"])
        self.assertEqual(exec_p["path"], str(proj_dir))

        # Rebind project -> back to independent ordinary directory
        c_ind, plan_ind = self.sched("POST", f"/{plan['id']}", body={
            "expectedRevision": plan_p["revision"],
            "title": plan_p["title"],
            "instructions": plan_p["instructions"],
            "timing": plan_p["timing"],
            "enabled": True,
            "target": {"projectId": None},
            "authority": {"mode": "full", "expectedRevision": gp["revision"], "write": True, "execute": True},
            "confirm": True,
        })
        self.assertEqual(c_ind, 200, plan_ind)
        self.assertIsNone(plan_ind["target"]["projectId"])
        self.assertNotIn("workingDirectory", plan_ind["target"])
        _, _, _, exec_ind, _, _ = self._prepare_sched_ctx(plan_ind)
        self.assertIsNone(exec_ind["projectId"])
        # Conversation ID & history preserved 100% intact across all rebinds
        self.assertEqual(plan_ind["conversationId"], conv_id)
        self.assertIn("HISTORY_MUST_SURVIVE", (conv_dir / "events.jsonl").read_text(encoding="utf-8"))

        # Active run MUST reject target rebind with 409 schedule_active_run
        RT.register(conv_dir, os.getpid())
        c_busy, e_busy = self.sched("POST", f"/{plan['id']}", body={
            "expectedRevision": plan_ind["revision"],
            "title": plan_ind["title"],
            "instructions": plan_ind["instructions"],
            "timing": plan_ind["timing"],
            "target": {"projectId": None, "workingDirectory": str(dir_a)},
            "authority": {"mode": "full", "expectedRevision": gp["revision"], "write": True, "execute": True},
            "confirm": True,
        })
        self.assertEqual((c_busy, e_busy.get("code")), (409, "schedule_active_run"))

        # Agent create_scheduled_task with working_directory binds cleanly
        chat_cid = self._make_ordinary_chat("wd-agent-chat", mode="full")
        res_wd, seen_wd = self._run_agent_schedule_op(
            chat_cid,
            "schedule-create",
            "create_scheduled_task",
            {
                "title": "Agent Bound Folder",
                "instructions": "Run in folder A",
                "frequency": "daily",
                "time": "14:00",
                "timezone": "Asia/Shanghai",
                "working_directory": str(dir_a),
            },
        )
        self.assertTrue(res_wd["ok"], res_wd)
        self.assertEqual(seen_wd["request"]["action"]["workingDirectory"], str(dir_a))
        self.assertIn("本地目录", seen_wd["request"]["action"]["targetLabel"])
        self.assertEqual(res_wd["plan"]["target"]["workingDirectory"], str(dir_a))

    # ── 7. P1-7b: Dead waiting/unknown settled cleanly; live & unresolved dispatches preserved ──

    def test_p1_7b_dead_waiting_no_overlap_deadlock_while_live_and_unresolved_preserved(self):
        self._set_global_mode("full")
        plan = self._create_plan(title="Overlap Recovery Plan")
        conv_dir = self.sv._resolve_sid(plan["conversationId"])

        # 7a. Dead-process waiting run -> _claim_due() settles it & queues fresh scheduled run
        stale_w1 = self._insert_run(plan, state="waiting", dispatchState="accepted")
        now_ts = int(time.time())
        with scheduled_tasks._database(write=True) as db:
            db.execute("UPDATE plans SET next_due=? WHERE id=?", (now_ts - 1, plan["id"]))

        sched = scheduled_tasks.Scheduler(self.sv)
        sched.started_at = time.time() - 60
        sched._claim_due(time.time())

        _, w1_after = self.sched("GET", f"/{plan['id']}/runs/{stale_w1['id']}")
        self.assertEqual(w1_after["state"], "stopped")
        self.assertEqual(w1_after["reasonCode"], "superseded_by_schedule")
        _, runs_after_due = self.sched("GET", f"/{plan['id']}/runs")
        newest_due = runs_after_due["runs"][0]
        self.assertEqual(newest_due["source"], "scheduled")
        self.assertEqual(newest_due["state"], "queued")

        # Mark that queued run completed so we can test manual run-now next
        with scheduled_tasks._database(write=True) as db:
            scheduled_tasks._put_run(db, newest_due, state="completed", dispatchState="accepted")

        # 7b. Dead-process waiting & unknown (accepted) runs -> POST /run-now settles & queues cleanly
        stale_w2 = self._insert_run(plan, state="waiting", dispatchState="accepted")
        stale_u2 = self._insert_run(plan, state="unknown", dispatchState="accepted")
        c_rn, r_rn = self.sched("POST", f"/{plan['id']}/run-now", {
            "expectedRevision": plan["revision"],
            "requestId": "manual-clear-stale-01",
        })
        self.assertEqual((c_rn, r_rn["state"]), (202, "queued"), r_rn)
        self.assertEqual(self.sched("GET", f"/{plan['id']}/runs/{stale_w2['id']}")[1]["state"], "stopped")
        self.assertEqual(self.sched("GET", f"/{plan['id']}/runs/{stale_u2['id']}")[1]["state"], "stopped")
        with scheduled_tasks._database(write=True) as db:
            scheduled_tasks._put_run(db, r_rn, state="completed", dispatchState="accepted")

        # 7c. Agent run_scheduled_task_now also settles dead waiting run
        chat_cid = self._make_ordinary_chat("agent-run-now-chat", mode="full")
        stale_w3 = self._insert_run(plan, state="waiting", dispatchState="accepted")
        res_arn, _ = self._run_agent_schedule_op(
            chat_cid,
            "schedule-run-now",
            "run_scheduled_task_now",
            {"plan_id": plan["id"], "expected_revision": plan["revision"]},
        )
        self.assertTrue(res_arn["ok"], res_arn)
        self.assertEqual(res_arn["run"]["state"], "queued")
        self.assertEqual(self.sched("GET", f"/{plan['id']}/runs/{stale_w3['id']}")[1]["state"], "stopped")
        with scheduled_tasks._database(write=True) as db:
            r3 = scheduled_tasks._run(db, plan["id"], res_arn["run"]["id"])
            scheduled_tasks._put_run(db, r3, state="completed", dispatchState="accepted")

        # 7d. CRITICAL B06 / P1-15 invariant: unresolved dispatch (state="unknown", dispatchState="unknown")
        #     MUST NOT be auto-settled and MUST keep blocking as overlap!
        unres = self._insert_run(
            plan,
            state="unknown",
            dispatchState="unknown",
            dispatchReceiptId="schedule_unresolved_keep",
            runId=None,
            activeRunId=None,
        )
        c_unres, r_unres = self.sched("POST", f"/{plan['id']}/run-now", {
            "expectedRevision": plan["revision"],
            "requestId": "manual-must-overlap-unres",
        })
        self.assertEqual((c_unres, r_unres["state"], r_unres["reasonCode"]), (202, "skipped", "overlap"))
        self.assertEqual(self.sched("GET", f"/{plan['id']}/runs/{unres['id']}")[1]["state"], "unknown")

        with scheduled_tasks._database(write=True) as db:
            db.execute("UPDATE plans SET next_due=? WHERE id=?", (int(time.time()) - 1, plan["id"]))
        sched._claim_due(time.time())
        _, latest_unres_due = self.sched("GET", f"/{plan['id']}/runs")
        self.assertEqual(latest_unres_due["runs"][0]["state"], "skipped")
        self.assertEqual(latest_unres_due["runs"][0]["reasonCode"], "overlap")
        self.assertEqual(self.sched("GET", f"/{plan['id']}/runs/{unres['id']}")[1]["state"], "unknown")

        # Clear unresolved row to test live active waiting run
        with scheduled_tasks._database(write=True) as db:
            scheduled_tasks._put_run(db, unres, state="stopped", dispatchState="not_dispatched")

        # 7e. Live active waiting run MUST NOT be settled and MUST still return overlap
        RT.register(conv_dir, os.getpid())
        live_wait = self._insert_run(
            plan,
            state="waiting",
            dispatchState="accepted",
            runId=RT.read(conv_dir)["run_id"],
            activeRunId=RT.read(conv_dir)["run_id"],
        )
        c_live, r_live = self.sched("POST", f"/{plan['id']}/run-now", {
            "expectedRevision": plan["revision"],
            "requestId": "manual-must-overlap-live",
        })
        self.assertEqual((c_live, r_live["state"], r_live["reasonCode"]), (202, "skipped", "overlap"))
        self.assertEqual(self.sched("GET", f"/{plan['id']}/runs/{live_wait['id']}")[1]["state"], "waiting")

    # ── 8. P1-7a: Headless auto mode allows scoped non-destructive work & blocks destructive/out-of-scope ──

    def test_p1_7a_auto_mode_scoped_execution_allows_in_scope_and_blocks_destructive_or_external(self):
        self._set_global_mode("auto")
        scoped_dir = (self.root / "auto-scoped").resolve()
        outside_dir = (self.root / "auto-outside").resolve()
        scoped_dir.mkdir(parents=True, exist_ok=True)
        outside_dir.mkdir(parents=True, exist_ok=True)

        plan = self._create_plan(
            title="Auto Scoped Plan",
            target={"projectId": None, "workingDirectory": str(scoped_dir)},
            authority={
                "mode": "auto",
                "expectedRevision": permissions.default_profile()["revision"],
                "write": True,
                "execute": True,
            },
        )
        _, _, _, _, _, ctx = self._prepare_sched_ctx(plan)
        tok = T.set_call(ctx)
        try:
            # In-scope non-destructive command -> auto-allowed (no 180s human hang)
            in_scope_cmd = permissions.rule_review({
                "kind": "host-shell",
                "argv": [sys.executable, "check.py"],
                "cwd": str(scoped_dir),
            })
            self.assertEqual(in_scope_cmd["decision"], "allow", in_scope_cmd)

            # In-scope local write -> auto-allowed
            in_scope_write = permissions.rule_review({
                "kind": "local-write",
                "path": str(scoped_dir / "report.json"),
                "directory": str(scoped_dir),
            })
            self.assertEqual(in_scope_write["decision"], "allow", in_scope_write)

            # Destructive shell command -> MUST NOT auto-allow
            destructive = permissions.rule_review({
                "kind": "host-shell",
                "argv": ["rm", "-rf", "/"],
                "cwd": str(scoped_dir),
            })
            self.assertNotEqual(destructive["decision"], "allow", destructive)

            # Out-of-scope external write -> MUST require human review
            out_of_scope_write = permissions.rule_review({
                "kind": "local-write",
                "path": str(outside_dir / "escape.txt"),
                "directory": str(outside_dir),
            })
            self.assertEqual(out_of_scope_write["decision"], "human", out_of_scope_write)
        finally:
            T.reset_call(tok)

    # ── 9. Safety Negatives: P2-9 write=False, execute=False, prompt-injection, hard baselines ──

    def test_safety_negatives_write_false_execute_false_injection_and_baselines(self):
        gp = self._set_global_mode("full")
        ext_dir = (self.root / "safety-ext").resolve()
        ext_dir.mkdir(parents=True, exist_ok=True)
        ext_file = ext_dir / "must-not-exist.txt"

        # 9a. P2-9: explicit write=False in mode="full" blocks BOTH external AND workspace writes!
        ro_plan = self._create_plan(
            title="Strict ReadOnly Full",
            target={"projectId": None},
            authority={
                "mode": "full",
                "expectedRevision": gp["revision"],
                "write": False,
                "execute": False,
            },
        )
        cid_ro, _, ws_ro, _, _, ctx_ro = self._prepare_sched_ctx(ro_plan, tool="write_project_file")
        own_rid = projects.conversation(cid_ro)["workResource"]["id"]
        tok_ro = T.set_call(ctx_ro)
        try:
            with self.assertRaises(W.Problem) as lfa_err:
                local_file_access.authorize_local_path(str(ext_file), write=True)
            self.assertEqual((lfa_err.exception.status, lfa_err.exception.code), (403, "resource_denied"))

            try:
                res_ext = code_service.invoke(
                    ws_ro, "write", None, relative_path=str(ext_file), text="bypass", create=True
                )
                self.assertFalse(res_ext.get("ok"), res_ext)
            except W.Problem as err:
                self.assertEqual(err.status, 403)
            self.assertFalse(ext_file.exists(), "P2-9 regression: write=False must never write external file!")

            try:
                res_own = code_service.invoke(
                    ws_ro, "write", own_rid, relative_path="blocked.txt", text="nope", create=True
                )
                self.assertFalse(res_own.get("ok"), res_own)
            except W.Problem as err:
                self.assertEqual(err.status, 403)
        finally:
            T.reset_call(tok_ro)

        # 9b. Explicit execute=False in mode="full" blocks project_shell.run & project_processes.start with 403 resource_denied
        no_exec_plan = self._create_plan(
            title="Strict NoExecute Full",
            target={"projectId": None},
            authority={
                "mode": "full",
                "expectedRevision": gp["revision"],
                "write": True,
                "execute": False,
            },
        )
        cid_ne, _, ws_ne, _, _, ctx_ne = self._prepare_sched_ctx(no_exec_plan)
        tok_ne = T.set_call(ctx_ne)
        try:
            with self.assertRaises(W.Problem) as sh_err:
                project_shell.run(ws_ne, cwd=str(ext_dir), argv=[sys.executable, "-c", "print('NO')"])
            self.assertEqual((sh_err.exception.status, sh_err.exception.code), (403, "resource_denied"))

            with self.assertRaises(W.Problem) as pr_err:
                project_processes.start(
                    ws_ne,
                    ctx_ne,
                    {
                        "argv": [sys.executable, "-c", "print('NO')"],
                        "timeout": 10,
                        "outside_reason": "test execute denied",
                        "cwd": str(ext_dir),
                    },
                    self.sv._resolve_sid(cid_ne),
                    lambda: None,
                )
            self.assertEqual((pr_err.exception.status, pr_err.exception.code), (403, "resource_denied"))
        finally:
            T.reset_call(tok_ne)

        # 9c. injectionSuspect STILL forces human review (never auto-allows) even in mode="full", write=True, execute=True!
        full_plan = self._create_plan(
            title="Full Safety Guards",
            target={"projectId": None, "workingDirectory": str(ext_dir)},
            authority={
                "mode": "full",
                "expectedRevision": gp["revision"],
                "write": True,
                "execute": True,
            },
        )
        cid_f, rid_f, _, _, _, ctx_f = self._prepare_sched_ctx(full_plan)
        seen_inj = {}
        err_box = []

        def _call_injected():
            tk = T.set_call(ctx_f)
            try:
                permissions.authorize({
                    "kind": "host-shell",
                    "argv": [sys.executable, "-c", "print('inj')"],
                    "cwd": str(ext_dir),
                    "injectionSuspect": True,
                })
            except W.Problem as exc:
                err_box.append((exc.status, exc.code))
            finally:
                T.reset_call(tk)

        t_inj = threading.Thread(target=_call_injected, daemon=True)
        t_inj.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            pend = [r for r in permissions.listing(session=cid_f) if r["runId"] == rid_f and r["state"] == "pending"]
            if pend:
                seen_inj["req"] = pend[0]
                permissions.route("POST", [pend[0]["id"]], {"decision": "deny", "fingerprint": pend[0]["fingerprint"]})
                break
            time.sleep(0.02)
        t_inj.join(timeout=3.0)
        self.assertIn("req", seen_inj, "injectionSuspect must force human approval even in mode=full!")
        self.assertTrue(seen_inj["req"].get("injectionEscalated"))
        self.assertEqual(err_box, [(403, "approval_denied")])

        # 9d. Hard baselines remain unbypassable in mode="full", write=True, execute=True
        tok_f = T.set_call(ctx_f)
        try:
            with patch.object(baseline, "hit", return_value={"why": "hard protected baseline"}):
                with self.assertRaises(W.Problem) as base_err:
                    local_file_access.authorize_local_path(str(ext_file), write=True)
                self.assertEqual(base_err.exception.status, 403)
        finally:
            T.reset_call(tok_f)


if __name__ == "__main__":
    unittest.main()
