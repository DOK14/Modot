import os
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from loop import subtasks as S, workbench as W, execution_policy as E
from loop.tools import set_call, reset_call
from tools.test_conversations import ConversationFixture


class SubtaskTests(ConversationFixture, unittest.TestCase):
    def test_public_overview_keeps_only_prose_and_distinct_terminal_states(self):
        _, parent = self.call("POST")
        _, child = self.call("POST")
        ident, owner = "a" * 32, parent["id"]
        row = dict(id=ident, parentId=owner, parentRunId="parent-run", childId=child["id"],
                   childRunId="child-run", projectId=None, derivedProjectId=None, resources=[],
                   state="completed", goal="核对运费规则", reason="internal diagnostic",
                   result=dict(runId="child-run", final="已修改 shipping.py。核对了地区计算顺序。"))
        S.save(row)
        W.change_registry(lambda registry: registry["threads"][child["id"]].update(
            subtaskOf=dict(parentId=owner, taskId=ident, runId="parent-run")))
        url = f"/{owner}/subtasks/overview"
        code, page = self.call("GET", url)
        self.assertEqual(code, 200, page)
        self.assertEqual(page["tasks"][0]["summary"], "已修改 shipping.py。核对了地区计算顺序。")
        self.assertEqual(set(page["tasks"][0]), {"id", "nickname", "runId", "title", "state", "summary", "created"})
        row.update(state="failed", result=dict(runId="child-run", status="paused", final="print(42)"))
        S.save(row)
        item = self.call("GET", url)[1]["tasks"][0]
        self.assertEqual((item["state"], item["summary"]), ("paused", ""))

    def test_cancel_during_startup_with_an_unspent_child_ledger(self):
        _, parent = self.call("POST")
        directory = self.sv._resolve_sid(parent["id"])
        run = W.RT.register(directory, os.getpid())["run_id"]
        budget = directory / "execution-runs" / (run + ".json")
        W.atomic_json(budget, dict(runId=run, config=E.defaults(), usedCalls=1, byRole={}))
        token = set_call(dict(sessionId=parent["id"], runId=run,
                              actionId="a" * 32, tool="create_subtask"))
        try:
            task = S.create(parent["id"], dict(request_key="startup", goal="report",
                            resource_ids=[], model_calls=3, kind="report"), self.sv, schedule=False)
        finally:
            reset_call(token)
        ready = threading.Event()
        self.sv.PROCS = {}

        def start(child, *args, **kwargs):
            process = subprocess.Popen([sys.executable, "-c",
                "import pathlib,sys,time\n"
                "p=pathlib.Path(sys.argv[1]); deadline=time.monotonic()+15\n"
                "while not p.exists() and time.monotonic()<deadline: time.sleep(.02)\n"
                "sys.exit(1)", str(child / "control.json")],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.sv.PROCS[child.name] = process
            child_run = W.RT.register(child, process.pid)["run_id"]
            W.atomic_json(child / "execution-runs" / (child_run + ".json"),
                          dict(runId=child_run, usedCalls=0))
            ready.set()
            return 200, {}

        self.sv._continue = start
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(S._worker, parent["id"], task["id"], self.sv)
            self.assertTrue(ready.wait(10))
            S.cancel(parent["id"], task["id"], self.sv)
            worker.result(timeout=20)

        self.assertEqual(self.sv.PROCS[task["childId"]].poll(), 1)
        result = S.load(parent["id"], task["id"])
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(result["result"]["status"], "startup_cancelled")
        session = SimpleNamespace(dir=directory, run_id=run, emit=Mock())
        self.assertFalse(S.join(session)["unknown"])
        ledger = W.read(budget)
        self.assertEqual(ledger["usedCalls"], 1)
        self.assertEqual(ledger["allocations"][task["id"]],
                         dict(limit=3, used=0, terminal=True))

    @unittest.skipUnless(os.name == "nt", "Windows sharing violation")
    def test_join_retries_one_transient_task_record_read(self):
        _, parent = self.call("POST")
        directory = self.sv._resolve_sid(parent["id"])
        task_id = "a" * 32
        task = dict(id=task_id, parentId=parent["id"], parentRunId="run",
                    childId="child", childRunId="child-run", goal="report",
                    state="completed", reason="success", result={"final": "done"})
        S.save(task)
        record = S.directory(parent["id"]) / (task_id + ".json")
        real_read = Path.read_text
        blocked = False

        def read(path, *args, **kwargs):
            nonlocal blocked
            if path == record and not blocked:
                blocked = True
                raise PermissionError(13, "fixture: transient Windows sharing violation")
            return real_read(path, *args, **kwargs)

        session = SimpleNamespace(dir=directory, run_id="run", emit=Mock())
        with patch.object(Path, "read_text", read):
            joined = S.join(session)
        self.assertTrue(blocked)
        self.assertFalse(joined["unknown"])
        self.assertEqual(joined["tasks"][0]["result"]["final"], "done")
        session.emit.assert_called_once()

    def test_child_cannot_expand_scope_or_spend_an_independent_budget(self):
        _, parent = self.call("POST")
        d = self.sv._resolve_sid(parent["id"])
        run = W.RT.register(d, os.getpid())["run_id"]
        W.atomic_json(
            d / "execution-runs" / (run + ".json"),
            dict(runId=run, config=E.defaults(), usedCalls=1, byRole={}),
        )
        token = set_call(
            dict(
                sessionId=parent["id"],
                runId=run,
                actionId="a" * 32,
                tool="create_subtask",
            )
        )
        self.addCleanup(reset_call, token)
        task = S.create(
            parent["id"],
            dict(
                request_key="report",
                goal="summarize only",
                resource_ids=[],
                model_calls=3,
                kind="report",
            ),
            self.sv,
            schedule=False,
        )
        self.assertEqual(task["budget"]["sourceRunId"], run)
        child = task["childId"]
        self.assertEqual(W.registry()["threads"][child]["resourceIds"], [])
        self.assertEqual(
            S.create(
                parent["id"],
                dict(
                    request_key="report",
                    goal="summarize only",
                    resource_ids=[],
                    model_calls=3,
                    kind="report",
                ),
                self.sv,
                schedule=False,
            )["id"],
            task["id"],
        )
        with self.assertRaises(W.Problem):
            E.for_send(child, {})
        S.cancel(parent["id"], task["id"], self.sv)
        self.assertEqual(S.load(parent["id"], task["id"])["state"], "cancelled")

    def test_queued_task_rechecks_revoked_parent_scope_before_start(self):
        _, parent = self.call("POST")
        _, project = W.handle("POST", "/api/v2/projects", {}, dict(name="P"), self.sv)
        docs = self.root / "docs"
        docs.mkdir()
        (docs / "input.txt").write_text("source", encoding="utf8")
        _, resource = W.handle(
            "POST",
            "/api/v2/projects/" + project["id"] + "/resources",
            {},
            dict(path=str(docs), kind="documents"),
            self.sv,
        )

        def grant(data):
            data["projects"][project["id"]]["resources"][resource["id"]][
                "permission"
            ] = "read"
            data["threads"][parent["id"]].update(
                projectId=project["id"], resourceIds=[resource["id"]]
            )

        W.change_registry(grant)
        from loop import projects

        projects.snapshot(parent["id"])
        d = self.sv._resolve_sid(parent["id"])
        run = W.RT.register(d, os.getpid())["run_id"]
        W.atomic_json(
            d / "execution-runs" / (run + ".json"),
            dict(runId=run, config=E.defaults(), usedCalls=1, byRole={}),
        )
        token = set_call(
            dict(
                sessionId=parent["id"],
                runId=run,
                actionId="a" * 32,
                tool="create_subtask",
            )
        )
        self.addCleanup(reset_call, token)
        task = S.create(
            parent["id"],
            dict(
                request_key="report",
                goal="summarize only",
                resource_ids=[resource["id"]],
                model_calls=3,
                kind="report",
            ),
            self.sv,
            schedule=False,
        )
        W.change_registry(
            lambda data: data["projects"][project["id"]]["resources"][
                resource["id"]
            ].update(permission="none")
        )
        S._worker(parent["id"], task["id"], self.sv)
        self.assertEqual(S.load(parent["id"], task["id"])["state"], "blocked")
        self.assertNotIn("derivedProjectId", S.load(parent["id"], task["id"]))

    def test_project_commands_do_not_inherit_user_credentials_or_python_environment(
        self,
    ):
        from unittest.mock import patch

        with patch.dict(
            os.environ,
            dict(
                HARNESS_API_KEY="secret",
                SSH_AUTH_SOCK="socket",
                VIRTUAL_ENV="other",
                PYTHONPATH="other",
                RANDOM_PRIVATE_VALUE="private",
            ),
        ):
            env = S.command_environment("a" * 32)
        for name in (
            "HARNESS_API_KEY",
            "SSH_AUTH_SOCK",
            "VIRTUAL_ENV",
            "PYTHONPATH",
            "RANDOM_PRIVATE_VALUE",
        ):
            self.assertNotIn(name, env)
        self.assertTrue(env["HOME"].startswith(str(self.root)))

    def test_lost_parent_owner_blocks_dequeue_and_releases_unstarted_reservation(self):
        _, parent = self.call("POST")
        d = self.sv._resolve_sid(parent["id"])
        run = W.RT.register(d, os.getpid())["run_id"]
        budget = d / "execution-runs" / (run + ".json")
        W.atomic_json(
            budget, dict(runId=run, config=E.defaults(), usedCalls=1, byRole={})
        )
        token = set_call(
            dict(
                sessionId=parent["id"],
                runId=run,
                actionId="a" * 32,
                tool="create_subtask",
            )
        )
        self.addCleanup(reset_call, token)
        task = S.create(
            parent["id"],
            dict(
                request_key="owner",
                goal="only while parent lives",
                resource_ids=[],
                model_calls=3,
                kind="report",
            ),
            self.sv,
            schedule=False,
        )
        W.atomic_json(
            d / "runtime.json",
            dict(
                run_id="b" * 32,
                pid=os.getpid(),
                identity=W.RT.identity(os.getpid()),
                state="running",
            ),
        )
        S._worker(parent["id"], task["id"], self.sv)
        self.assertEqual(S.load(parent["id"], task["id"])["state"], "cancelled")
        self.assertTrue(W.read(budget)["allocations"][task["id"]]["terminal"])

    def test_oversized_record_keeps_readable_previous_version(self):
        _, parent = self.call("POST")
        row = dict(id="a" * 32, parentId=parent["id"], state="queued")
        S.save(row)
        row["manifest"] = "界" * 200000
        with self.assertRaises(W.Problem):
            S.save(row)
        self.assertNotIn("manifest", S.load(parent["id"], row["id"]))

    def test_cancel_while_waiting_for_artifact_lock_cannot_publish(self):
        import threading
        import time
        from pathlib import Path
        from loop import artifacts
        from loop.filelock import FileLock

        _, parent = self.call("POST")
        d = self.sv._resolve_sid(parent["id"])
        run = W.RT.register(d, os.getpid())["run_id"]
        W.atomic_json(
            d / "execution-runs" / (run + ".json"),
            dict(runId=run, config=E.defaults(), usedCalls=1, byRole={}),
        )
        source = dict(
            sessionId=parent["id"], runId=run, actionId="a" * 32, tool="create_subtask"
        )
        token = set_call(source)
        try:
            task = S.create(
                parent["id"],
                dict(
                    request_key="publish",
                    goal="report",
                    resource_ids=[],
                    model_calls=3,
                    kind="report",
                ),
                self.sv,
                schedule=False,
            )
        finally:
            reset_call(token)
        task.update(state="running")
        S.save(task)
        child = task["childId"]
        root = Path(W.workspace(W.registry()["threads"][child]["workspaceId"])["path"])
        results, entered = [], threading.Event()

        def publish():
            t = set_call(dict(source, sessionId=child, tool="publish_artifact"))
            try:
                entered.set()
                results.append(
                    artifacts.tool_publish(
                        root, dict(title="must not appear", text="cancelled")
                    )
                )
            finally:
                reset_call(t)

        with FileLock(W.home() / ("artifact-" + child + ".lock")):
            worker = threading.Thread(target=publish)
            worker.start()
            self.assertTrue(entered.wait(2))
            time.sleep(0.1)
            S.cancel(parent["id"], task["id"], self.sv)
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertFalse(results[0]["ok"])
        self.assertEqual(W.registry()["threads"][child].get("artifacts", {}), {})
