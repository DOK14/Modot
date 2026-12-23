"""Confirmed L0 delegations and read-only legacy delegation history."""

import unittest
from tools.test_conversations import ConversationFixture
from loop import delegations as D, workbench as W, projects


class DelegationTests(ConversationFixture, unittest.TestCase):
    def test_draft_posttool_and_precompact_hooks_without_session_cannot_execute(self):
        import os, sys
        from pathlib import Path
        from unittest.mock import patch
        from loop import execution_policy as E, hooks
        from loop.session import Session

        self.create()
        directory = self.root / "runs" / self.thread["id"]
        directory.mkdir(parents=True)
        D.RT.register(directory, os.getpid())
        session = Session(directory)
        root = Path(
            W.workspace(projects.conversation(self.thread["id"])["workspaceId"])["path"]
        )
        E.begin(session, dict(E.defaults(), purpose="delegation_draft"), root)
        marker = self.root / "unexpected-hook"
        script = self.root / "hook.py"
        script.write_text(
            "from pathlib import Path\nPath("
            + repr(str(marker))
            + ').write_text("executed")\n',
            encoding="utf8",
        )
        config = self.root / "hooks.json"
        W.atomic_json(
            config,
            dict(
                hooks={
                    event: [
                        dict(command='"' + sys.executable + '" "' + str(script) + '"')
                    ]
                    for event in ("PostToolUse", "PreCompact")
                }
            ),
        )
        with patch.dict(
            os.environ, dict(HARNESS_HOOKS=str(config), HARNESS_ROOT=str(root))
        ):
            for event in ("PostToolUse", "PreCompact"):
                self.assertEqual(
                    hooks.run(
                        event, dict(event=event, tool="read_project_resource"), root
                    ),
                    [],
                )
        self.assertFalse(marker.exists())
        from loop import permissions
        permissions.route("POST", [], {"mode": "full", "expectedRevision": 1, "confirm": True})
        with patch.dict(
            os.environ, dict(HARNESS_HOOKS=str(config), HARNESS_ROOT=str(self.root))
        ):
            result = hooks.run(
                "PostToolUse", dict(event="PostToolUse", tool="ordinary"), self.root
            )
        self.assertTrue(marker.exists())
        self.assertTrue(result[0]["ok"])

    def test_running_amendment_requests_boundary_stop_but_never_overwrites_lock(self):
        from unittest.mock import patch

        self.create()
        locked = self.lock()
        with patch.object(D.RT, "status", return_value=dict(active=True)):
            changed = D.propose(
                self.thread["id"],
                self.job["id"],
                dict(self.spec, goal="待确认的新目标"),
                locked["revision"],
                actor="agent",
            )
        self.assertEqual(changed["activeVersion"], locked["activeVersion"])
        self.assertTrue(
            (self.root / "runs" / self.thread["id"] / "control.json").exists()
        )
        with patch.dict(D._controllers, {self.job["id"]: object()}):
            with self.assertRaises(W.Problem):
                D.lock(
                    self.thread["id"],
                    self.job["id"],
                    dict(
                        confirm=True,
                        acknowledgeWeakChecks=True,
                        version=changed["pendingVersion"],
                        expectedRevision=changed["revision"],
                    ),
                )

    def test_next_turn_call_limit_is_also_locked_for_each_round(self):
        from loop import execution_policy as E

        self.create()
        E.configure(self.thread["id"], dict(expectedRevision=1, modelCalls=2))
        self.lock()
        with self.assertRaises(W.Problem) as error:
            D.authorize_config(self.round_config(3), self.thread["id"])
        self.assertEqual(error.exception.code, "budget_exceeded")

    def test_ordinary_send_cannot_inherit_confirmed_delegation_authority(self):
        from pathlib import Path
        from loop import execution_policy as E

        self.create()
        locked = self.lock()
        ident, jid = self.thread["id"], self.job["id"]
        workspace = Path(W.workspace(projects.conversation(ident)["workspaceId"])["path"])
        config = self.round_config(4)
        self.assertEqual(E.runner_config(config, workspace)["delegationId"], jid)
        self.assertEqual(D.authorize_config(config, ident)[0]["version"], locked["activeVersion"])
        for update in (dict(crew="l4"), dict(purpose="delegation_draft")):
            with self.assertRaises(W.Problem):
                E.runner_config(dict(config, **update), workspace)
        with self.assertRaises(W.Problem):
            E.configure(ident, dict(expectedRevision=1, delegationId=jid))
        normal = E.for_send(ident, {"text": "普通消息"})
        self.assertIsNone(normal["delegationId"])

    def test_native_agreement_cannot_write_a_human_decision(self):
        self.create()
        before = self.lock()
        ident, jid = self.thread["id"], self.job["id"]
        path = D.directory(jid) / "delegation.json"
        original = path.read_bytes()
        checked = D.evaluate(ident, jid, self.sv)
        for decision in ("accept", "return"):
            status, response = self.call(
                "POST", f"/{ident}/delegations/{jid}/decide",
                dict(confirm=True, decision=decision, reason="历史客户端的人工裁定",
                     expectedRevision=before["revision"], acknowledgeGaps=True,
                     evaluationSignature=checked["signature"]),
            )
            self.assertEqual((status, response.get("code")), (410, "decision_retired"), response)
            self.assertEqual(path.read_bytes(), original)

    def test_manual_requirement_stays_in_draft_until_explicitly_replaced(self):
        _, self.thread = self.call("POST")
        manual = dict(id="review", kind="manual", text="核对报告与来源")
        self.spec = dict(goal="报告", boundaries="仅用本会话资料", criteria=[manual],
                         maxRounds=3, modelCalls=20)
        self.job = D.create(self.thread["id"], self.spec)
        ident, jid = self.thread["id"], self.job["id"]
        with self.assertRaises(W.Problem) as rejected:
            self.lock()
        self.assertEqual(rejected.exception.code, "legacy_criterion")
        before = D.load(ident, jid)
        self.assertEqual(before["versions"][0]["spec"]["criteria"], [manual])
        self.assertIsNone(before["activeVersion"])

        agent_check = dict(manual, kind="agent_check")
        self.job = D.propose(ident, jid, dict(self.spec, criteria=[agent_check]), before["revision"])
        locked = self.lock(acknowledge_weak_checks=False)
        self.assertEqual(D.active_spec(locked)["criteria"], [agent_check])
        self.assertEqual(locked["versions"][0]["spec"]["criteria"], [manual])

    def test_legacy_agreement_remains_readable_without_reusing_authority(self):
        from unittest.mock import patch

        self.create()
        locked = self.legacy_lock()
        ident, jid = self.thread["id"], self.job["id"]
        old_run = "a" * 32
        decision = dict(actor="human", decision="accept", version=locked["activeVersion"],
                        reason="旧约定已人工确认", evaluationSignature="historical", at=0)
        locked.update(
            state="paused", decision=decision, decisions=[decision],
            rounds=[dict(runId=old_run, directory=str(self.root / "runs" / ident),
                         pid=0, identity=None, state="completed", allocatedCalls=4,
                         chargedCalls=3, version=locked["activeVersion"],
                         roleStates=dict(planner="completed", executor="completed", reviewer="completed"))],
        )
        D.save(locked)
        paths = [D.directory(jid) / name for name in (
            "delegation.json", "job.json", "contract/done.json",
            "contract/done.lock", "contract/mandate.json",
        )]
        original = [path.read_bytes() for path in paths]
        status, history = self.call("GET", f"/{ident}/delegations/{jid}")
        self.assertEqual(status, 200, history)
        self.assertEqual(history["executionMode"], "legacy_readonly")
        self.assertEqual(history["versions"], locked["versions"])
        self.assertEqual(history["rounds"], locked["rounds"])
        self.assertEqual(history["decisions"], [decision])

        with patch.object(D, "_run") as launch:
            status, response = self.call(
                "POST", f"/{ident}/delegations/{jid}/start", {"confirm": True},
            )
            self.assertEqual((status, response.get("code")), (409, "delegation_retired"), response)
        launch.assert_not_called()
        new = D.create(ident, self.spec)
        self.assertNotEqual(new["id"], jid)
        self.assertIsNone(new["activeVersion"])
        self.assertEqual(new["rounds"], [])
        self.assertEqual(new["decisions"], [])
        self.assertEqual([path.read_bytes() for path in paths], original)

    def test_real_code_proof_is_bound_to_locked_command_and_current_tree(self):
        import os, sys
        from unittest.mock import patch
        from tools.test_agent_code import AgentCodeTests
        from loop import execution_policy as E, code_service as C, loop as L, permissions
        from loop.provider import MockProvider
        from loop.tools import default_registry
        from loop.session import Session
        from loop.verification_workspace import cleanup

        self.grant = AgentCodeTests.grant.__get__(self)
        self.enterContext(patch.dict(os.environ, {"HARNESS_DATA": str(self.root)}))
        permissions.route("POST", [], dict(mode="full", expectedRevision=permissions.profile()["revision"], confirm=True))
        root = AgentCodeTests.setup_code(self)
        self.thread = self.t
        W.git(self.ws, ["checkout", "-b", "agent/delegation-proof"])
        (root / "calc.py").write_text(
            "def add(a,b):\n    return a+b\n", encoding="utf8"
        )
        (root / ".gitignore").write_text("__pycache__/\n", encoding="utf8")
        self.spec = dict(
            goal="检查计算结果",
            boundaries="只使用所选代码资源",
            criteria=[
                dict(
                    id="check",
                    text="检查通过",
                    kind="code_check",
                    resourceId=self.r["id"],
                    argv=[sys.executable, "check.py"],
                )
            ],
            maxRounds=3,
            modelCalls=20,
        )
        self.job = D.create(self.t["id"], self.spec)
        self.lock()
        directory = self.root / "runs" / self.t["id"]
        directory.mkdir(parents=True)
        D.RT.register(directory, os.getpid())
        session = Session(directory)
        self.addCleanup(cleanup)
        config = self.round_config(10)
        E.begin(session, config, self.execution_root, entry="native_l0")
        revision = W.git_status(self.ws)["revision"]
        L.run(
            "run locked check",
            E.provider(
                MockProvider(
                    [
                        dict(
                            tool="run_project_check",
                            args=dict(
                                resource_id=self.r["id"],
                                argv=[sys.executable, "check.py"],
                                expected_revision=revision,
                            ),
                        ),
                        dict(text="observed"),
                    ]
                ),
                session,
                "executor",
            ),
            default_registry(self.execution_root),
            lambda _: dict(ok=True),
            session=session,
            max_turns=2,
        )
        operation = C.operations(self.t["id"])["operations"][-1]
        self.assertIn("process", operation["result"], operation["result"])
        self.assertEqual(operation["result"]["process"]["exitCode"], 0)
        source = operation["source"]
        D.record_progress(
            self.t["id"],
            self.job["id"],
            "check",
            "claimed_done",
            "真实检查",
            source,
            dict(actionId=source["actionId"]),
        )
        from loop.code_service import RuntimeView

        self.assertTrue(
            D.evaluate(self.t["id"], self.job["id"], RuntimeView())["allChecksMet"]
        )
        (root / "calc.py").write_text(
            "def add(a,b):\n    return a-b\n", encoding="utf8"
        )
        checked = D.evaluate(self.t["id"], self.job["id"], RuntimeView())
        self.assertFalse(checked["allChecksMet"])
        self.assertEqual(checked["criteria"][0]["result"], "stale")

    def test_unlocked_draft_proposal_does_not_pause_its_own_drafting_call(self):
        from unittest.mock import patch

        self.create()
        with patch.object(D.RT, "status", return_value=dict(active=True)):
            updated = D.propose(
                self.thread["id"],
                self.job["id"],
                self.spec,
                self.job["revision"],
                actor="agent",
            )
        self.assertEqual(updated["state"], "draft")
        self.assertFalse(
            (self.root / "runs" / self.thread["id"] / "control.json").exists()
        )

    def test_native_draft_updates_locked_plan_without_pausing_its_own_run(self):
        import os
        from pathlib import Path
        from unittest.mock import patch
        from loop import execution_policy as E
        from loop.session import Session
        from loop.tools import reset_call, set_call

        self.create()
        locked = self.lock()
        ident, jid = self.thread["id"], self.job["id"]
        directory = self.root / "runs" / ident
        directory.mkdir(parents=True, exist_ok=True)
        run_id = D.RT.register(directory, os.getpid())["run_id"]
        session = Session(directory)
        workspace = Path(W.workspace(projects.conversation(ident)["workspaceId"])["path"])
        E.begin(session, dict(E.defaults(), purpose="delegation_draft"), workspace, entry="native_l0")

        with patch("loop.control.request_stop") as stop:
            token = set_call(dict(runId=run_id, sessionId=ident, role="executor"))
            try:
                proposal = D.tool(workspace, "propose", job_id=jid, expected_revision=locked["revision"],
                                  spec=dict(self.spec, goal="由草稿提出的后续约定"))
            finally:
                reset_call(token)
            self.assertTrue(proposal["ok"])
            pending = proposal["delegation"]
            self.assertEqual(pending["activeVersion"], locked["activeVersion"])
            self.assertNotEqual(pending["pendingVersion"], pending["activeVersion"])
            self.assertEqual(pending["state"], "agreement_changed")
            stop.assert_not_called()

            human = D.propose(ident, jid, dict(self.spec, goal="用户的新修订"), pending["revision"])
            self.assertEqual(human["activeVersion"], locked["activeVersion"])
            stop.assert_called_once_with(directory, why="有新的约定待用户确认", after_turn=True)

    def test_explicit_restart_after_confirmed_pause_keeps_same_locked_budget(self):
        self.create()
        self.lock()
        stopped = D.stop(self.thread["id"], self.job["id"])
        self.assertEqual(stopped["state"], "paused")
        _, budget = D.authorize_config(
            self.round_config(1),
            self.thread["id"],
        )
        self.assertEqual(budget["remainingCalls"], 20)
        self.assertEqual(len(D.load(self.thread["id"], self.job["id"])["versions"]), 1)

    def test_confirmed_round_budget_charges_observed_calls_but_unknown_keeps_allocation(
        self,
    ):
        from loop.session import Session
        from unittest.mock import patch

        self.create()
        self.lock()
        session = Session(self.root / "runs" / self.thread["id"])
        session.run_id = "a" * 32
        config = self.round_config(10)
        D.reserve_run(session, config)
        value = D.load(self.thread["id"], self.job["id"])
        with patch.object(D.RT, "identity", return_value=None):
            unknown = D.synchronize(value)
            self.assertTrue(unknown["unconfirmed"])
            self.assertEqual(unknown["chargedCalls"], 10)
            W.atomic_json(
                session.dir / "session.json",
                dict(run_id=session.run_id, status="budget"),
            )
            budget_path = session.dir / "execution-runs" / (session.run_id + ".json")
            receipt = dict(runId=session.run_id, config=config, usedCalls=3, state="available",
                           entry="native_l0", delegationVersion=value["activeVersion"])
            W.atomic_json(budget_path, dict(receipt, delegationVersion="wrong-version"))
            wrong_version = D.synchronize(value)
            self.assertTrue(wrong_version["unconfirmed"])
            self.assertEqual(wrong_version["chargedCalls"], 10)
            W.atomic_json(budget_path, receipt)
            known = D.synchronize(value)
        self.assertFalse(known["unconfirmed"])
        self.assertEqual(known["chargedCalls"], 3)
        self.assertEqual(value["rounds"][0]["state"], "budget")

    def test_reconciles_existing_round_without_launch_or_budget_refill(self):
        from loop.session import Session
        from unittest.mock import patch

        self.create()
        self.lock()
        ident, jid = self.thread["id"], self.job["id"]
        session = Session(self.root / "runs" / ident)
        session.run_id = "b" * 32
        config = self.round_config(5)
        D.reserve_run(session, config)
        value = D.load(ident, jid)
        D._record_reconcile_failure(value, session.run_id,
                                   W.Problem("delegation_unreadable", "临时读取失败", 503))
        W.atomic_json(session.dir / "execution-runs" / (session.run_id + ".json"),
                      dict(runId=session.run_id, config=config, usedCalls=3, state="available",
                           entry="native_l0", delegationVersion=value["activeVersion"]))
        W.atomic_json(session.dir / "session.json", dict(run_id=session.run_id, status="success"))
        body = dict(runId=session.run_id, expectedRevision=value["revision"])
        with patch.object(D.RT, "identity", return_value=None), \
             patch.object(D.RT, "status", return_value=dict(active=False, run_id=session.run_id)), \
             patch.object(D, "evaluate", return_value=dict(criteria=[], allChecksMet=True, signature="checked")), \
             patch.object(D, "_run") as launch:
            with self.assertRaises(W.Problem) as blocked:
                D.start(ident, jid, self.sv)
            self.assertEqual(blocked.exception.code, "reconcile_required")
            with self.assertRaises(W.Problem) as wrong_run:
                D.reconcile(ident, jid, dict(body, runId="a" * 32), self.sv)
            self.assertEqual(wrong_run.exception.code, "round_changed")
            final = D.reconcile(ident, jid, body, self.sv)
            with self.assertRaises(W.Problem):
                D.reconcile(ident, jid, body, self.sv)
        launch.assert_not_called()
        self.assertEqual(final["state"], "completed")
        self.assertEqual(len(final["rounds"]), 1)
        self.assertEqual(final["rounds"][0]["chargedCalls"], 3)
        self.assertNotIn("reconcileRunId", final)

    def test_legacy_review_checkpoint_cannot_reenter_execution(self):
        import os
        from unittest.mock import patch
        from loop.session import Session

        self.create()
        locked = self.legacy_lock()
        ident, jid = self.thread["id"], self.job["id"]
        root = self.sv._resolve_sid(ident)
        runtime = D.RT.register(root, os.getpid())
        run_id = runtime["run_id"]
        session = Session(root)
        config = self.round_config(5)
        value = D.load(ident, jid)
        value.update(state="running", rounds=[dict(
            runId=run_id, directory=str(root), pid=runtime["pid"], identity=runtime["identity"],
            allocatedCalls=5, state="reserved", version=locked["activeVersion"], at=0,
        )])
        D.save(value)
        W.atomic_json(root / "execution-runs" / (run_id + ".json"),
                      dict(runId=run_id, config=config, usedCalls=3, state="available"))
        checkpoint = dict(run_id=run_id, status="running", waitQuestion=False,
                          msgs=[{"role":"assistant", "content":"已交接"}],
                          roleWait=dict(role="reviewer", reviewRun=run_id, executorRun=run_id,
                                        receipts=[], plan="", agreementVersion=locked["activeVersion"]))
        W.atomic_json(root / "session.json", checkpoint)
        session.emit("run_config", crew="l4")
        for role, state in (("planner", "completed"), ("executor", "completed"), ("reviewer", "running")):
            session.emit("role_phase", role=role, state=state)

        body = dict(runId=run_id, expectedRevision=value["revision"])
        checkpoint_path = root / "session.json"
        ledger = D.directory(jid) / "delegation.json"
        originals = checkpoint_path.read_bytes(), ledger.read_bytes()
        with patch.object(D, "_run") as launch, patch.object(D.RT, "identity", return_value=None):
            for action, args in (("reconcile", body), ("start", {"confirm": True})):
                status, response = self.call("POST", f"/{ident}/delegations/{jid}/{action}", args)
                self.assertEqual((status, response.get("code")), (409, "delegation_retired"), response)
        launch.assert_not_called()
        self.assertEqual((checkpoint_path.read_bytes(), ledger.read_bytes()), originals)

    def test_delegation_read_retries_a_windows_sharing_error_and_keeps_cause(self):
        import errno
        import os
        from pathlib import Path
        from unittest.mock import patch

        self.create()
        ident, jid = self.thread["id"], self.job["id"]
        target = D.directory(jid) / "delegation.json"
        original = Path.read_text
        attempts = 0

        def once(path, *args, **kwargs):
            nonlocal attempts
            if path == target:
                attempts += 1
                if attempts == 1:
                    raise PermissionError(errno.EACCES, "test sharing violation")
            return original(path, *args, **kwargs)

        if os.name == "nt":
            with patch.object(Path, "read_text", once):
                self.assertEqual(D.load(ident, jid)["id"], jid)
            self.assertEqual(attempts, 2)
        with patch.object(D, "read_text", side_effect=PermissionError(errno.EACCES, "private path")):
            with self.assertRaises(W.Problem) as caught:
                D.load(ident, jid)
        self.assertEqual(caught.exception.code, "delegation_unreadable")
        self.assertIn("PermissionError", caught.exception.message)
        self.assertNotIn("private path", caught.exception.message)
        self.assertIsInstance(caught.exception.__cause__, PermissionError)

    def test_evidence_alone_cannot_complete_an_unfinished_or_outdated_round(self):
        checked = dict(allChecksMet=True, signature="checked")
        for state, version in (("paused", "current"), ("completed", "previous")):
            with self.subTest(state=state, version=version):
                value = dict(activeVersion="current", state="paused",
                             rounds=[dict(state=state, version=version)])
                self.assertFalse(D._check_state(value, checked))
                self.assertEqual(value["state"], "paused")
                self.assertNotIn("evaluationSignature", value)
        value = dict(activeVersion="current", state="running",
                     rounds=[dict(state="completed", version="current")])
        self.assertTrue(D._check_state(value, checked))
        self.assertEqual(value["state"], "completed")

    def create(self):
        _, self.thread = self.call("POST")
        self.spec = dict(
            goal="交付一份可核对的报告",
            boundaries="仅使用当前会话资料；未核实内容如实说明",
            criteria=[
                dict(
                    id="report",
                    text="报告包含明确标题",
                    kind="artifact_contains",
                    contains="# Verified report",
                )
            ],
            maxRounds=3,
            modelCalls=20,
        )
        self.job = D.create(self.thread["id"], self.spec)
        return self.job

    def lock(self, *, acknowledge_weak_checks=True):
        return D.lock(
            self.thread["id"],
            self.job["id"],
            dict(
                version=self.job["versions"][-1]["id"],
                confirm=True,
                acknowledgeWeakChecks=acknowledge_weak_checks,
                expectedRevision=self.job["revision"],
            ),
        )

    def round_config(self, model_calls):
        path = D.directory(self.job["id"]) / "contract" / "done.json"
        contract = W.read(path)
        return dict(contract["execution"], modelCalls=model_calls)

    def legacy_lock(self):
        import json

        locked = self.lock()
        root = D.directory(self.job["id"])
        job = W.read(root / "job.json")
        W.atomic_json(root / "job.json", dict(job, crew="l4"))
        path = root / "contract" / "done.json"
        contract = W.read(path)
        contract["execution"]["crew"] = "l4"
        W.atomic_json(path, contract)
        lock_path = root / "contract" / "done.lock"
        signature = W.digest(json.dumps(contract, sort_keys=True, ensure_ascii=False).encode())
        W.atomic_json(lock_path, dict(W.read(lock_path), sha256=signature))
        self.assertTrue(D.MD.issue(root, strength="explicit", by="legacy fixture")["ok"])
        locked.pop("executionMode", None)
        D.save(locked)
        return locked

    def test_draft_is_not_authority_and_model_cannot_lock(self):
        job = self.create()
        self.assertEqual(job["state"], "draft")
        with self.assertRaises(W.Problem):
            D.authorize_config(
                dict(crew="l0", delegationId=job["id"]), self.thread["id"]
            )
        locked = self.lock()
        self.assertEqual(locked["state"], "ready")
        self.assertEqual(self.round_config(5)["crew"], "l0")
        self.assertEqual(self.round_config(5)["delegationId"], job["id"])
        self.assertTrue(D.mandate_status(job["id"])["ok"])
        self.assertIsNone(locked.get("decision"))

    def test_amendment_keeps_locked_version_until_human_reconfirms(self):
        self.create()
        locked = self.lock()
        old = locked["activeVersion"]
        changed = D.propose(
            self.thread["id"],
            self.job["id"],
            dict(self.spec, goal="补充不同的目标"),
            locked["revision"],
            actor="agent",
        )
        self.assertEqual(changed["activeVersion"], old)
        self.assertNotEqual(changed["pendingVersion"], old)
        self.assertEqual(changed["state"], "agreement_changed")
        with self.assertRaises(W.Problem):
            D.authorize_config(
                self.round_config(5), self.thread["id"]
            )
        with self.assertRaises(W.Problem):
            D.lock(
                self.thread["id"],
                self.job["id"],
                dict(
                    version=changed["pendingVersion"],
                    confirm=True,
                    expectedRevision=locked["revision"],
                ),
            )

    def test_budget_and_boundary_changes_invalidate_mandate(self):
        self.create()
        self.lock()
        path = D.directory(self.job["id"]) / "contract" / "done.json"
        data = W.read(path)
        data["limits"]["modelCalls"] = 120
        W.atomic_json(path, data)
        self.assertFalse(D.mandate_status(self.job["id"])["ok"])
        with self.assertRaises(W.Problem):
            D.authorize_config(
                self.round_config(5), self.thread["id"]
            )

    def test_invalid_criteria_and_unbounded_budget_are_not_silently_ignored(self):
        self.create()
        for patch in [
            dict(maxRounds=0),
            dict(modelCalls=0),
            dict(criteria=[dict(id="x", kind="unknown", text="cannot guess")]),
            dict(criteria=[dict(id="x", kind=[], text="invalid type")]),
            dict(
                criteria=[
                    dict(
                        id="x",
                        kind="code_check",
                        text="invalid resource",
                        resourceId=[],
                        argv=["check"],
                    )
                ]
            ),
            dict(
                criteria=[
                    dict(
                        id="x",
                        kind="code_check",
                        text="run",
                        resourceId="not-granted",
                        argv=["python", "check.py"],
                    )
                ]
            ),
        ]:
            with self.assertRaises(W.Problem):
                D.propose(
                    self.thread["id"],
                    self.job["id"],
                    dict(self.spec, **patch),
                    self.job["revision"],
                )
        self.assertEqual(len(D.load(self.thread["id"], self.job["id"])["versions"]), 1)

    def test_skip_and_defer_are_recorded_claims_not_passed_checks(self):
        self.create()
        self.lock()
        D.record_progress(
            self.thread["id"],
            self.job["id"],
            "report",
            "deferred",
            "资料不足，下一轮再处理",
            source=dict(actionId="a" * 32, runId="b" * 32),
        )
        evaluation = D.evaluate(self.thread["id"], self.job["id"], self.sv)
        self.assertFalse(evaluation["allChecksMet"])
        self.assertEqual(evaluation["criteria"][0]["claim"]["disposition"], "deferred")
        self.assertEqual(evaluation["criteria"][0]["result"], "uncovered")
        self.assertIsNone(D.load(self.thread["id"], self.job["id"]).get("decision"))

    def test_agent_check_reports_self_assessment_without_objective_proof(self):
        import os
        from pathlib import Path
        from loop import execution_policy as E
        from loop.session import Session
        from loop.tools import reset_call, set_call

        _, self.thread = self.call("POST")
        self.spec = dict(goal="报告", boundaries="仅用本会话资料",
                         criteria=[dict(id="review", kind="agent_check", text="核对引用与来源")],
                         maxRounds=3, modelCalls=20)
        self.job = D.create(self.thread["id"], self.spec)
        locked = self.lock(acknowledge_weak_checks=False)
        ident, jid = self.thread["id"], self.job["id"]
        workspace = Path(W.workspace(projects.conversation(ident)["workspaceId"])["path"])
        directory = self.root / "runs" / ident
        directory.mkdir(parents=True, exist_ok=True)
        D.RT.register(directory, os.getpid())
        session = Session(directory)
        E.begin(session, self.round_config(5), workspace, entry="native_l0")
        args = dict(job_id=jid, criterion_id="review", disposition="claimed_done",
                    note="已逐一核对报告和来源")
        source = dict(runId=session.run_id, sessionId=ident, role="executor")

        # Ordinary execution, another version and an unreserved run cannot
        # make progress on this agreement.
        for other_run, config, version in (
            ("a" * 32, E.defaults(), None),
            ("b" * 32, self.round_config(5), "different-version"),
            ("c" * 32, self.round_config(5), locked["activeVersion"]),
        ):
            target = directory / "execution-runs" / (other_run + ".json")
            native = dict(runId=other_run, entry="native_l0", config=config, delegationVersion=version)
            W.atomic_json(target, native)
            with self.subTest(run=other_run):
                token = set_call(dict(source, runId=other_run))
                try:
                    with self.assertRaises(W.Problem) as denied:
                        D.tool(workspace, "progress", **args)
                    self.assertEqual(denied.exception.code, "wrong_source")
                finally:
                    reset_call(token)
        self.assertEqual(D.load(ident, jid)["progress"], [])

        # The exact original executor run can record a defer and later report
        # a self-check. Neither call confers objective code or artifact proof.
        token = set_call(source)
        try:
            D.tool(workspace, "progress", **dict(args, disposition="deferred", note="资料尚待核对"))
            self.assertFalse(D.evaluate(ident, jid, self.sv)["allChecksMet"])
            D.tool(workspace, "progress", **args)
        finally:
            reset_call(token)
        evaluation = D.evaluate(ident, jid, self.sv)
        self.assertTrue(evaluation["allChecksMet"])
        self.assertEqual(evaluation["criteria"][0]["result"], "reported")
        self.assertIsNone(evaluation["criteria"][0]["claim"]["proof"])


if __name__ == "__main__":
    unittest.main()
