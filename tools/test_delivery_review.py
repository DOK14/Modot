import unittest
import uuid
from loop import workbench as W, artifacts, delivery_review as D
from tools.test_conversations import ConversationFixture


class DeliveryReviewTests(ConversationFixture, unittest.TestCase):
    def test_required_item_needs_matching_demand_and_current_target(self):
        from unittest.mock import patch
        from loop.filelock import atomic_json

        self.setup_delivery()
        ident = self.thread["id"]
        directory = self.root / ident
        directory.mkdir(exist_ok=True)
        task = dict(id="a" * 32, revision=1)
        atomic_json(directory / "session.json", dict(taskInput=task, run_id="b" * 32))
        with patch.object(self.sv, "_resolve_sid", return_value=directory):
            code, result = self.command("requirement", text="需逐项核对报告",
                                        required=True, target=self.target)
            self.assertEqual(code, 200, result)
            requirement = result["record"]["id"]
            self.assertFalse(D.executor_gate(directory, task)["ok"])
            code, result = self.command("coverage", requirementId=requirement, target=self.target,
                                        kind="model", note="看起来通过")
            self.assertEqual(code, 200, result)
            self.assertFalse(D.executor_gate(directory, task)["ok"])
            code, result = self.command("coverage", requirementId=requirement, target=self.target,
                                        kind="human", note="我已核对原报告")
            self.assertEqual(code, 200, result)
            self.assertTrue(D.executor_gate(directory, task)["ok"])
            self.assertFalse(D.executor_gate(directory, dict(task, revision=2))["ok"])
            self.assertTrue(D.executor_gate(directory, dict(task, id="c" * 32))["ok"])
            artifacts.publish(ident, {"title": "报告", "text": "changed", "artifactId": self.artifact["id"],
                                      "expectedVersion": self.target["versionId"]}, {"actor": "user"})
            self.assertFalse(D.executor_gate(directory, task)["ok"])

    def test_active_and_unknown_execution_cannot_be_marked_accepted(self):
        import os, json

        self.setup_delivery()
        self.command("requirement", text="人工核对报告")
        directory = self.root / self.thread["id"]
        W.RT.register(directory, os.getpid())
        self.assertEqual(
            self.command(
                "accept",
                target=self.target,
                confirm=True,
                acknowledgeGaps=True,
                reason="尝试过早接受",
            )[0],
            409,
        )
        (directory / "runtime.json").write_text(
            json.dumps(
                dict(
                    run_id="unknown", pid=999999999, identity="missing", state="running"
                )
            )
        )
        self.assertEqual(
            self.command(
                "accept",
                target=self.target,
                confirm=True,
                acknowledgeGaps=True,
                reason="尝试把未知当完成",
            )[0],
            409,
        )
        self.assertEqual(self.view()[1]["decisions"], [])

    def test_total_budget_and_corruption_preserve_previous_records(self):
        from unittest.mock import patch

        self.setup_delivery()
        path, _ = D.storage(self.thread["id"])
        with patch.object(D, "MAX_BYTES", 32 * 1024):
            for _ in range(10):
                original = path.read_bytes() if path.exists() else None
                code, result = self.command("requirement", text="😀" * 2000)
                if code == 413:
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(self.view()[0], 200)
                    break
                self.assertEqual(code, 200, result)
            else:
                self.fail("byte budget was not enforced")
        path.write_text("{")
        self.assertEqual(self.view()[0], 503)
        self.assertEqual(
            self.call(
                "POST",
                self.url,
                {
                    "id": uuid.uuid4().hex,
                    "operation": "requirement",
                    "text": "do not reset",
                    "expectedRevision": 0,
                },
            )[0],
            503,
        )
        self.assertEqual(path.read_text(), "{")

    def test_all_finding_and_decision_history_remains_reachable_by_cursor(self):
        self.setup_delivery()
        self.command("requirement", text="报告可核对")
        for i in range(31):
            self.assertEqual(
                self.command("finding", target=self.target, text="发现" + str(i))[0],
                200,
            )
        for i in range(21):
            self.assertEqual(
                self.command(
                    "reject", target=self.target, confirm=True, reason="退回" + str(i)
                )[0],
                200,
            )
        seen_findings = set()
        seen_decisions = set()
        q = {"kind": ["artifact"], "target": [self.artifact["id"]]}
        for _ in range(5):
            code, state = W.handle(
                "GET", "/api/v2/conversations/threads" + self.url, q, {}, self.sv
            )
            self.assertEqual(code, 200, state)
            seen_findings.update(f["id"] for f in state["findings"])
            seen_decisions.update(d["id"] for d in state["decisions"])
            if not state["findingsHasMore"] and not state["decisionsHasMore"]:
                break
            q.update(
                finding_before=[str(state["findingsNextBefore"] or 1)],
                decision_before=[str(state["decisionsNextBefore"] or 1)],
            )
        self.assertEqual(len(seen_findings), 31)
        self.assertEqual(len(seen_decisions), 21)
        self.assertEqual(
            self.command(
                "finding_state",
                findingId=next(iter(seen_findings)),
                state="closed",
                reason="逐项核对已解决",
            )[0],
            200,
        )

    def setup_delivery(self):
        _, self.thread = self.call("POST")
        self.url = "/" + self.thread["id"] + "/delivery"
        first = artifacts.publish(
            self.thread["id"],
            {"title": "报告", "text": "模型声称全部通过"},
            {"actor": "user"},
        )
        self.artifact = first
        self.target = D.current_target(
            self.thread["id"], {"kind": "artifact", "id": first["id"]}
        )
        return first

    def command(self, operation, **fields):
        path, _ = D.storage(self.thread["id"])
        body = dict(
            id=uuid.uuid4().hex,
            operation=operation,
            expectedRevision=D.load(path)["revision"],
            **fields,
        )
        return self.call("POST", self.url, body)

    def view(self):
        return W.handle(
            "GET",
            "/api/v2/conversations/threads" + self.url,
            {"kind": ["artifact"], "target": [self.artifact["id"]]},
            {},
            self.sv,
        )

    def test_model_success_words_are_only_opinion_and_missing_proof_cannot_be_automatic(
        self,
    ):
        self.setup_delivery()
        code, result = self.command("requirement", text="报告须有准确依据")
        self.assertEqual(code, 200, result)
        requirement = result["record"]["id"]
        self.assertEqual(
            self.command(
                "coverage",
                requirementId=requirement,
                target=self.target,
                kind="automatic",
                note="一切通过",
            )[0],
            409,
        )
        self.assertEqual(
            self.command(
                "coverage",
                requirementId=requirement,
                target=self.target,
                kind="model",
                note="模型说一切通过",
            )[0],
            200,
        )
        code, state = self.view()
        self.assertEqual(code, 200, state)
        self.assertEqual(state["requirements"][0]["coverage"][0]["status"], "opinion")
        self.assertTrue(state["gaps"])
        self.assertEqual(
            self.command("accept", target=self.target, confirm=True, reason="我看过了")[
                0
            ],
            409,
        )
        self.assertEqual(
            self.command(
                "accept",
                target=self.target,
                confirm=True,
                acknowledgeGaps=True,
                reason="我人工核对并接受已知缺口",
            )[0],
            200,
        )
        self.assertFalse(self.view()[1]["decisions"][-1]["stale"])

    def test_new_artifact_and_requirement_revision_stale_previous_acceptance_and_findings_reopen(
        self,
    ):
        self.setup_delivery()
        _, req = self.command("requirement", text="要求一")
        _, finding = self.command("finding", target=self.target, text="缺少来源")
        self.assertEqual(
            self.command(
                "finding_state",
                findingId=finding["record"]["id"],
                state="closed",
                reason="已补充来源",
            )[0],
            200,
        )
        self.assertEqual(
            self.command(
                "finding_state",
                findingId=finding["record"]["id"],
                state="open",
                reason="重新核对发现错误",
            )[0],
            200,
        )
        self.assertEqual(
            self.command(
                "accept",
                target=self.target,
                confirm=True,
                acknowledgeGaps=True,
                reason="接受版本一",
            )[0],
            200,
        )
        old = self.target
        artifacts.publish(
            self.thread["id"],
            {
                "title": "报告",
                "text": "版本二",
                "artifactId": self.artifact["id"],
                "expectedVersion": old["versionId"],
            },
            {"actor": "user"},
        )
        self.assertTrue(self.view()[1]["decisions"][-1]["stale"])
        self.assertEqual(
            self.command(
                "accept",
                target=old,
                confirm=True,
                acknowledgeGaps=True,
                reason="偷用旧版本",
            )[0],
            409,
        )
        self.command("requirement", requirementId=req["record"]["id"], text="修订要求")
        self.assertEqual(len(self.view()[1]["requirements"][0]["history"]), 1)
        finding_row = self.view()[1]["findings"][0]
        self.assertEqual(finding_row["state"], "open")
        self.assertEqual(len(finding_row["history"]), 2)

    def test_model_cannot_accept_or_claim_human_confirmation_and_human_retries_are_idempotent(
        self,
    ):
        self.setup_delivery()
        path, _ = D.storage(self.thread["id"])
        body = dict(
            id=uuid.uuid4().hex,
            operation="requirement",
            expectedRevision=0,
            text="报告准确",
        )
        first = self.call("POST", self.url, body)
        self.assertEqual(first[0], 200, first)
        self.assertEqual(self.call("POST", self.url, body), first)
        with self.assertRaises(W.Problem):
            D.mutate(
                self.thread["id"],
                dict(operation="accept", target=self.target),
                self.sv,
                actor="agent",
                source={"actionId": "a" * 32},
            )

        with self.assertRaises(W.Problem):
            D.mutate(
                self.thread["id"],
                dict(
                    operation="coverage",
                    target=self.target,
                    expectedRevision=D.load(path)["revision"],
                    requirementId=first[1]["record"]["id"],
                    kind="human",
                    note="模型冒充用户",
                ),
                self.sv,
                actor="agent",
                source={"actionId": "a" * 32},
            )

    def test_model_tool_cannot_accept_even_with_forged_operation_or_actor(self):
        from loop import projects, loop as L
        from loop.tools import default_registry
        from loop.provider import MockProvider
        from loop.session import Session

        self.setup_delivery()
        root = W.workspace(projects.conversation(self.thread["id"])["workspaceId"])[
            "path"
        ]
        session = Session(self.root / self.thread["id"])
        provider = MockProvider(
            [
                {
                    "tool": "record_delivery_evidence",
                    "args": {
                        "payload": {
                            "operation": "accept",
                            "actor": "user",
                            "expectedRevision": 0,
                            "target": self.target,
                            "confirm": True,
                            "reason": "all passed",
                        }
                    },
                },
                {"text": "done"},
            ]
        )
        L.run(
            "try acceptance",
            provider,
            default_registry(root, sub_dir=session.dir / "sub"),
            lambda _: {"ok": True},
            session=session,
            max_turns=2,
        )
        self.assertEqual(self.view()[1]["decisions"], [])


class CodeDeliveryReviewTests(ConversationFixture, unittest.TestCase):
    from tools import test_agent_code as A

    setup_code = A.AgentCodeTests.setup_code
    grant = A.AgentCodeTests.grant
    run_tool = A.AgentCodeTests.run_tool
    _cleanup_code_fixture = A.AgentCodeTests._cleanup_code_fixture

    def setUp(self):
        super().setUp(defer_temp_cleanup=True)
        self.addCleanup(self._cleanup_code_fixture)

    def test_evidence_targets_pin_review_findings_checks_and_versions(self):
        import sys
        import json
        from loop import action_review, completion_review, evidence, loop as L
        from loop.filelock import atomic_json
        from loop.provider import MockProvider
        from loop.tools import default_registry

        root = self.setup_code()
        W.safe_git(self.ws, ["checkout", "-b", "agent/evidence"])
        (root / ".gitignore").write_text("__pycache__/\n", encoding="utf8")
        W.safe_git(self.ws, ["add", ".gitignore"])
        W.safe_git(self.ws, ["commit", "-m", "ignore test cache"])
        ident = self.t["id"]
        rid = self.r["id"]
        base = f"/api/v2/conversations/threads/{ident}"

        def get(suffix, query=None, status=200):
            actual, result = W.handle("GET", base + suffix, query or {}, {}, self.sv)
            self.assertEqual(actual, status, result)
            return result

        def command(operation, **fields):
            data = D.load(D.storage(ident)[0])
            status, row = self.call("POST", f"/{ident}/delivery",
                dict(id=uuid.uuid4().hex, operation=operation, expectedRevision=data["revision"], **fields))
            self.assertEqual(status, 200, row)
            return row["record"]

        def resolve(kind, item, run_id):
            return get("/evidence/targets/resolve", {"kind": [kind], "id": [item], "runId": [run_id]})

        selected = D.current_target(ident, dict(kind="code", id=rid))
        requirement = command("requirement", text="同名公开检查")
        first = self.run_tool("run_project_check", dict(resource_id=rid, argv=[sys.executable, "check.py"],
                              expected_revision=selected["revision"]))
        action_id, run_id = first["action_id"], first["run_id"]
        action = evidence.detail(ident, action_id, self.sv)
        operation_id = action["impact"]["operationId"]
        coverage = command("coverage", requirementId=requirement["id"], kind="automatic", target=selected,
                           actionId=action_id, note="同一入口，保留首轮实际失败")
        first_target = resolve("check", operation_id, run_id)["target"]
        self.assertEqual(first_target,
            dict(kind="check-log", conversationId=ident, runId=run_id, actionId=action_id,
                 operationId=operation_id, workspaceId=self.ws["id"], version=selected,
                 evidenceRevision=action["evidenceRevision"]))
        self.assertEqual(resolve("check", action_id, run_id)["target"], first_target)
        self.assertIsNone(resolve("check", rid, run_id)["target"])
        requirement_target = resolve("requirement", requirement["id"], run_id)["target"]
        self.assertEqual((requirement_target["reviewRecordId"], requirement_target["actionId"],
                          requirement_target["version"]), (coverage["id"], action_id, selected))
        self.assertEqual(resolve("coverage", coverage["id"], run_id)["target"], requirement_target)
        log_path = f"/code-operations/{operation_id}/output"
        self.assertIn("AssertionError", get(log_path, {"evidenceRevision": [action["evidenceRevision"]]})["text"])
        self.assertEqual(get(log_path, {"evidenceRevision": ["0" * 64]}, status=409)["code"], "evidence_changed")

        review = completion_review.record_path(self.session.dir, run_id)
        review.parent.mkdir(exist_ok=True)
        atomic_json(review, dict(ownerRunId=run_id, checkOperations={operation_id: dict(operationId=operation_id,
                    resourceId=rid, runId=run_id)}))
        self.assertEqual(resolve("review", run_id, run_id)["target"], dict(first_target, reviewRecordId=run_id))

        finding_args = {"payload": dict(operation="finding", expectedRevision=D.load(D.storage(ident)[0])["revision"],
                                        target=selected, text="审查发现保留在此版本")}
        L.run("为当前版本登记审查发现",
              MockProvider([dict(tool="record_delivery_evidence", args=finding_args), dict(text="done")]),
              default_registry(self.execution_root, sub_dir=self.session.dir / "sub"),
              lambda _: {"ok": True}, session=self.session, max_turns=2)
        events = [json.loads(line) for line in self.session.events_path.read_text(encoding="utf8").splitlines()]
        finding_event = next(event for event in reversed(events)
                             if event["act"] == "tool" and event.get("tool") == "record_delivery_evidence")
        self.assertTrue(finding_event["ok"], finding_event)
        finding = D.load(D.storage(ident)[0])["findings"][-1]
        finding_target = resolve("defect", finding["id"], finding_event["run_id"])["target"]
        self.assertEqual((finding_target["reviewRecordId"], finding_target["actionId"], finding_target["version"]),
                         (finding["id"], finding_event["action_id"], selected))
        original_finding = evidence.detail(ident, finding_target["actionId"], self.sv)
        malformed = dict(original_finding, input={"payload": dict(operation="finding", target=dict(selected, id=[]))})
        self.assertTrue(action_review.graph(ident, malformed, 0)["restricted"])
        self.assertIsNone(resolve("finding", finding["id"], run_id)["target"])
        human = command("finding", target=selected, text="没有原记录动作的人工说明")
        self.assertEqual(resolve("finding", human["id"], run_id)["reason"], "evidence_unbound")

        self.run_tool("write_project_file", dict(resource_id=rid, relative_path="calc.py",
            text="def add(a,b):\n    return a+b\n", expected_revision=W.file_read(self.ws, "calc.py")["revision"]))
        current = D.current_target(ident, selected)
        second = self.run_tool("run_project_check",
            dict(resource_id=rid, argv=[sys.executable, "check.py"], expected_revision=current["revision"]))
        again = resolve("check", second["action_id"], second["run_id"])["target"]
        self.assertNotEqual(again["version"], selected)
        self.assertIsNone(resolve("check", operation_id, second["run_id"])["target"])
        self.assertIsNone(resolve("requirement", requirement["id"], second["run_id"])["target"])
        self.assertEqual(resolve("check", operation_id, run_id)["target"], first_target)

        status, response = self.call("POST", f"/{ident}/archive", {"archived": True})
        self.assertEqual(status, 200, response)
        archived = resolve("requirement", requirement["id"], run_id)
        self.assertTrue(archived["archived"])
        self.assertEqual(archived["target"], requirement_target)
        (self.session.dir / "evidence-output" / (action_id + ".json")).unlink()
        missing = resolve("requirement", requirement["id"], run_id)
        self.assertIsNone(missing["target"])
        self.assertEqual(missing["reason"], "evidence_missing")

        self.assertEqual(self.grant(permission="none")[0], 200)
        for kind, item, owner in (("check", operation_id, run_id), ("finding", finding["id"], finding_event["run_id"])):
            denied = resolve(kind, item, owner)
            self.assertIsNone(denied["target"])
            self.assertEqual(denied["reason"], "resource_denied")
        self.assertEqual(get(log_path, status=403)["code"], "resource_denied")
        self.assertEqual(get("/evidence/" + finding_target["actionId"] + "/output", status=403)["code"], "resource_denied")

    def test_actual_failed_and_passed_checks_bind_exact_worktree_and_old_proof_stales(
        self,
    ):
        import sys
        from loop import evidence

        path = self.setup_code()
        W.safe_git(self.ws, ["checkout", "-b", "agent/delivery"])
        (path / ".gitignore").write_text("__pycache__/\n")
        W.safe_git(self.ws, ["add", ".gitignore"])
        W.safe_git(self.ws, ["commit", "-m", "ignore test cache"])
        url = "/" + self.t["id"] + "/delivery"

        def command(operation, **fields):
            data = D.load(D.storage(self.t["id"])[0])
            return self.call(
                "POST",
                url,
                dict(
                    id=uuid.uuid4().hex,
                    operation=operation,
                    expectedRevision=data["revision"],
                    **fields,
                ),
            )

        def view():
            return W.handle(
                "GET",
                "/api/v2/conversations/threads" + url,
                {"kind": ["code"], "target": [self.r["id"]]},
                {},
                self.sv,
            )

        code, requirement = command("requirement", text="add(2,3)得到5，真实检查退出0")
        self.assertEqual(code, 200, requirement)
        for expected in ("failed", "passed"):
            if expected == "passed":
                self.run_tool(
                    "write_project_file",
                    {
                        "resource_id": self.r["id"],
                        "relative_path": "calc.py",
                        "text": "def add(a,b):\n    return a+b\n",
                        "expected_revision": W.file_read(self.ws, "calc.py")[
                            "revision"
                        ],
                    },
                )
            selected = D.current_target(
                self.t["id"], dict(kind="code", id=self.r["id"])
            )
            self.run_tool(
                "run_project_check",
                {
                    "resource_id": self.r["id"],
                    "argv": [sys.executable, "check.py"],
                    "expected_revision": selected["revision"],
                },
            )
            actions = evidence.route(
                self.t["id"], [], "GET", {"tool": ["run_project_check"]}, self.sv
            )[1]["actions"]
            code, result = command(
                "coverage",
                requirementId=requirement["record"]["id"],
                kind="automatic",
                target=selected,
                actionId=actions[0]["id"],
                note="运行实际加法断言；只覆盖该用例",
            )
            self.assertEqual(
                code,
                200,
                dict(
                    result,
                    actualFact=evidence.detail(self.t["id"], actions[0]["id"], self.sv),
                    target=selected,
                ),
            )
            self.assertEqual(
                view()[1]["requirements"][0]["coverage"][0]["status"], expected
            )
            if expected == "failed":
                (path / "extra.txt").write_text("external version change")
                self.assertTrue(view()[1]["requirements"][0]["coverage"][0]["stale"])
