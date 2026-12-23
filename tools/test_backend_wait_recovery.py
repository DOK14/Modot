"""Local HTTP acceptance for waiting and resuming each execution mode."""

import collections
from contextlib import closing
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


APP = Path(__file__).resolve().parents[1]
BASE = "/api/v2/conversations/threads"


class WaitRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="wait-recovery-")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.data = cls.root / "data"
        cls.model_calls = []
        cls.model_errors = []
        cls.steps = collections.deque()

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                body = {"data": [{"id": "local", "context_window": 100000,
                                  "max_output_tokens": 1024}]}
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_POST(self):
                try:
                    request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    messages = request["messages"]
                    system = messages[0]["content"]
                    role = "planner" if system.startswith("你是「规划者」") else (
                        "reviewer" if system.startswith("你是「复核者」") else "executor")
                    expected, reply = cls.steps.popleft()
                    cls.model_calls.append(role)
                    if expected != role:
                        raise AssertionError(f"Expected {expected}, received {role}")
                    if callable(reply):
                        reply = reply(messages)
                    reason = "tool_calls" if "tool_calls" in reply else "stop"
                    payload = {"choices": [{"delta": reply, "message": reply,
                                            "finish_reason": reason}]}
                    self.send_response(200)
                    if request.get("stream"):
                        self.send_header("Content-Type", "text/event-stream")
                        raw = "data: " + json.dumps(payload) + "\n\ndata: [DONE]\n\n"
                    else:
                        self.send_header("Content-Type", "application/json")
                        raw = json.dumps(payload)
                    self.end_headers()
                    self.wfile.write(raw.encode())
                except Exception as error:
                    cls.model_errors.append(str(error))
                    self.send_error(400)

        model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        thread = threading.Thread(target=model.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(model.server_close)
        cls.addClassCleanup(model.shutdown)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        cls.url = f"http://127.0.0.1:{port}"
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("HARNESS_", "PYTHON"))}
        env.update(HARNESS_DATA=str(cls.data), HARNESS_APP=str(APP),
                   HARNESS_TOKEN="owned-wait-fixture", PYTHONUTF8="1",
                   HARNESS_MODELS=str(cls.root / "models.json"),
                   HARNESS_CREDS=str(cls.root / "no-credentials.env"),
                   HARNESS_HOOKS=str(cls.root / "no-hooks.json"),
                   HARNESS_HABITS=str(cls.root / "habits.md"),
                   HARNESS_HABITS_INDEX=str(cls.root / "habits.json"),
                   HARNESS_BASELINE_HITS=str(cls.root / "hits.jsonl"))
        for prefix in ("HARNESS", "HARNESS_PLAN", "HARNESS_REVIEW"):
            env.update({prefix + "_MODEL": "local", prefix + "_API_KEY": "local-fixture",
                        prefix + "_BASE_URL": f"http://127.0.0.1:{model.server_port}/v1",
                        prefix + "_MAXTOK": "1024"})
        with (cls.root / "server.log").open("wb") as log:
            cls.server = subprocess.Popen(
                [sys.executable, "-X", "utf8", "bin/server.py", "--port", str(port)],
                cwd=APP, env=env, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

        def stop():
            cls.server.terminate()
            cls.server.wait(timeout=10)

        cls.addClassCleanup(stop)
        cls.opener = build_opener(ProxyHandler({}))
        cls.wait(lambda: cls.request("/api/health")[0] == 200)

    @staticmethod
    def wait(check):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                if value := check():
                    return value
            except (OSError, ValueError):
                pass
            time.sleep(0.15)
        raise AssertionError("Timed out waiting for backend state")

    @classmethod
    def request(cls, route, body=None, *, authenticated=True, request_id=None):
        headers = {"Content-Type": "application/json"}
        if authenticated:
            headers["X-Harness-Token"] = "owned-wait-fixture"
        if request_id:
            headers["X-Request-ID"] = request_id
        request = Request(cls.url + route, None if body is None else json.dumps(body).encode(), headers)
        try:
            response = cls.opener.open(request, timeout=10)
        except HTTPError as error:
            response = error
        with response:
            return response.code, json.load(response)

    def api(self, route, body=None):
        status, result = self.request(route, body)
        self.assertEqual(status, 200, result)
        return result

    def setUp(self):
        self.steps.clear()
        self.model_calls.clear()
        self.model_errors.clear()

    def tool(self, name, args, call="tool"):
        return {"tool_calls": [{"index": 0, "id": call, "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)}}]}

    def ask(self):
        return self.tool("ask_human", {"question": "选择哪一项？", "options": ["同意", "重选"]})

    def publish(self):
        return self.tool("publish_artifact", {"title": "验收成果", "text": "owned-marker"}, "publish")

    def conversation(self):
        ident = self.api(BASE, {"title": self._testMethodName})["id"]
        return BASE + "/" + ident, self.data / "runs" / ident

    def settled(self, directory, old=None):
        from loop.runtime import status

        def check():
            runtime = status(directory)
            checkpoint = json.loads((directory / "session.json").read_text(encoding="utf8"))
            if runtime.get("run_id") != old and not runtime["active"] and (
                    checkpoint.get("run_id") == runtime["run_id"]):
                return checkpoint
        return self.wait(check)

    def verify_wait(self, directory, role, prior=None):
        checkpoint = self.settled(directory, prior)
        self.assertEqual(checkpoint["status"], "needs_human", (checkpoint.get("why"), self.model_errors))
        events = [json.loads(line) for line in
                  (directory / "events.jsonl").read_text(encoding="utf8").splitlines()]
        events = [row for row in events if row.get("run_id") == checkpoint["run_id"]]
        self.assertTrue(any(row.get("act") == "role_phase" and row.get("role") == role
                            and row.get("state") == "waiting_human" for row in events), events[-5:])
        self.assertTrue(any(row.get("act") == "ask_human" and row.get("options") == ["同意", "重选"]
                            for row in events))
        self.assertFalse(self.model_errors)
        self.assertFalse(self.steps)
        return checkpoint["run_id"]

    def require_answer(self, messages):
        self.assertIn("同意", json.dumps(messages, ensure_ascii=False))
        return {"content": "恢复后完成"}

    def check_mode(self, wait_role, first, after):
        base, directory = self.conversation()
        self.steps.extend(first)
        self.api(base + "/send", {"text": "只处理本会话"})
        run_id = self.verify_wait(directory, wait_role)
        self.steps.extend(after)
        self.api(base + "/send", {"text": "同意"})
        completed = self.settled(directory, run_id)
        self.assertEqual(completed["status"], "success",
                         (completed.get("why"), completed.get("taskInput"), self.model_calls, self.model_errors))
        self.assertEqual(self.model_calls, [role for role, _ in first + after])
        self.assertFalse(self.model_errors)
        self.assertFalse(self.steps)
        self.steps.append(("executor", {"content": "新问题的答复"}))
        self.api(base + "/send", {"text": "另一个问题"})
        followup = self.settled(directory, completed["run_id"])
        self.assertEqual(followup["status"], "success")
        self.assertFalse(followup.get("roleWait"))
        self.assertFalse(self.model_errors)
        self.assertFalse(self.steps)

    def test_l0_executor(self):
        self.check_mode("executor", [("executor", self.ask())],
                        [("executor", self.require_answer)])

    def test_existing_session_sends_long_and_quote_heavy_followups_intact(self):
        base, directory = self.conversation()
        self.steps.append(("executor", {"content": "准备好了"}))
        self.api(base + "/send", {"text": "接下来请只回复收到。"})
        run = self.settled(directory)
        followups = (
            "普通测试段落。" * 6755 + "测试结束。好",
            '"字段",' * 5500,  # 正文本身不足 32K，Windows 命令行转义后会超长。
            "普通续问\r\n  保留缩进、引号和表情🙂",
        )
        requests = []

        def reply(messages):
            requests.append([m["content"] for m in messages if m["role"] == "user"])
            return {"content": "收到"}

        for text in followups:
            self.steps.append(("executor", reply))
            self.api(base + "/send", {"text": text})
            run = self.settled(directory, run["run_id"])
            self.assertEqual(run["status"], "success")
        self.assertFalse(self.model_errors)
        self.assertEqual(len(requests), len(followups))
        # 主模型还会收到历史与运行说明，只比对本轮正文。
        for text, received in zip(followups, requests):
            with self.subTest(chars=len(text)):
                self.assertEqual(sum(m == text or m.startswith(text + "\n") for m in received), 1)
        events = (directory / "events.jsonl").read_text(encoding="utf8").splitlines()
        users = [e for e in map(json.loads, events) if e.get("act") == "user"]
        self.assertEqual(tuple(e.get("recordText", e["text"]) for e in users[1:]), followups)

    def test_retired_modes_reject_public_selection_launch_and_recovery(self):
        base, directory = self.conversation()
        config = self.api(base + "/execution")
        self.assertEqual([route["id"] for route in config["routes"]], ["l0"])
        for crew in ("l1", "l2", "l3", "l4"):
            with self.subTest(crew=crew):
                self.assertGreaterEqual(self.request(base + "/execution", {
                    "crew": crew, "expectedRevision": config["next"]["revision"],
                })[0], 400)
                self.assertGreaterEqual(self.request(base + "/send", {"crew": crew, "text": "旧档位"})[0], 400)
                status, receipt = self.request("/api/sessions", {"crew": crew, "task": "旧档位"})
                self.assertEqual((status, receipt.get("code")), (410, "legacy_session_write_retired"))
        self.assertEqual(self.request(base + "/resume-roles")[0], 404)
        self.assertEqual(self.request(base + "/resume-roles", {"expectedRunId": "a" * 32})[0], 404)
        self.assertFalse((directory / "session.json").exists())
        self.assertFalse(self.model_calls)

    def test_old_jobs_are_readable_but_only_the_conversation_controller_owns_live_delegations(self):
        from loop.filelock import atomic_json

        base, _ = self.conversation()
        old_id = "job-old-l4-fixture"
        root = self.data / "runs" / "jobs"
        atomic_json(root / old_id / "job.json", {"crew": "l4"})
        old_task = root / old_id / "task.md"
        old_task.write_text("旧委托证据\n", encoding="utf-8")
        modern = self.api(base + "/delegations", {"spec": {
            "goal": "只记录已确认的结论", "boundaries": "只读",
            "maxRounds": 2, "modelCalls": 12,
            "criteria": [{"id": "review", "text": "用户核对", "kind": "manual"}],
        }})
        found = {row["id"]: row for row in self.api("/api/jobs")["jobs"]}
        self.assertEqual(found[old_id]["task"], "旧委托证据")
        self.assertNotIn(modern["id"], found)
        self.assertEqual(self.api("/api/jobs/" + old_id)["job"]["crew"], "l4")
        self.assertEqual(self.request("/api/jobs/" + modern["id"])[0], 404)
        for ident in (old_id, modern["id"]):
            for action in ("draft", "lock", "run", "say", "verdict"):
                code, response = self.request(f"/api/jobs/{ident}/{action}", {})
                self.assertEqual((code, response.get("code")), (410, "execution_retired"))
        self.assertEqual(old_task.read_text("utf-8"), "旧委托证据\n")
        self.assertFalse(self.model_calls)

    def test_workspace_job_list_only_reads_metadata_for_other_checkouts(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from loop import legacy_job_archive as archives, workbench
        from loop.filelock import atomic_json

        runs = self.root / "archive-list-reads" / "runs"
        jobs = runs / "jobs"
        selected, other = jobs / "selected-job", jobs / "other-job"
        checkout = self.root / "selected-checkout"
        atomic_json(selected / "job.json", {"cwd": str(checkout)})
        atomic_json(other / "job.json", {"cwd": str(self.root / "other-checkout")})
        (selected / "task.md").write_text("匹配当前检出目录\n", encoding="utf-8")
        archive = archives.LegacyJobArchive(runs, jobs)

        with (patch.object(archive, "overview", side_effect=AssertionError("List should not load overview")) as overview,
              patch.object(archive, "_watch", side_effect=AssertionError("List should not read watch log")),
              patch.object(archives, "_read_json", wraps=archives._read_json) as read,
              patch.object(archives.RT, "status", return_value={"active": False, "state": "idle"}) as status):
            server = SimpleNamespace(_jobs_index=archive.index, _job_overview=overview)
            code, result = workbench._workspace_registry_route({"path": str(checkout)}, "jobs", "GET", {}, server)

        self.assertEqual((code, [job["id"] for job in result["jobs"]]), (200, [selected.name]))
        self.assertEqual([call.args[0] for call in read.call_args_list if other in call.args[0].parents],
                         [other / "job.json"])
        status.assert_called_once_with(selected)

    def test_unmanaged_legacy_checkpoints_are_read_only(self):
        from loop.filelock import atomic_json

        for crew in ("l1", "l2", "l3", "l4"):
            with self.subTest(crew=crew):
                _, directory = self.conversation()
                (directory / "crew.txt").write_text(crew, encoding="utf-8")
                atomic_json(directory / "session.json", dict(run_id="a" * 32,
                            msgs=[dict(role="user", content="仅保存的旧任务")], status="paused"))
                legacy = "/api/sessions/" + directory.name
                for action in ("say", "interrupt"):
                    status, reply = self.request(legacy + "/" + action, {"text": "继续旧任务"})
                    self.assertEqual((status, reply.get("code")), (410, "legacy_session_write_retired"), reply)
                self.assertFalse((directory / "interrupt.json").exists())
        self.assertFalse(self.model_calls)
        self.assertFalse(self.model_errors)

    def test_retired_session_writes_preserve_history_and_recover_existing_receipts(self):
        from loop import operations
        from loop.filelock import atomic_json

        runs = self.data / "runs"
        directory = runs / "app-legacy-http-fixture"
        directory.mkdir()
        route = "/api/sessions/" + directory.name
        checkpoint = {"status": "success", "final": "旧答复保留",
                      "msgs": [{"role": "user", "content": "旧会话原文"}]}
        event = {"seq": 1, "act": "say", "role": "executor", "text": checkpoint["final"]}
        atomic_json(directory / "session.json", checkpoint)
        (directory / "task.md").write_text("旧会话原文\n", encoding="utf8")
        (directory / "events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf8")

        def snapshot():
            return {p.relative_to(directory): p.read_bytes() for p in directory.rglob("*") if p.is_file()}

        body = {"text": "已交付旧请求"}
        receipt_id = "old-http-receipt-123"
        old_receipt = {"request_id": receipt_id, "session": directory.name, "ok": True}
        fresh, _ = operations.claim(self.data, receipt_id, route + "/say", body)
        self.assertTrue(fresh)
        operations.finish(self.data, receipt_id, 200, old_receipt)
        # Read once to let the history endpoint create its normal read index.
        self.assertEqual(self.api(route + "/events")["events"][0]["text"], checkpoint["final"])
        before = snapshot()
        before_dirs = {item.name for item in runs.iterdir()}
        self.assertEqual(self.request(route + "/say", body, authenticated=False, request_id=receipt_id)[0], 401)

        fmt = runs / "workbench" / "data-format.json"
        original = fmt.read_bytes() if fmt.exists() else None
        atomic_json(fmt, {"schemaVersion": 99, "minWriter": 99})
        try:
            for request_id in (receipt_id, "new-version-guard-123"):
                status, response = self.request(route + "/say", body, request_id=request_id)
                self.assertEqual((status, response.get("code")), (409, "data_version"))
        finally:
            if original is None:
                fmt.unlink()
            else:
                fmt.write_bytes(original)

        self.assertEqual(self.request(route + "/say", body, request_id=receipt_id), (200, old_receipt))
        self.assertEqual(self.request(route + "/say", {"text": "别的正文"}, request_id=receipt_id)[0], 409)
        requests = [("/api/sessions", {"task": "不再启动"}),
                    (route + "/say", body), (route + "/interrupt", {"text": "不再插话"}),
                    (route + "/pin", {"pinned": True}), (route + "/rename", {"title": "不改标题"}),
                    (route + "/delete", {"confirm": True})]
        for index, (target, payload) in enumerate(requests):
            with self.subTest(route=target):
                ident = "new-legacy-write-" + str(index)
                status, response = self.request(target, payload, request_id=ident)
                self.assertEqual((status, response.get("code")), (410, "legacy_session_write_retired"))
                self.assertEqual(self.request(target, payload, request_id=ident), (410, response))
                self.assertEqual(self.api("/api/operations/" + ident)["operation"]["response"], response)

        self.assertEqual(self.request(route + "/nested/say", body)[0], 404)
        self.assertEqual(snapshot(), before)
        self.assertEqual({item.name for item in runs.iterdir()}, before_dirs)
        self.assertIn(directory.name, {row["id"] for row in self.api("/api/sessions")["sessions"]})
        self.assertEqual(self.api(route + "/events")["events"][0]["text"], checkpoint["final"])
        self.assertEqual(self.api(route + "/runtime")["id"], directory.name)
        self.assertFalse(self.model_calls or self.model_errors)

        atomic_json(directory / "pending-after.claimed.json", {"kind": "say", "request": {"text": "旧待核对"}})
        self.assertTrue(self.api(route + "/pending/resolve", {"confirm": True})["reconciled"])
        self.assertTrue((directory / "pending-after.result.json").is_file())
        self.assertTrue(self.api(route + "/stop", {})["ok"])
        self.assertFalse(self.model_calls or self.model_errors)

    def test_default_l0_leaves_legacy_preferences_and_starts_a_new_context(self):
        from loop.filelock import atomic_json

        def verify_native(messages):
            wire = json.dumps(messages, ensure_ascii=False)
            self.assertIn('本次只处理新的请求', wire)
            self.assertNotIn('LEGACY_ONLY_CONTENT', wire)
            return {'content': '已由原生 L0 处理'}

        for crew in ('l1', 'l2', 'l4'):
            with self.subTest(crew=crew):
                base, directory = self.conversation()
                next_config = self.api(base + '/execution')['next']
                prior = self.api(base + '/execution', dict(expectedRevision=next_config['revision'],
                    maxTurns=12, contextLimit=131072, modelCalls=0))['next']
                old_run = 'a' * 32
                atomic_json(directory / 'execution-runs' / (old_run + '.json'),
                    dict(runId=old_run, config=dict(prior, crew=crew)))
                atomic_json(directory / 'session.json', dict(run_id=old_run, status='needs_human',
                    task='LEGACY_ONLY_CONTENT', waitQuestion='LEGACY_ONLY_CONTENT', contract='LEGACY_ONLY_CONTENT',
                    msgs=[] if crew == 'l4' else [{'role': 'user', 'content': 'LEGACY_ONLY_CONTENT'}],
                    taskInput=dict(id='old-task', revision=1), roleWait=dict(role='reviewer')))
                atomic_json(directory / 'memo.json', {'round_plan': 'LEGACY_ONLY_CONTENT'})
                self.steps.append(('executor', verify_native))

                self.api(base + '/send', dict(text='本次只处理新的请求', expectedExecutionRevision=prior['revision']))
                finished = self.settled(directory, old_run)
                self.assertEqual(finished['status'], 'success', self.model_errors)
                self.assertEqual(finished['taskInput']['kind'], 'new')
                self.assertNotEqual(finished['taskInput']['id'], 'old-task')
                self.assertFalse(finished.get('roleWait'))
                self.assertFalse((directory / 'role-runs').exists())
                self.assertEqual(json.loads((directory / 'memo.json').read_text('utf8')), {'round_plan': 'LEGACY_ONLY_CONTENT'})
                view = self.api(base + '/execution')
                self.assertEqual(view['next'], prior)
                self.assertEqual(view['current']['config']['crew'], 'l0')
                self.assertEqual(view['current']['config']['contextLimit'], 131072)
                self.assertFalse(self.steps)
                self.assertFalse(self.model_errors)
        self.assertEqual(self.model_calls, ['executor'] * 3)

    def test_confirmed_delegation_wait_and_recovery_stay_in_native_l0(self):
        base, directory = self.conversation()
        jobs = base + "/delegations"
        draft = self.api(jobs, {"spec": {"goal": "只保存应用内成果", "boundaries": "无外部动作",
            "maxRounds": 3, "modelCalls": 24, "criteria": [
                {"id": "report", "text": "成果包含标记", "kind": "artifact_contains", "contains": "owned-marker"}
            ]}})
        job = jobs + "/" + draft["id"]
        locked = self.api(job + "/lock", {"confirm": True, "expectedRevision": draft["revision"],
                                         "version": draft["pendingVersion"], "acknowledgeWeakChecks": True})
        self.assertEqual(locked["executionMode"], "native_l0")

        def begin(messages):
            wire = "\n".join(m["content"] for m in messages if m["role"] == "user" and isinstance(m["content"], str))
            self.assertIn("只保存应用内成果", wire)
            self.assertIn("无外部动作", wire)
            self.assertIn("owned-marker", wire)
            return self.tool("use_tool_group", {"group": "artifacts"}, "open-artifacts")

        def proof(messages):
            receipt = json.loads(next(m["content"] for m in reversed(messages) if m["role"] == "tool"))
            self.assertTrue(receipt["ok"], receipt)
            return self.tool("record_delegation_progress", {
                "job_id": draft["id"], "criterion_id": "report", "disposition": "claimed_done",
                "note": "fixture controller note",
                "proof": {"artifactId": receipt["id"], "versionId": receipt["version"]["id"]},
            }, "proof")

        self.steps.extend([("executor", begin), ("executor", self.publish()),
                           ("executor", proof), ("executor", self.ask())])
        self.api(job + "/start", {"confirm": True})
        waiting = self.verify_wait(directory, "executor")
        stopped = self.wait(lambda: (result := self.api(job))["state"] != "running" and result)
        self.assertEqual(stopped["state"], "paused", stopped["reason"])
        self.assertEqual(stopped["rounds"][0]["allocatedCalls"], 24)
        self.assertEqual(stopped["rounds"][0]["chargedCalls"], 4)
        artifacts = self.api(base + "/artifacts")["artifacts"]
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(self.request(job + "/start", {"confirm": True})[1]["code"], "answer_required")
        self.assertEqual(self.request(job + "/start", {"confirm": True, "answer": "同意",
                                                       "answerRunId": "old"})[1]["code"], "stale_answer")
        def finish(messages):
            wire = "\n".join(m["content"] for m in messages if m["role"] == "user" and isinstance(m["content"], str))
            self.assertIn('"userAnswer": "同意"', wire)
            return {"content": "已按回答完成并保存成果"}

        self.steps.append(("executor", finish))
        self.api(job + "/start", {"confirm": True, "answer": "同意", "answerRunId": waiting})
        finished = self.settled(directory, waiting)["run_id"]
        complete = self.wait(lambda: (result := self.api(job))["state"] == "completed" and result)
        self.assertIsNone(complete.get("decision"))
        self.assertEqual(self.model_calls, ["executor"] * 5)
        self.assertFalse(self.model_errors)
        self.assertFalse(self.steps)
        self.assertNotEqual(finished, waiting)
        for run in (waiting, finished):
            snapshot = json.loads((directory / "execution-runs" / f"{run}.json").read_text(encoding="utf8"))
            self.assertEqual(snapshot["entry"], "native_l0")
            self.assertEqual(snapshot["config"]["crew"], "l0")
            self.assertEqual(snapshot["config"]["delegationId"], draft["id"])
            self.assertEqual(snapshot["delegationVersion"], draft["pendingVersion"])

        with closing(sqlite3.connect(self.data / "runs" / "workbench" / "security" / "approvals.sqlite3")) as db:
            rows = [json.loads(db.execute("SELECT data FROM runs WHERE id=?", (run,)).fetchone()[0])
                    for run in (waiting, finished)]
        self.assertEqual([row["userRequests"] for row in rows], [[], ["同意"]])
        self.assertEqual([row["delegationAuthority"]["version"] for row in rows],
                         [draft["pendingVersion"]] * 2)

        # Inject the controller's durable "needs reconciliation" state after a
        # completed round, then exercise the original-run recovery endpoint.
        from loop.filelock import atomic_json
        saved = self.data / "runs" / "jobs" / draft["id"] / "delegation.json"
        record = json.loads(saved.read_text(encoding="utf8"))
        record.update(state="unknown", reconcileRunId=finished)
        atomic_json(saved, record)
        reconciled = self.api(job + "/reconcile", {"runId": finished,
                                                   "expectedRevision": record["revision"]})
        self.assertEqual(reconciled["state"], "completed")
        self.assertEqual([r["runId"] for r in reconciled["rounds"]], [waiting, finished])
        self.assertEqual([r["chargedCalls"] for r in reconciled["rounds"]], [4, 1])
        self.assertEqual(len(self.model_calls), 5)
        self.assertEqual(self.api(base + "/artifacts")["artifacts"], artifacts)


if __name__ == "__main__":
    unittest.main()
