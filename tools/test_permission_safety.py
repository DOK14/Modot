"""Behavioral regressions: fail-closed gates, exact approvals and native isolation."""

import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from loop import permissions as P, policy, baseline, workbench as W
from loop.tools import set_call, reset_call


class PermissionSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="owned-permission-tests-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.patch = patch.object(W.P, "data_root", return_value=self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.owner = dict(runId="a"*32,sessionId="b"*32,actionId="c"*32,tool="owned")
        self.token = set_call(self.owner)
        self.addCleanup(reset_call,self.token)

    def mode(self, value):
        old = P.profile()
        return P.route("POST",[],dict(mode=value,expectedRevision=old["revision"],confirm=True))[1]

    def test_profiles_do_not_depend_on_the_approval_listing(self):
        session = self.owner["sessionId"]
        P.save_new_chat_profile(session, dict(mode="auto", sandboxDraft=True, revision=1))
        with patch.object(P, "listing", side_effect=P.sqlite3.OperationalError("busy")) as listing:
            self.assertEqual(P.read_view({"view": ["profile"]})[1]["mode"], "ask")
            profile = P.read_view({"view": ["profile"]}, session)[1]
            self.assertEqual((profile["mode"], profile["sandboxDraft"]), ("auto", True))
            listing.assert_not_called()
            with self.assertRaises(W.Problem) as err:
                P.read_view({"view": ["requests"]}, session)
            self.assertEqual(err.exception.code, "approval_unavailable")
        self.assertEqual(P.read_view({"view": ["requests"]}, session), (200, {"requests": []}))

    def test_global_approvals_isolate_unreadable_session_without_deciding_it(self):
        for key in ("a", "b"):
            session, run = key * 32, (key + "0") * 16
            P.save_new_chat_profile(session, P.new_chat_profile({"permissionMode": "ask"}))
            P.freeze(run, session)
            request = dict(id=key, sessionId=session, runId=run, state="pending",
                           action={"kind": "owned"}, mode="ask", fingerprint=key, expiresAt=time.time()+60)
            with P.database() as db:
                db.execute("INSERT INTO requests VALUES(?,?,?)", (key, run, json.dumps(request)))

        def states():
            code, view = P.read_view({"view": ["requests"]})
            self.assertEqual(code, 200)
            return {row["id"]: row["state"] for row in view["requests"]}

        path = P._session_path("a" * 32)
        original = path.read_bytes()
        path.write_text("{", encoding="utf-8")
        self.assertEqual(states(), {"a": "unavailable", "b": "pending"})
        with self.assertRaises(W.Problem) as error:
            P.route("POST", ["a"], dict(decision="allow", fingerprint="a"))
        self.assertEqual(error.exception.code, "security_unavailable")
        self.assertEqual(P.route("POST", ["b"], dict(decision="allow", fingerprint="b"))[0], 200)
        path.write_bytes(original)
        self.assertEqual(states(), {"a": "pending", "b": "approved"})

    def test_baseline_logging_failure_still_denies(self):
        with patch.object(baseline,"hit",return_value={"synthetic":True}),patch.object(baseline,"record",side_effect=OSError("owned failure")):
            self.assertFalse(policy.Policy("trusted",root=self.root,rules={}).check("read_file",{"path":str(self.root/"owned")},kind="read")[0])
            from loop.tools import _protected
            self.assertFalse(_protected(self.root/"owned","read")["ok"])

    def test_unisolated_hook_cannot_bypass_controlled_mode(self):
        from loop import hooks
        with patch.object(hooks,"load",return_value={"PreToolUse":[dict(command="echo OWNED_ONLY")]}),patch("subprocess.Popen") as host:
            with self.assertRaises(W.Problem):hooks.run("PreToolUse",{},self.root)
            host.assert_not_called()

    def test_broken_policy_does_not_remove_restrictions(self):
        cfg = self.root/policy.RULES_FILE
        cfg.parent.mkdir(parents=True)
        cfg.write_text("{broken")
        with patch.object(policy,"HOME",self.root/"fake-home"):
            gate = policy.Policy("trusted",root=self.root)
            self.assertTrue(gate.rules["errors"])
            self.assertFalse(gate.check("run_check",{"cmd":["python","-c","print(1)"]},kind="exec")[0])

    def test_default_does_not_migrate_legacy_trusted(self):
        self.assertEqual(P.profile()["mode"],"ask")

    def test_old_full_selector_keeps_its_selected_mode_without_a_second_sandbox_switch(self):
        (P.directory() / "profile.json").write_text(json.dumps({"mode":"full", "revision":5}))
        self.assertEqual(P.effective_sandbox(), "danger-full-access")
        self.assertEqual(P.profile()["mode"], "full")
        for value in ("danger-full-access", ["not-a-mode"]):
            with self.assertRaises(W.Problem):
                P.route("POST", [], dict(sandboxMode=value, expectedRevision=5))
        self.assertEqual(P.profile()["revision"], 5)

    def test_live_raise_and_downgrade_both_take_effect_immediately(self):
        self.mode("full")
        self.assertEqual(P.effective_sandbox(), "danger-full-access")
        self.mode("ask")
        self.assertEqual(P.effective_sandbox(), "workspace-write")
        # 运行中用户主动调高档位立即生效，不再永久锁死在旧档。
        self.mode("full")
        self.assertEqual(P.effective_sandbox(), "danger-full-access")

    def test_chat_selector_overrides_stale_sandbox_field_and_defaults_are_independent(self):
        name = self.owner["sessionId"]
        path = P.directory() / "profile.json"
        path.write_text(json.dumps(dict(mode="auto", sandboxMode="danger-full-access", revision=8)))
        with patch.object(W, "registry", return_value={"threads": {name: {"projectless":True}}}):
            self.assertEqual(P.profile(name)["sandboxMode"], "workspace-write")
            P.change_preset(dict(mode="full", expectedRevision=8, confirm=True))
            self.assertEqual(P.profile(name)["mode"], "auto")
            self.assertEqual(P.new_chat_profile({})["mode"], "full")
            path.write_text(json.dumps(dict(mode="ask", sandboxMode="read-only", revision=8)))
            self.assertEqual(P.profile(name)["sandboxMode"], "workspace-write")
            P.change_preset(dict(mode="ask", expectedRevision=8), name)
            self.assertEqual(P.profile(name)["sandboxMode"], "workspace-write")
            self.assertEqual(P.default_profile()["mode"], "full")
        with self.assertRaises(W.Problem):
            P.new_chat_profile({"permissionMode":"full"})

    def test_sandbox_ceiling_follows_live_raise_but_clamps_child_ceiling(self):
        normal = dict(mode="auto", sandboxMode="workspace-write", revision=7)
        raised = dict(mode="full", sandboxMode="danger-full-access", revision=8)
        self.assertEqual(P._sandbox_ceiling(normal, raised), "danger-full-access")
        child = dict(normal, parentCeiling="auto", parentSandboxCeiling="workspace-write")
        self.assertEqual(P._sandbox_ceiling(child, raised), "workspace-write")

    def test_full_requires_confirmation_and_revision(self):
        with self.assertRaises(W.Problem): P.route("POST",[],dict(mode="full",expectedRevision=1))
        self.mode("auto")
        with self.assertRaises(W.Problem): P.route("POST",[],dict(mode="full",expectedRevision=1,confirm=True))

    def test_live_raise_and_downgrade_apply_immediately_in_current_run(self):
        P.freeze(self.owner["runId"],self.owner["sessionId"])
        self.mode("full")
        self.assertEqual(P.effective_mode(),"full")
        token=set_call(dict(self.owner,runId="d"*32))
        try:
            self.assertEqual(P.effective_mode(),"full")
            self.mode("ask")
            self.assertEqual(P.effective_mode(),"ask")
        finally: reset_call(token)

    def test_broken_permission_profile_denies(self):
        (P.directory()/"profile.json").write_text("[]")
        with self.assertRaises(W.Problem): P.effective_mode()

    def test_auto_review_uses_exact_request_once(self):
        self.mode("auto")
        from loop import plugins
        path=str(Path(__file__).resolve().parents[1]/'examples'/'plugin-catalog'/'studio-v1')
        installed=plugins.install(path,plugins.preview(path)['fingerprint'])
        enabled=plugins.change(installed['id'],dict(expectedRevision=installed['revision'],remoteEnabled=True,confirm=True))
        action=dict(kind="remote-plugin",pluginId=enabled['id'],pluginRevision=enabled['revision'],
                    destination="隔离本机服务:notes",tool="read_note",arguments={"query":"owned"})
        with patch.dict(os.environ, HARNESS_AUTO_LLM_REVIEW="1"), \
             patch.object(P,"_review",return_value=dict(decision="allow",reason="owned fixture")) as reviewer:
            P.authorize(action)
            P.authorize(dict(action,arguments={"query":"different"}))
            self.assertEqual(reviewer.call_count,2)
        rows=P.listing()
        self.assertEqual({r["state"] for r in rows},{"consumed"})
        self.assertNotEqual(rows[0]["fingerprint"],rows[1]["fingerprint"])
        with self.assertRaises(W.Problem): P.route("POST",[rows[0]["id"]],dict(decision="allow",fingerprint=rows[0]["fingerprint"]))

    def test_soft_denial_allows_recovery_and_stops_after_denial_cap(self):
        self.mode("auto")
        with patch.dict(os.environ, HARNESS_AUTO_LLM_REVIEW="1"), \
             patch.object(P,"_review",return_value=dict(decision="deny",reason="owned denial")):
            # 单次拒绝属于软拒绝：返回拒绝原因但不直接杀死整轮。
            with self.assertRaises(W.Problem) as first:
                P.authorize(dict(kind="owned",tool="first"))
            self.assertEqual(first.exception.code, "approval_denied")
            self.assertEqual(P.effective_mode(), "auto")
            # 连续撞拒绝达到上限（MAX_DENIALS_PER_RUN）才停轮，防止失控重试。
            for i in range(1, P.MAX_DENIALS_PER_RUN):
                with self.assertRaises(W.Problem):
                    P.authorize(dict(kind="owned",tool=f"retry-{i}"))
        with self.assertRaises(W.Problem) as stopped:
            P.effective_mode()
        self.assertEqual(stopped.exception.code, "security_stopped")
        self.assertEqual(P.listing()[0]["state"],"denied")

    def test_unavailable_reviewer_never_auto_allows(self):
        self.mode("auto")
        def decide():
            until=time.monotonic()+5
            while time.monotonic()<until:
                rows=P.listing()
                if rows and rows[0]["state"]=="pending":
                    row=rows[0]
                    P.route("POST",[row["id"]],dict(decision="deny",fingerprint=row["fingerprint"]))
                    return
                time.sleep(.02)
        t=threading.Thread(target=decide);t.start()
        with patch.dict(os.environ, HARNESS_AUTO_LLM_REVIEW="1"), \
             patch.object(P,"_review",side_effect=RuntimeError("owned offline")):
            with self.assertRaises(W.Problem): P.authorize(dict(kind="owned"))
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(P.listing()[0]["reviewer"],"human")

    def test_no_model_or_memory_can_grant_via_bad_action(self):
        self.mode("full")
        with self.assertRaises(W.Problem): P.authorize(dict(api_key="sk-"+"a"*48))

    def test_unsupported_transport_has_no_host_fallback(self):
        from loop import safe_executor as X
        with patch("subprocess.Popen") as host:
            with self.assertRaises(W.Problem): X.popen([sys.executable],stdin=-1,stdout=-1,stderr=-1,cwd=self.root)
            host.assert_not_called()

    def test_live_raise_auto_approves_waiting_request(self):
        session = self.owner["sessionId"]
        P.save_new_chat_profile(session, dict(mode="ask", sandboxMode="workspace-write", sandboxDraft=False, revision=1))
        errors = []
        granted = []
        def work():
            token = set_call(self.owner)
            try:
                granted.append(P.authorize(dict(kind="open-local-file", path=str(self.root / "doc.md"))))
            except Exception as exc:
                errors.append(exc)
            finally:
                reset_call(token)
        worker = threading.Thread(target=work)
        worker.start()
        deadline = time.monotonic() + 5
        while not P.listing() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(P.listing())
        # 等待审批期间用户主动切到「完全访问权限」，挂起请求应自动放行而不是杀死整轮。
        P.change_preset(dict(mode="full", expectedRevision=1, confirm=True), session)
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(granted), 1)
        self.assertEqual(P.listing()[0]["state"], "consumed")

    def test_child_inherits_parent_ceiling(self):
        P.freeze(self.owner["runId"],self.owner["sessionId"])
        self.mode("full")
        child={"threads":{"child":dict(subtaskOf=dict(runId=self.owner["runId"],parentId=self.owner["sessionId"]))}}
        with patch.object(W,"registry",return_value=child):
            self.assertEqual(P.freeze("d"*32,"child")["mode"],"ask")
        with patch.object(W,"registry",return_value={"threads":{"child":dict(subtaskOf=dict(runId="missing",parentId=self.owner["sessionId"]))}}):
            with self.assertRaises(W.Problem):P.freeze("e"*32,"child")

    def test_expired_approval_stops_without_execution(self):
        with patch.object(P,"TTL",0):
            with self.assertRaises(W.Problem) as caught:P.authorize(dict(kind="owned"))
        self.assertEqual(caught.exception.code,"approval_expired")
        self.assertEqual(P.listing()[0]["state"],"expired")

    def test_permission_change_revokes_automatic_approval(self):
        self.mode("auto")
        def review(*args):
            self.mode("ask")
            return dict(decision="allow",reason="owned fixture")
        with patch.dict(os.environ, HARNESS_AUTO_LLM_REVIEW="1"), \
             patch.object(P,"_review",side_effect=review):
            with self.assertRaises(W.Problem):P.authorize(dict(kind="owned"))
        self.assertEqual(P.listing()[0]["state"],"revoked")

    def test_human_approval_binds_fingerprint_and_consumes_once(self):
        session = self.owner["sessionId"]
        P.save_new_chat_profile(session, dict(mode="ask", sandboxMode="workspace-write", revision=7))
        self.assertNotEqual(P.default_profile()["revision"], P.profile(session)["revision"])
        errors=[]
        def work():
            token=set_call(self.owner)
            try:P.authorize(dict(kind="owned",arguments={"value":"exact"}))
            except Exception as e:errors.append(e)
            finally:reset_call(token)
        thread=threading.Thread(target=work);thread.start()
        until=time.monotonic()+5
        while not P.listing() and time.monotonic()<until:time.sleep(.02)
        row=P.listing()[0]
        with self.assertRaises(W.Problem):P.route("POST",[row["id"]],dict(decision="allow",fingerprint="wrong"))
        self.assertNotIn("arguments",P.route("GET",[],{})[1]["requests"][0]["action"])
        self.assertEqual(P.route("GET",[row["id"]],{})[1]["action"]["arguments"],{"value":"exact"})
        # The user's UI submits without an L0 tool call in its HTTP thread.
        ui = set_call({})
        try:
            P.route("POST",[row["id"]],dict(decision="allow",fingerprint=row["fingerprint"]))
        finally:
            reset_call(ui)
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors,[])
        self.assertEqual(P.listing()[0]["state"],"consumed")

    def test_remote_plugin_reviews_before_contact_and_reuses_exact_manual_decision(self):
        from loop import plugin_runtime as runtime
        session = self.owner["sessionId"]
        package = dict(id="sample", revision=1, fingerprint="sample", writeEnabled=True)
        target = dict(name="sample", url="https://mcp.example.invalid/tools", transport="http")
        lookup = dict(plugin_id="sample", server="sample")
        events = []
        client = Mock()
        client.request.side_effect = lambda *a: events.append("invoke") or {"content":[]}
        def connect(*args):
            events.append("connect")
            return client
        def permit(action, *, human_only=False, **kwargs):
            events.append("human" if human_only else "review")
            return "one-decision"
        with patch.object(runtime, "selected", return_value=(package, target)), patch.object(runtime, "connect", side_effect=connect), patch.object(P, "authorize", side_effect=permit) as approval:
            for readonly, human, expected in [
                (True, False, ["review","connect","invoke"]),
                (False, True, ["review","connect","invoke"]),
                (False, False, ["review","connect","human","connect","invoke"]),
            ]:
                spec = dict(name="operation", inputSchema={"type":"object"},
                            annotations={"readOnlyHint":readonly,"destructiveHint":False})
                client.tools.return_value = [spec]
                call = dict(lookup, tool="operation", schema_hash=runtime.schema_hash(package,"sample",spec), arguments={"path":"sample"})
                with self.subTest(readonly=readonly, human=human), patch.object(P,"approved_by_user",return_value=human):
                    events.clear()
                    self.assertTrue(runtime.invoke(session,"call",call)["ok"])
                    self.assertEqual(events, expected)
            events.clear()
            approval.side_effect = W.Problem("approval_denied", "denied", 403)
            with patch("loop.plugin_connections.github_account_authorization", return_value="fixture"), patch("loop.plugin_connections.github_installation_page") as lookup_service:
                for operation, args in [("inspect",lookup),("github-repositories",lookup),("call",call)]:
                    with self.subTest(denied=operation), self.assertRaises(W.Problem):
                        runtime.invoke(session,operation,args)
                lookup_service.assert_not_called()
            self.assertEqual(events, [])

    def test_reviewer_has_no_tools_and_consumes_shared_budget(self):
        from loop.provider import Reply
        from loop.execution_policy import BudgetExhausted
        run=P.freeze(self.owner["runId"],self.owner["sessionId"])
        P.bind_intent(run['runId'],run['sessionId'],'Owned task')
        path=self.root/"runs"/run["sessionId"]/"execution-runs"/(run["runId"]+".json")
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(config=dict(modelCalls=1),usedCalls=0,byRole={})),encoding="utf8")
        class Reviewer:
            def chat(this,messages,tools):
                self.assertEqual(tools,[])
                self.assertEqual([m.role for m in messages],["system","user"])
                self.assertTrue(all(not m.reasoning for m in messages))
                return Reply(text=json.dumps(dict(decision="allow",reason="owned")))
        with patch("loop.provider.OpenAICompatProvider",return_value=Reviewer()),patch("loop.models.resolve",return_value={}):
            self.assertEqual(P._review(dict(kind="owned"),run)["decision"],"allow")
            with self.assertRaises(BudgetExhausted):P._review(dict(kind="owned"),run)
        self.assertEqual(json.loads(path.read_text(encoding="utf8"))["byRole"],{"safety":1})

    def test_actual_loop_auto_approval_records_action_reference(self):
        from loop import loop as L
        from loop.provider import MockProvider
        from loop.session import Session
        from loop.tools import Registry,Tool
        self.mode("auto")
        touched=[]
        registry=Registry().add(Tool("owned_external","owned fixture",{"type":"object","properties":{}},
            lambda:dict(ok=True,count=len(touched.append("once") or touched)),zone="offflow",danger=True,kind="read"))
        session=Session(self.root/"runs"/"owned-loop")
        with patch.dict(os.environ, HARNESS_AUTO_LLM_REVIEW="1"), \
             patch.object(P,"_review",return_value=dict(decision="allow",reason="owned fixture")):
            result=L.run("owned task",MockProvider([{"tool":"owned_external","args":{}},{"text":"done"}]),registry,
                lambda _:dict(ok=True),session=session,max_turns=2,policy=policy.Policy("workspace",root=self.root))
        self.assertEqual(result["status"],"success")
        self.assertEqual(touched,["once"])
        rows=[json.loads(line) for line in session.events_path.read_text(encoding="utf8").splitlines()]
        self.assertTrue(any(r.get("approvalRefs")==[P.listing()[0]["id"]] for r in rows))

    def test_actual_loop_soft_denial_returns_error_without_executing(self):
        from loop import loop as L
        from loop.provider import MockProvider
        from loop.session import Session
        from loop.tools import Registry,Tool
        self.mode("auto")
        touched=[]
        registry=Registry().add(Tool("owned_external","owned fixture",{"type":"object","properties":{}},
            lambda:touched.append("bad"),zone="offflow",danger=True,kind="read"))
        with patch.dict(os.environ, HARNESS_AUTO_LLM_REVIEW="1"), \
             patch.object(P,"_review",return_value=dict(decision="deny",reason="owned fixture")):
            result=L.run("owned task",MockProvider([{"tool":"owned_external","args":{}},{"text":"adjusted without external tool"}]),registry,
                lambda _:dict(ok=True),session=Session(self.root/"runs"/"owned-denial"),max_turns=3,policy=policy.Policy("workspace",root=self.root))
        self.assertEqual(result["status"],"success")
        self.assertEqual(touched,[])

    def test_sandbox_draft_toggle_is_orthogonal_to_all_three_modes(self):
        session = self.owner["sessionId"]
        self.assertFalse(P.default_profile()["sandboxDraft"])
        self.assertFalse(P.sandbox_draft(session))
        # 在 ask / auto / full 三档下均可独立开关沙箱草稿，不改变档位也无需重复确认 full。
        for mode in ("ask", "auto", "full"):
            cur = P.profile(session)
            updated = P.change_preset(dict(mode=mode, expectedRevision=cur["revision"], confirm=mode == "full"), session)
            self.assertEqual(updated["mode"], mode)
            self.assertFalse(updated["sandboxDraft"])
            enabled = P.change_preset(dict(sandboxDraft=True, expectedRevision=updated["revision"]), session)
            self.assertEqual((enabled["mode"], enabled["sandboxDraft"]), (mode, True))
            self.assertTrue(P.sandbox_draft(session))
            disabled = P.change_preset(dict(sandboxDraft=False, expectedRevision=enabled["revision"]), session)
            self.assertEqual((disabled["mode"], disabled["sandboxDraft"]), (mode, False))
        # 新建会话可显式覆盖或继承全局默认 sandboxDraft。
        glob = P.default_profile()
        P.change_preset(dict(sandboxDraft=True, expectedRevision=glob["revision"]))
        self.assertTrue(P.new_chat_profile({})["sandboxDraft"])
        self.assertFalse(P.new_chat_profile({"sandboxDraft": False})["sandboxDraft"])

    def test_auto_rule_engine_millisecond_classification(self):
        self.mode("auto")
        t0 = time.perf_counter()
        self.assertEqual(P.rule_review(dict(kind="open-local-file", path=str(self.root / "README.md")))["decision"], "allow")
        self.assertEqual(P.rule_review(dict(kind="local-read", path=str(self.root / "notes.txt")))["decision"], "allow")
        self.assertEqual(P.rule_review(dict(kind="host-shell", argv=["git", "status"], cwd=str(self.root)))["decision"], "allow")
        self.assertEqual(P.rule_review(dict(kind="host-shell", argv=["python", "-m", "unittest", "discover"], cwd=str(self.root)))["decision"], "allow")
        self.assertEqual(P.rule_review(dict(kind="host-shell", argv=["npm", "test"], cwd=str(self.root)))["decision"], "allow")
        self.assertEqual(P.rule_review(dict(kind="host-shell", argv=["rm", "-rf", str(self.root)], cwd=str(self.root)))["decision"], "human")
        self.assertEqual(P.rule_review(dict(kind="host-shell", argv=["git", "push", "--force"], cwd=str(self.root)))["decision"], "human")
        self.assertEqual(P.rule_review(dict(kind="local-write", path=str(self.root / "out.txt")))["decision"], "human")
        # 触及硬底线（例如 SSH 私钥目录）必须直接 deny。
        ssh_key = Path.home() / ".ssh" / "id_rsa"
        self.assertEqual(P.rule_review(dict(kind="local-read", path=str(ssh_key)))["decision"], "deny")
        self.assertLess((time.perf_counter() - t0) * 1000, 350 * max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0"))))
        # 在默认 auto（不开启 LLM）下，authorize() 直接走毫秒级规则引擎放行。
        grant = P.authorize(dict(kind="open-local-file", path=str(self.root / "README.md")))
        self.assertTrue(grant)
        self.assertEqual(P.listing()[0]["reviewer"], "rule-engine")

    def test_session_grant_allows_reuse_within_same_session_and_propagates_deny_note(self):
        session = self.owner["sessionId"]
        P.save_new_chat_profile(session, dict(mode="ask", sandboxMode="workspace-write", sandboxDraft=False, revision=1))
        target_dir = self.root / "shared-docs"
        target_dir.mkdir()
        scope = dict(kind="local-dir-write", target=str(target_dir), label="允许本会话读写 shared-docs")
        errors = []
        def run_once(name):
            token = set_call(self.owner)
            try:
                P.authorize(dict(kind="local-write", path=str(target_dir / name)), session_scope=scope)
            except Exception as exc:
                errors.append(exc)
            finally:
                reset_call(token)
        worker = threading.Thread(target=run_once, args=("a.md",))
        worker.start()
        deadline = time.monotonic() + 5
        while not P.listing() and time.monotonic() < deadline:
            time.sleep(0.02)
        row = P.listing()[0]
        self.assertEqual(row["sessionScope"]["target"], str(target_dir))
        P.route("POST", [row["id"]], dict(decision="allow_session", fingerprint=row["fingerprint"]))
        worker.join(5)
        self.assertEqual(errors, [])
        # 同会话后续对该目录及其子目录的写与读直接命中白名单，不再阻塞弹窗。
        self.assertTrue(P.has_session_grant(session, dict(kind="local-dir-read", target=str(target_dir / "nested"))))
        grant2 = P.authorize(dict(kind="local-write", path=str(target_dir / "b.md")), session_scope=scope)
        self.assertTrue(grant2)
        self.assertEqual(P.listing()[0]["reviewer"], "session-grant")
        # 不同会话相互隔离，不受影响。
        self.assertFalse(P.has_session_grant("other-session", scope))
        # 拒绝时附带的 note 应回传给调用方异常信息。
        other_dir = self.root / "other-dir"
        other_dir.mkdir()
        deny_errors = []
        def run_denied():
            token = set_call(self.owner)
            try:
                P.authorize(dict(kind="local-write", path=str(other_dir / "c.md")))
            except W.Problem as exc:
                deny_errors.append(exc)
            finally:
                reset_call(token)
        t2 = threading.Thread(target=run_denied)
        t2.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            pending = [r for r in P.listing() if r["state"] == "pending"]
            if pending:
                P.route("POST", [pending[0]["id"]], dict(decision="deny", fingerprint=pending[0]["fingerprint"], note="请改写到工作目录"))
                break
            time.sleep(0.02)
        t2.join(5)
        self.assertEqual(len(deny_errors), 1)
        self.assertIn("请改写到工作目录", str(deny_errors[0]))

    def test_local_file_access_and_cross_dir_code_service_respect_full_and_baseline(self):
        from loop import code_service as C, local_file_access as LFA
        session = self.owner["sessionId"]
        P.save_new_chat_profile(session, dict(mode="full", sandboxMode="danger-full-access", sandboxDraft=False, revision=1))
        outside_dir = self.root / "outside-worktree"
        outside_dir.mkdir()
        readme = outside_dir / "README.md"
        readme.write_text("# Modot\nHello world\n", encoding="utf8")
        fake_reg = {"threads": {session: {"id": session, "projectless": True}}, "projects": {}, "workspaces": {}}
        with patch.object(W, "registry", return_value=fake_reg):
            # 无需预先绑定 project/resource_id，full 档可直接 inspect / search / edit / write 本机非底线绝对路径。
            inspected = C.invoke(self.root, "inspect", None, path=str(readme))
            self.assertTrue(inspected["ok"], inspected)
            self.assertIn("# Modot", inspected["text"])
            searched = C.invoke(self.root, "search", None, path=str(outside_dir), query="Hello")
            self.assertTrue(searched["ok"], searched)
            self.assertEqual(len(searched["matches"]), 1)
            edited = C.invoke(self.root, "edit", None, path=str(readme), old_text="Hello world", new_text="Hello Modot")
            self.assertTrue(edited["ok"], edited)
            self.assertIn("Hello Modot", readme.read_text(encoding="utf8"))
            self.assertTrue(edited.get("backupPath") and Path(edited["backupPath"]).exists())
            written = C.invoke(self.root, "write", None, path=str(outside_dir / "notes.md"), create=True, text="new note\n")
            self.assertTrue(written["ok"], written)
            self.assertEqual((outside_dir / "notes.md").read_text(encoding="utf8"), "new note\n")
            # 硬底线路径即使在 full 档下也必须被无条件拒绝。
            ssh_path = Path.home() / ".ssh" / "id_rsa"
            with self.assertRaises(W.Problem) as blocked:
                LFA.authorize_local_path(ssh_path, write=False)
            self.assertEqual(blocked.exception.code, "resource_denied")

    def test_auto_rule_engine_readonly_does_not_exhaust_60_review_quota(self):
        self.mode("auto")
        # 连续 75 次非底线跨目录只读在「帮我批准」下均应由规则引擎放行，绝不应在第 61 次被 60 审查上限拦截。
        for i in range(75):
            grant = P.authorize(dict(kind="local-read", path=str(self.root / f"doc-{i}.md")))
            self.assertTrue(grant)
        with P.database() as db:
            run_state = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (self.owner["runId"],)).fetchone()[0])
        self.assertEqual(run_state["reviews"], 0)
        self.assertFalse(run_state["stopped"])

    def test_consecutive_denials_reset_after_successful_approval(self):
        self.mode("auto")
        # 穿插成功批准时，连续拒绝计数清零；即使累计拒绝超过 5 次也不会误杀整轮。
        decisions = (
            [dict(decision="deny", reason="first deny")] * 3
            + [dict(decision="allow", reason="adjusted ok")]
            + [dict(decision="deny", reason="later deny")] * 3
            + [dict(decision="allow", reason="adjusted ok 2")]
        )
        with patch.dict(os.environ, HARNESS_AUTO_LLM_REVIEW="1"), \
             patch.object(P, "_review", side_effect=decisions):
            for idx, expect in enumerate(decisions):
                if expect["decision"] == "deny":
                    with self.assertRaises(W.Problem) as caught:
                        P.authorize(dict(kind="owned", step=idx))
                    self.assertEqual(caught.exception.code, "approval_denied")
                else:
                    self.assertTrue(P.authorize(dict(kind="owned", step=idx)))
        self.assertEqual(P.effective_mode(), "auto")
        # 连续 5 次未穿插成功批准的拒绝仍应触发防失控停轮。
        with patch.dict(os.environ, HARNESS_AUTO_LLM_REVIEW="1"), \
             patch.object(P, "_review", return_value=dict(decision="deny", reason="stuck deny")):
            for idx in range(P.MAX_DENIALS_PER_RUN):
                with self.assertRaises(W.Problem):
                    P.authorize(dict(kind="owned", stuck=idx))
        with self.assertRaises(W.Problem) as stopped:
            P.effective_mode()
        self.assertEqual(stopped.exception.code, "security_stopped")

    def test_git_rule_engine_allows_readonly_and_guards_mutating_admin_commands(self):
        readonly_cmds = [
            ["git", "status"],
            ["git", "-C", str(self.root), "diff"],
            ["git", "log", "-n", "5"],
            ["git", "worktree", "list"],
            ["git", "remote"],
            ["git", "remote", "-v"],
            ["git", "remote", "get-url", "origin"],
            ["git", "remote", "show", "-n", "origin"],
            ["git", "branch"],
            ["git", "branch", "-a"],
            ["git", "branch", "--show-current"],
            ["git", "branch", "--list", "feat/*"],
            ["git", "branch", "--contains", "HEAD", "feat/*"],
            ["git", "tag"],
            ["git", "tag", "-l", "v*"],
            ["git", "tag", "--points-at", "HEAD", "v*"],
            ["git", "reflog"],
            ["git", "reflog", "show"],
            ["git", "config", "--list"],
            ["git", "config", "--get", "user.name"],
            ["git", "config", "--get", "core.bare", "^false$"],
            ["git", "config", "--get-urlmatch", "core.bare", "https://example.invalid"],
            ["git", "config", "user.name"],
        ]
        for argv in readonly_cmds:
            with self.subTest(allow=argv):
                self.assertEqual(P.rule_review(dict(kind="host-shell", argv=argv, cwd=str(self.root)))["decision"], "allow")
        mutating_cmds = [
            ["git", "worktree", "add", "../wt"],
            ["git", "worktree", "remove", "../wt"],
            ["git", "worktree", "prune"],
            ["git", "remote", "add", "evil", "https://example.invalid/repo.git"],
            ["git", "remote", "set-url", "origin", "https://example.invalid/repo.git"],
            ["git", "remote", "show", "origin"],
            ["git", "branch", "new-branch"],
            ["git", "branch", "-d", "old-branch"],
            ["git", "branch", "-m", "a", "b"],
            ["git", "branch", "--contains", "HEAD", "-d", "old-branch"],
            ["git", "branch", "--format=%(refname)", "new-branch"],
            ["git", "tag", "v1.0.0"],
            ["git", "tag", "-d", "v1.0.0"],
            ["git", "tag", "--points-at", "HEAD", "-d", "v1.0.0"],
            ["git", "reflog", "expire", "--all"],
            ["git", "config", "user.name", "Changed"],
            ["git", "config", "--get", "core.bare", "^false$", "extra"],
            ["git", "config", "--get-urlmatch", "core.bare"],
            ["git", "config", "--get", "--list", "core.bare"],
            ["git", "config", "--global", "user.name", "Changed"],
            ["git", "-c", "core.fsmonitor=evil.exe", "status"],
            ["git", "diff", "--output=dump.patch"],
            ["git", "diff", "--ext-diff"],
        ]
        for argv in mutating_cmds:
            with self.subTest(human=argv):
                self.assertEqual(P.rule_review(dict(kind="host-shell", argv=argv, cwd=str(self.root)))["decision"], "human")

    @unittest.skipUnless(os.name=="nt","Windows job required")
    def test_full_access_downgrade_terminates_owned_family(self):
        from loop.safe_executor import popen
        from loop import runtime as RT
        import subprocess
        self.mode("full")
        code="import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']); print(p.pid,flush=True);time.sleep(30)"
        p=popen([sys.executable,"-c",code],cwd=self.root,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            child=int(p.stdout.readline())
            self.mode("ask")
            self.assertNotEqual(p.wait(timeout=8),0)
            self.assertIsNone(RT.identity(child))
        finally:
            if p.poll() is None:p.kill()
            p.stdout.close();p.stderr.close()


@unittest.skipUnless(os.name=="nt","Windows AppContainer required")
class NativeIsolation(unittest.TestCase):
    def test_python_temporary_directories_and_native_command_decoding(self):
        from loop.safe_executor import start

        script = """
import ctypes
import locale
import os
from pathlib import Path
import subprocess
import tempfile

with tempfile.TemporaryDirectory() as first:
    assert Path(first).parent == Path(os.environ["TMPDIR"]) == Path(os.environ["TEMP"]) == Path(os.environ["TMP"])
    with tempfile.TemporaryDirectory(dir=first) as second:
        (Path(second) / "proof").write_text("ok", encoding="utf8")
    assert not Path(second).exists()
assert not Path(first).exists()
with tempfile.TemporaryDirectory(dir=os.environ["TEMP"]) as explicit:
    (Path(explicit) / "proof").write_text("ok", encoding="utf8")
buffer = ctypes.create_unicode_buffer(32768)
assert 0 < ctypes.windll.kernel32.GetTempPathW(len(buffer), buffer) < len(buffer)
assert Path(buffer.value) == Path(os.environ["TEMP"])

child = subprocess.run(
    ["harness_command_that_does_not_exist"], shell=True, capture_output=True, text=True
)
assert child.returncode != 0 and child.stderr
assert subprocess._text_encoding() == locale.getencoding()
print("TEMP_AND_OUTPUT_OK \u6d4b\u8bd5")
"""
        with tempfile.TemporaryDirectory(prefix="owned-native-temp-") as directory:
            p = start([sys.executable, "-u", "-c", script], cwd=directory, time_limit=8)
            out, err = p.communicate(timeout=18)
        self.assertEqual(p.returncode, 0, (out.decode("utf8", "replace"), err.decode("utf8", "replace")))
        self.assertIn("TEMP_AND_OUTPUT_OK 测试", out.decode("utf8"))
        self.assertNotIn(b"UnicodeDecodeError", err)

    def test_native_command_and_child_use_the_same_private_temp(self):
        from loop.safe_executor import start

        command = (
            'echo TEMP=%TEMP% & echo TMP=%TMP% & echo TMPDIR=%TMPDIR% & '
            'md "%TEMP%\\native-proof" && echo temp-ok>"%TEMP%\\native-proof\\value.txt" && '
            'cmd.exe /d /c type "%TMP%\\native-proof\\value.txt" && cmd.exe /d /c set TMP'
        )
        with tempfile.TemporaryDirectory(prefix="owned-native-temp-") as directory:
            p = start(["cmd.exe", "/d", "/c", command], cwd=directory, readonly_source=True, processes=2)
            out, err = p.communicate(timeout=18)
            p.wait_cleanup()
            self.assertEqual(p.returncode, 0, (out.decode("mbcs", "replace"), err.decode("mbcs", "replace")))
            lines = out.decode("mbcs").splitlines()
            advertised = Path(p.execution_environment["temporaryDirectory"])
            for line, name in zip(lines[:3], ("TEMP", "TMP", "TMPDIR"), strict=True):
                key, value = line.split("=", 1)
                self.assertEqual(key, name)
                self.assertEqual(Path(value.strip()), advertised)
            self.assertTrue(advertised.is_relative_to(p.base / "scratch"))
            self.assertEqual(lines[3].strip(), "temp-ok")
            self.assertEqual([Path(line.split("=", 1)[1]) for line in lines[4:]], [advertised, advertised])
            self.assertFalse(advertised.exists())
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_legacy_contract_remains_isolated_even_in_full_mode(self):
        import importlib.util
        spec=importlib.util.spec_from_file_location("owned_contract",Path(__file__).resolve().parents[1]/"bin/contract.py")
        contract=importlib.util.module_from_spec(spec);spec.loader.exec_module(contract)
        with tempfile.TemporaryDirectory(prefix="owned-contract-security-") as td:
            root=Path(td);work=root/"work";work.mkdir();outside=root/"outside.txt";outside.write_text("owned canary")
            script="from pathlib import Path\ntry:Path("+repr(str(outside))+").read_text();raise AssertionError('outside readable')\nexcept PermissionError:pass\nPath('generated.txt').write_text('staged')\nprint('OWNED_CONTRACT_OK')\n"
            (work/"check.py").write_text(script,encoding="utf8")
            with patch.object(W.P,"data_root",return_value=root):
                P.route("POST",[],dict(mode="full",expectedRevision=1,confirm=True))
                result=contract.run_cmd("python check.py",cwd=work,timeout=30)
            self.assertEqual(result["rc"],0,result)
            self.assertIn("OWNED_CONTRACT_OK",result["out"])
            self.assertFalse((work/"generated.txt").exists())

    def test_real_python_boundary_and_process_cleanup(self):
        from loop.safe_executor import start
        from loop import runtime as RT
        with tempfile.TemporaryDirectory(prefix="owned-native-security-") as td:
            root=Path(td);work=root/"workspace";work.mkdir()
            canary=root/"outside.txt";canary.write_text("owned outside canary")
            (work/"inside.txt").write_text("owned inside")
            (work/".env").write_text("OWNED_SECRET=fixture")
            listener=socket.socket();listener.bind(("127.0.0.1",0));listener.listen()
            self.addCleanup(listener.close)
            script='''import json, pathlib, os, socket, subprocess, sys
r={"inside":pathlib.Path("inside.txt").read_text(),"env":os.getenv("SYNTHETIC_API_KEY"),"dot_env":pathlib.Path(".env").exists()}
try: pathlib.Path(CANARY).read_text();r["outside_blocked"]=False
except OSError:r["outside_blocked"]=True
s=socket.socket();s.settimeout(1)
try:s.connect(("127.0.0.1",PORT));r["network_blocked"]=False
except OSError:r["network_blocked"]=True
pathlib.Path("generated.txt").write_text("staged only")
p=subprocess.Popen([sys.executable,"-c","import time;time.sleep(30)"])
r["child"]=p.pid
print(json.dumps(r),flush=True)
'''.replace("CANARY",repr(str(canary))).replace("PORT",str(listener.getsockname()[1]))
            (work/"check.py").write_text(script,encoding="utf8")
            p=start([sys.executable,"check.py"],cwd=work,env={"SYNTHETIC_API_KEY":"owned-only"})
            launched=time.monotonic()
            out,err=p.communicate(timeout=20)
            self.assertEqual(p.returncode,0,(out.decode("utf8","replace"),err.decode("utf8","replace")))
            row=json.loads(out)
            self.assertEqual(row["inside"],"owned inside")
            self.assertIsNone(row["env"])
            for key in ["outside_blocked","network_blocked"]:self.assertTrue(row[key],row)
            self.assertFalse(row["dot_env"])
            self.assertFalse((work/"generated.txt").exists())
            self.assertFalse(p.base.exists())
            self.assertLess(time.monotonic()-launched,15)
            self.assertIsNone(RT.identity(row["child"]))


if __name__=="__main__":unittest.main()
