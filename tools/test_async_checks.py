"""Check sessions cross the same tool seam as native L0; no provider network."""
import json
import os
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from tools.test_conversations import ConversationFixture
from tools import test_agent_code as fixtures
from loop import code_service as C, workbench as W, check_sessions as S
from loop.executor_core import ExecutorCore
from loop.filelock import atomic_json
from loop.tools import set_call, reset_call, default_registry


class AsyncCheckToolTests(ConversationFixture,unittest.TestCase):
    setup_code=fixtures.AgentCodeTests.setup_code
    grant=fixtures.AgentCodeTests.grant

    def setUp(self):
        super().setUp(defer_temp_cleanup=True)
        self._check_home = str(W.home().resolve())
        self.addCleanup(self._cleanup_check_fixture)
        self.code=self.setup_code()
        W.safe_git(self.ws,['switch','-c','agent/async-check'])
        self.session.task_input=dict(id='contracts-task',revision=1)
        self.core=ExecutorCore(self.session,self.execution_root)
        self.reg=default_registry(self.execution_root);self.core.install(self.reg)
        self.context=dict(sessionId=self.t['id'],runId='a'*32,actionId=uuid.uuid4().hex,
            tool='run_project_check',role='executor',nativeExecutor=True,
            logicalTaskId='contracts-task',demandRevision=1)
        token=set_call(self.context);self.addCleanup(reset_call,token)

    def _wait_for_background_checks(self):
        deadline = time.monotonic() + 10
        while True:
            # A check can answer queries before its publisher closes SQLite.
            with S._lock:
                pending = [operation for home, operation in S._jobs if home == self._check_home]
            if not pending:
                return
            if time.monotonic() >= deadline:
                self.fail(f"后台检查尚未退出，保留测试目录 {self.root}（{', '.join(pending)}）")
            time.sleep(.01)

    def _cleanup_check_fixture(self):
        # unittest unwinds cleanups in reverse order. Keep data_root bound
        # until our publishers have finished and the temporary files are gone.
        self._wait_for_background_checks()
        self.temp.cleanup()

    def test_long_native_check_delegates_to_host_before_next_model_call(self):
        token = set_call(dict(sessionId=self.t['id'],runId='a'*32,actionId='b'*32,
            tool='run_project_check',role='executor',nativeExecutor=True,
            logicalTaskId='contracts-task',demandRevision=1))
        self.addCleanup(reset_call,token)
        with patch.dict('os.environ',HARNESS_AGENT_URL='http://127.0.0.1/fixture'), \
                patch('loop.agent_gateway.call',return_value=dict(ok=True,
                    processId='process',execution=dict(state='running',exitCode=None))) as host:
            out=C.adapter(self.execution_root,'check')(resource_id=self.r['id'],
                script='import time; time.sleep(5)',yield_time_ms=0)
        self.assertEqual(out.get('execution',{}).get('state'),'running',out)
        host.assert_called_once()
        self.assertEqual(host.call_args.args[0],'check-start')

    def test_workroom_environment_uses_host_and_requires_current_task_and_grant(self):
        import os
        from loop import agent_gateway
        from loop.tools import current_call

        run_id = W.RT.register(self.session.dir, os.getpid())['run_id']
        self.session.save(taskInput=self.session.task_input)
        context = dict(self.context, runId=run_id, tool='review_test_environment')
        token = set_call(context)
        self.addCleanup(reset_call, token)
        rid, env_id = self.r['id'], 'a' * 32
        reply = dict(ok=True, released=env_id)

        def dispatch(operation, **args):
            return agent_gateway.dispatch(self.t['id'],
                dict(operation=operation, context=current_call(), args=args), server=self.sv)

        with patch.dict('os.environ', HARNESS_AGENT_URL='http://127.0.0.1/fixture'), \
                patch.object(agent_gateway, '_request', side_effect=dispatch) as host, \
                patch('loop.verification_workspace.environments', return_value=reply) as leases:
            tool = self.reg.get('review_test_environment')
            self.assertEqual(tool(dict(resource_id=rid, operation='release', environment_id=env_id)), reply)
            host.assert_called_once_with('check-environments', resource_id=rid, environment_id=env_id, remove=True)
            scope, actual_id = leases.call_args.args
            self.assertEqual(scope[:3], (self.t['id'], 'task:contracts-task', str(self.code)))
            self.assertEqual(actual_id, env_id)
            self.assertEqual(leases.call_args.kwargs, dict(remove=True))

            payload = dict(operation='check-environments', args=dict(resource_id=rid, environment_id=env_id, remove=True))
            for override, code in (
                (dict(runId='earlier-run'), 'wrong_run'),
                (dict(logicalTaskId='earlier-task'), 'wrong_task'),
            ):
                with self.subTest(code=code), self.assertRaises(W.Problem) as error:
                    agent_gateway.dispatch(self.t['id'], dict(payload, context=dict(context, **override)), server=self.sv)
                self.assertEqual(error.exception.code, code)

            status, grant = self.grant(permission='read', write=True, execute=False, confirm=True)
            self.assertEqual(status, 200, grant)
            self.assertFalse(grant['execute'])
            with self.assertRaises(W.Problem) as revoked:
                agent_gateway.dispatch(self.t['id'], dict(payload, context=context), server=self.sv)
            self.assertEqual(revoked.exception.code, 'resource_denied')
            leases.assert_called_once()

    def launcher(self, *, exit_code=0, text='1 passed\n', immediate=False):
        release=threading.Event()
        if immediate:release.set()
        launches=[];workers=[]
        def launch(ws,argv,*,source,operation_id,check,**kwargs):
            check()
            pid=uuid.uuid4().hex
            row=dict(id=pid,workspaceId=ws['id'],conversationId=source['sessionId'],
                source=source,operationId=operation_id,state='running',exitCode=None,
                revision=W.current_revision(ws),argv=argv,started=time.time())
            atomic_json(W.record_path(pid),row)
            W._processes[pid]=object()
            launches.append(row)
            def finish():
                release.wait(10)
                if row['state']=='running':
                    W.append_output(pid,text)
                    row.update(state='completed' if exit_code==0 else 'failed',exitCode=exit_code,finished=time.time())
                    atomic_json(W.record_path(pid),row)
                W._processes.pop(pid,None)
            worker=threading.Thread(target=finish);worker.start();workers.append(worker)
            return dict(row)
        def stop(pid):
            row=next(r for r in launches if r['id']==pid)
            row.update(state='interrupted',exitCode=130,finished=time.time())
            atomic_json(W.record_path(pid),row);release.set()
            return dict(ok=True,state='stopping')
        for target,value in [('loop.workbench.launch',launch),('loop.workbench.stop_process',stop),
                             ('loop.code_service.check_environment',lambda:'fixture-env')]:
            p=patch(target,value);p.start();self.addCleanup(p.stop)
        def cleanup():
            release.set()
            for worker in workers:worker.join(5)
            self._wait_for_background_checks()
        self.addCleanup(cleanup)
        return release,launches

    def start(self,**args):
        values=dict(resource_id=self.r['id'],script='assert True',yield_time_ms=0)
        values.update(args)
        started = S.start(self.execution_root, self.context, values, self.session.dir)
        if 'yield_time_ms' not in args and (started.get('execution') or {}).get('state') == 'starting':
            # Tests about launched processes synchronize on the fixture's launch;
            # an explicit caller wait tests the real startup contract directly.
            with S._lock:
                job = S._jobs.get(S._key(started['operationId']))
            if job:
                self.assertTrue(job.ready.wait(5), started)
            return S.start(self.execution_root, self.context, values, self.session.dir)
        return started

    def query(self,value,**args):
        return S.query(self.execution_root,self.context,dict(resource_id=self.r['id'],
            process_id=value['processId'],**args))

    def _auto_checkout(self):
        from loop import managed_checkouts

        trees = patch.object(managed_checkouts, 'checkout_root', return_value=self.root / 'trees')
        trees.start()
        self.addCleanup(trees.stop)
        managed_checkouts.manage(self.execution_root, 'auto', resource_id=self.r['id'])

    def test_first_isolated_check_uses_the_checkout_that_was_read(self):
        from loop import projects

        self._auto_checkout()
        (self.code / 'calc.py').write_text('local edits', encoding='utf8')
        (self.code / 'new.txt').write_text('new file', encoding='utf8')
        seen = projects.tool_read(self.execution_root, self.r['id'], 'calc.py')
        _, launches = self.launcher(immediate=True)
        started = self.start()
        self._wait_for_background_checks()
        checked = Path(W.workspace(launches[0]['workspaceId'])['path'])
        self.assertEqual(checked, self.code)
        self.assertEqual((checked / 'calc.py').read_text(encoding='utf8'), seen['text'])
        self.assertEqual((checked / 'new.txt').read_text(encoding='utf8'), 'new file')
        self.assertEqual(self.query(started)['execution']['state'], 'completed')
        self.assertFalse(projects.conversation(self.t['id']).get('codeWorktrees'))

    def _allocate_before_check(self):
        # 先按首次写入路径分树。模型仍可用本轮开头收到的原编号发起检查。
        from loop import managed_checkouts

        self._auto_checkout()
        thread, resource, _, _ = C.context_resource(self.execution_root, self.r['id'], 'write')
        assigned = managed_checkouts.ensure_for_action(thread, resource)
        self.assertNotEqual(assigned, self.r['id'])

    def test_auto_check_uses_both_start_and_assigned_ids_after_switch(self):
        from loop import managed_checkouts

        self._allocate_before_check()
        release, launches = self.launcher()
        started = self.start()
        oid, pid = started['operationId'], started['processId']
        assigned = C.operation(self.t['id'], oid)['resourceId']
        self.assertNotEqual(assigned, self.r['id'])
        self.assertEqual(self.query(started)['processId'], pid)
        second = managed_checkouts.manage(self.execution_root, 'create', resource_id=self.r['id'], name='B')
        for stop in (False, True):
            with self.assertRaises(W.Problem) as denied:
                S.query(self.execution_root, self.context,
                        dict(operation_id=oid, resource_id=second['current']), stop=stop)
            self.assertEqual(denied.exception.code, 'wrong_source')
        for state in ('running', 'completed'):
            for rid in (self.r['id'], assigned):
                for target in (dict(process_id=pid), dict(operation_id=oid)):
                    value = S.query(self.execution_root, self.context, dict(target, resource_id=rid))
                    self.assertEqual(value['execution']['state'], state, value)
                    self.assertEqual(value['execution']['processId'], pid, value)
            if state == 'running':
                release.set()
                self._wait_for_background_checks()
        self.assertEqual(len(launches), 1)

    def test_explicit_checkout_check_does_not_accept_the_parent_id(self):
        from loop import managed_checkouts

        self._auto_checkout()
        checkout = managed_checkouts.manage(self.execution_root, 'create', resource_id=self.r['id'], name='A')
        _, launches = self.launcher()
        started = self.start(resource_id=checkout['current'])
        for stop in (False, True):
            with self.assertRaises(W.Problem) as denied:
                S.query(self.execution_root, self.context,
                        dict(resource_id=self.r['id'], operation_id=started['operationId']), stop=stop)
            self.assertEqual(denied.exception.code, 'wrong_source')
        stopped = S.query(self.execution_root, self.context,
                          dict(resource_id=checkout['current'], process_id=started['processId']), stop=True)
        self.assertEqual(stopped['processId'], launches[0]['id'])

    def test_auto_check_accepts_assigned_id_while_preparing_and_stops(self):
        self._stop_preparing_auto_check(C, '_locked_preflight')

    def test_auto_check_accepts_assigned_id_before_workspace_registration(self):
        self._stop_preparing_auto_check(S.Job, 'bind_checkout')

    def _stop_preparing_auto_check(self, module, name):
        from loop import projects

        self._allocate_before_check()
        _, launches = self.launcher()
        entered, resume = threading.Event(), threading.Event()
        stage = getattr(module, name)

        def paused(*args, **kwargs):
            entered.set()
            resume.wait(10)
            return stage(*args, **kwargs)

        with patch.object(module, name, paused):
            try:
                pending = self.start(yield_time_ms=0)
                self.assertTrue(entered.wait(5), pending)
                assigned = projects.active_code_id(projects.conversation(self.t['id']), self.r['id'])
                self.assertNotEqual(assigned, self.r['id'])
                for rid in (self.r['id'], assigned):
                    args = dict(operation_id=pending['operationId'], resource_id=rid)
                    self.assertTrue(S.task_owns_check('check-output', self.context, args))
                    value = S.query(self.execution_root, self.context, args)
                    self.assertEqual(value['execution']['state'], 'starting', value)
                stopped = S.query(self.execution_root, self.context, args, stop=True)
                self.assertEqual(stopped['state'], 'stopping')
            finally:
                resume.set()
            self._wait_for_background_checks()
        self.assertEqual(launches, [])
        for rid in (self.r['id'], assigned):
            cancelled = S.query(self.execution_root, self.context, dict(args, resource_id=rid))
            self.assertEqual(cancelled['execution']['state'], 'cancelled', cancelled)

    def _switch_during_check(self):
        from loop import managed_checkouts

        release, launches = self.launcher(text='only the original checkout\n')
        pending = self.start()
        self.assertEqual(pending['execution']['state'], 'running', pending)
        with patch.object(managed_checkouts, 'checkout_root', return_value=self.root / 'trees'):
            second = managed_checkouts.manage(self.execution_root, 'create', resource_id=self.r['id'], name='B')
        original = dict(resource_id=self.r['id'], operation_id=pending['operationId'])
        return release, launches, pending, original, second['current']

    def test_switch_keeps_the_running_check_and_its_durable_output(self):
        release, launches, pending, original, second = self._switch_during_check()
        current = S.query(self.execution_root, self.context, dict(original, wait_ms=500, after=0))
        self.assertEqual(current['execution']['state'], 'running', current)
        self.assertEqual(current['processId'], pending['processId'])
        with self.assertRaises(W.Problem) as denied:
            S.query(self.execution_root, self.context, dict(original, resource_id=second))
        self.assertEqual(denied.exception.code, 'wrong_source')
        refused = S.start(self.execution_root, dict(self.context, actionId=uuid.uuid4().hex),
                          dict(resource_id=self.r['id'], script='assert True'), self.session.dir)
        self.assertEqual(refused.get('code'), 'resource_denied', refused)
        self.assertEqual(len(launches), 1)
        release.set()
        self._wait_for_background_checks()
        finished = self.query(pending)
        self.assertEqual(finished['execution']['state'], 'completed', finished)
        self.assertEqual(finished['execution']['processId'], pending['processId'])
        self.assertIn('only the original checkout', finished['text'])

    def test_switch_keeps_the_original_stop_target(self):
        _, _, pending, original, second = self._switch_during_check()
        with self.assertRaises(W.Problem):
            S.query(self.execution_root, self.context, dict(original, resource_id=second), stop=True)
        stopped = S.query(self.execution_root, self.context, original, stop=True)
        self.assertEqual(stopped['processId'], pending['processId'])
        self._wait_for_background_checks()
        self.assertTrue(self.query(pending)['execution']['cancelled'])

    def test_switch_still_stops_a_check_when_the_directory_grant_is_revoked(self):
        _, _, pending, _, _ = self._switch_during_check()
        self.assertEqual(self.grant(permission='none', write=False, execute=False, confirm=True)[0], 200)
        self._wait_for_background_checks()
        operation = C.operation(self.t['id'], pending['operationId'])
        self.assertTrue(operation['result']['execution']['cancelled'], operation)
        with self.assertRaises(W.Problem) as denied:
            self.query(pending)
        self.assertEqual(denied.exception.code, 'resource_denied')

    def test_replay_starts_a_new_check_and_verifies_the_recorded_script(self):
        _, launches = self.launcher(immediate=True)
        args = dict(resource_id=self.r['id'],yield_time_ms=5000)
        def run(**material):
            context = dict(self.context, actionId=uuid.uuid4().hex)
            return S.start(self.execution_root,context,dict(args,**material),self.session.dir)
        first = run(script="print('original source')")
        oid = first['operationId']
        second = run(script_operation_id=oid)
        self.assertTrue(second.get('ok'), second)
        self.assertNotEqual(second['operationId'],oid)
        third = run(script_operation_id=second['operationId'])
        self.assertTrue(third.get('ok'), third)
        self.assertEqual(len(launches),3)
        for receipt in (second, third):
            target = C.operation(self.t['id'],receipt['operationId'])['target']
            self.assertEqual(target['scriptHash'],W.digest(b"print('original source')"))
            self.assertEqual(target['scriptSourceOperationId'],oid)
        self.assertFalse(run(script_operation_id=oid,script='assert False').get('ok'))
        self.assertFalse(run(script_operation_id=self.context['actionId']).get('ok'))
        self.assertEqual(run(script_operation_id=oid,expected_revision='obsolete').get('code'),'revision_conflict')
        with C.database() as db:
            db.execute("UPDATE operations SET data=json_set(data,'$.backgroundArgs.script',?) WHERE id=?",
                       ('print("different source")',oid))
        self.assertEqual(run(script_operation_id=oid).get('code'),'script_unavailable')
        self.grant(permission='read',write=True,execute=False,confirm=True)
        self.assertEqual(run(script_operation_id=oid).get('code'),'resource_denied')
        self.assertEqual(len(launches),3)

    def test_check_output_with_launch_id_in_process_field_follows_only_this_check(self):
        release, launches = self.launcher()
        pending = self.start()
        lookup = dict(resource_id=self.r['id'], process_id=pending['operationId'])
        active = S.query(self.execution_root, self.context, lookup)
        self.assertEqual(active['processId'], pending['processId'])
        self.assertEqual(active['execution']['state'], 'running')
        with self.assertRaises(W.Problem) as denied:
            S.query(self.execution_root, self.context, dict(lookup, resource_id='other'))
        self.assertEqual(denied.exception.code, 'wrong_source')
        with self.assertRaises(W.Problem) as invalid:
            S.query(self.execution_root, self.context, lookup, stop=True)
        self.assertEqual(invalid.exception.code, 'not_found')
        self.assertFalse(release.is_set())
        release.set()
        self._wait_for_background_checks()
        done = S.query(self.execution_root, self.context, lookup)
        self.assertEqual(done['execution']['state'], 'completed')
        self.assertEqual(done['operationId'], pending['operationId'])
        self.assertEqual(len(launches), 1)

    def test_initial_wait_is_bounded_before_the_worker_has_an_operation_or_pid(self):
        release, launches = self.launcher()
        preparing, proceed = threading.Event(), threading.Event()
        invoke = C.invoke

        def slow_prepare(*args, **kwargs):
            preparing.set()
            proceed.wait(5)
            return invoke(*args, **kwargs)

        with patch.object(C, 'invoke', side_effect=slow_prepare), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.start, yield_time_ms=40)
            try:
                self.assertTrue(preparing.wait(2))
                pending = future.result(timeout=1)
                self.assertEqual(pending['execution']['state'], 'starting', pending)
                self.assertNotIn('processId', pending)
                query = dict(resource_id=self.r['id'], operation_id=pending['operationId'])
                self.assertEqual(S.query(self.execution_root, self.context, query)['execution']['state'], 'starting')
                copied = dict(resource_id=self.r['id'], process_id=pending['operationId'])
                self.assertEqual(S.query(self.execution_root, self.context, copied)['execution']['state'], 'starting')
                started = time.monotonic()
                waiting = S.query(self.execution_root, self.context, dict(query, wait_ms=80))
                self.assertEqual(waiting.get('waitReason'), 'wait_timeout', waiting)
                self.assertGreaterEqual(time.monotonic() - started, .07)
                self.assertEqual(waiting['execution']['state'], 'starting')
                self.assertEqual(self.start(yield_time_ms=0)['operationId'], pending['operationId'])
                self.assertEqual(launches, [])
            finally:
                proceed.set()
                release.set()
            finished = S.query(self.execution_root, self.context, dict(query, wait_ms=5000))
            self.assertEqual(finished['verification']['status'], 'passed', finished)
        self.assertEqual(len(launches), 1)

    def test_cancel_preparing_check_by_operation_id_after_revocation(self):
        from loop.filelock import FileLock

        _, launches = self.launcher(immediate=True)
        with FileLock(W.writer_lock_path(self.ws['path'])):
            started = self.start(yield_time_ms=0)
            op_id = started['operationId']
            query = dict(resource_id=self.r['id'], operation_id=op_id)
            self.assertNotIn('processId', started)
            self.assertEqual(C.operation(self.t['id'], op_id)['source']['actionId'],
                             self.context['actionId'])
            with self.assertRaises(W.Problem) as denied:
                S.query(self.execution_root, self.context, dict(query, resource_id='other'), stop=True)
            self.assertEqual(denied.exception.code, 'wrong_source')
            self.grant(permission='read', execute=False, write=False, confirm=True)
            stopped = S.query(self.execution_root, self.context, query, stop=True)
            self.assertEqual(stopped['state'], 'stopping', stopped)
            ended = S.query(self.execution_root, self.context, dict(query, wait_ms=5000))
        self.assertEqual(ended['code'], 'cancelled', ended)
        self.assertEqual(ended['execution'], dict(executed=False, state='cancelled', exitCode=None))
        self.assertEqual(launches, [])

    def test_cancel_after_preparing_checkout_is_recorded_but_before_spawn(self):
        entered, proceed = threading.Event(), threading.Event()

        def pending_launch(_workspace, _argv, **kwargs):
            entered.set()
            self.assertTrue(proceed.wait(5))
            kwargs['check']()
            self.fail('Stopped check reached the spawn boundary')

        with patch.object(W, 'launch', side_effect=pending_launch):
            try:
                started = self.start(yield_time_ms=0)
                self.assertTrue(entered.wait(5))
                op_id = started['operationId']
                self.assertIsNotNone(C.operation(self.t['id'], op_id)['workspaceId'])
                query = dict(resource_id=self.r['id'], operation_id=op_id)
                stopped = S.query(self.execution_root, self.context, query, stop=True)
                self.assertEqual(stopped['state'], 'stopping', stopped)
            finally:
                proceed.set()
            final = S.query(self.execution_root, self.context, dict(query, wait_ms=5000))
        self.assertEqual(final['code'], 'cancelled', final)
        self.assertEqual(final['execution'], dict(executed=False, state='cancelled', exitCode=None))
        self.assertEqual(C.operation(self.t['id'], op_id)['state'], 'cancelled')

    def test_background_retirement_failure_reports_original_error_before_spawn(self):
        entered, proceed = threading.Event(), threading.Event()
        message = "检查环境回收失败，待重试（WinError 32）"

        def fail_retirement(*args, **kwargs):
            entered.set()
            self.assertTrue(proceed.wait(5))
            raise W.Problem("verification_retire_failed", message, 409)

        with patch.object(W, "launch", side_effect=fail_retirement):
            try:
                started = self.start(yield_time_ms=0)
                self.assertTrue(entered.wait(5))
                op_id = started["operationId"]
                self.assertNotIn("processId", started)
            finally:
                proceed.set()
            final = S.query(self.execution_root, self.context, dict(
                resource_id=self.r["id"], operation_id=op_id, wait_ms=5000))

        self.assertEqual(final["operationId"], op_id)
        self.assertEqual(final["code"], "verification_retire_failed")
        self.assertEqual(final["error"], message)
        self.assertEqual(final["execution"], dict(executed=False, state="failed", exitCode=None))
        recorded = C.operation(self.t["id"], op_id)
        self.assertEqual(recorded["state"], "failed")
        self.assertEqual(recorded["result"]["verification"]["status"], "blocked")

    def test_check_cancellation_poll_reads_grants_while_registry_is_locked(self):
        from loop.filelock import FileLock
        from loop.tools import current_stop

        prepared, request_poll, checked, abandon = (threading.Event() for _ in range(4))
        results = []

        def pending_launch(_workspace, _argv, **kwargs):
            prepared.set()
            self.assertTrue(request_poll.wait(5))
            # Advance past the previous authorization poll before taking a sample.
            time.sleep(.30)
            results.append(current_stop()())
            checked.set()
            self.assertTrue(abandon.wait(5))
            kwargs['check']()
            self.fail('A cancelled check crossed the spawn boundary')

        with patch.object(W, 'launch', side_effect=pending_launch):
            start = self.start(yield_time_ms=0)
            query = dict(resource_id=self.r['id'], operation_id=start['operationId'])
            try:
                self.assertTrue(prepared.wait(5))
                with FileLock(W.home() / 'registry.lock'):
                    request_poll.set()
                    self.assertTrue(checked.wait(1.2), 'authorization poll waited for registry writes')
                    self.assertEqual(results, [False])
            finally:
                request_poll.set()
                try:
                    S.query(self.execution_root, self.context, query, stop=True)
                finally:
                    abandon.set()
                result = S.query(self.execution_root, self.context, dict(query, wait_ms=5000))
            self.assertEqual(result['execution'], dict(executed=False, state='cancelled', exitCode=None))
            self.assertEqual(C.operation(self.t['id'], query['operation_id'])['state'], 'cancelled')


    def test_preparation_and_process_wait_share_one_deadline(self):
        release, launches = self.launcher()
        preparing, proceed = threading.Event(), threading.Event()
        launch = W.launch
        wait_for_result = S._wait_for_result
        deadlines = []

        def blocked_launch(*args, **kwargs):
            preparing.set()
            proceed.wait(5)
            return launch(*args, **kwargs)

        def observe_wait(job, context, op, process, args, deadline):
            deadlines.append((process is not None, deadline))
            if process is None:
                proceed.set()
            return wait_for_result(job, context, op, process, args, deadline)

        try:
            with patch.object(W, 'launch', side_effect=blocked_launch), \
                    patch.object(S, '_wait_for_result', side_effect=observe_wait):
                started = self.start(yield_time_ms=0)
                self.assertTrue(preparing.wait(4))
                query = dict(resource_id=self.r['id'], operation_id=started['operationId'])
                waiting = S.query(self.execution_root, self.context, dict(query, wait_ms=1500))
                self.assertEqual(waiting.get('waitReason'), 'wait_timeout', waiting)
                self.assertEqual(waiting['execution']['state'], 'running', waiting)
                self.assertEqual([had_pid for had_pid, _ in deadlines], [False, True])
                self.assertEqual(deadlines[0][1], deadlines[1][1])
        finally:
            proceed.set()
            release.set()
        finished = S.query(self.execution_root, self.context, dict(query, wait_ms=5000))
        self.assertEqual(finished['verification']['status'], 'passed', finished)
        self.assertEqual(len(launches), 1)

    @unittest.skipUnless(os.name == 'nt', 'Windows directory observations')
    def test_distinct_concurrent_checks_share_the_unregistered_operation(self):
        release, launches = self.launcher(immediate=True)
        preparing, proceed = threading.Event(), threading.Event()
        invoke = C.invoke

        def slow_prepare(*args, **kwargs):
            preparing.set()
            proceed.wait(5)
            return invoke(*args, **kwargs)

        arguments = dict(resource_id=self.r['id'], script='assert True', yield_time_ms=0,
                         expected_revision=W.current_revision(self.ws))
        with patch.object(C, 'invoke', side_effect=slow_prepare):
            try:
                original = self.start(**arguments)
                self.assertTrue(preparing.wait(2))
                self.assertEqual(original['execution']['state'], 'starting')
                self.assertNotIn('processId', original)
                with ThreadPoolExecutor(max_workers=4) as pool:
                    concurrent = [
                        pool.submit(S.start, self.execution_root, dict(self.context, actionId=uuid.uuid4().hex),
                                    dict(arguments, yield_time_ms=i * 20, scope_reason='Same check'), self.session.dir)
                        for i in range(4)
                    ]
                    received = [future.result(timeout=2) for future in concurrent]
            finally:
                proceed.set()
                release.set()
            self.assertEqual({value['operationId'] for value in received}, {original['operationId']})
            finished = S.query(self.execution_root, self.context, dict(
                resource_id=self.r['id'], operation_id=original['operationId'], wait_ms=5000))
            self.assertEqual(finished['verification']['status'], 'passed', finished)
        self.assertEqual(len(launches), 1)

    @unittest.skipUnless(os.name == 'nt', 'Windows directory observations')
    def test_joined_caller_can_yield_without_publishing_an_extra_terminal_event(self):
        _, launches = self.launcher(immediate=True)
        preparing, proceed = threading.Event(), threading.Event()
        invoke = C.invoke

        def hold_preflight(*args, **kwargs):
            preparing.set()
            proceed.wait(5)
            return invoke(*args, **kwargs)

        arguments = dict(resource_id=self.r['id'], script='assert True',
                         expected_revision=W.current_revision(self.ws))
        with patch.object(C, 'invoke', side_effect=hold_preflight), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(S.start, self.execution_root, self.context,
                                dict(arguments, yield_time_ms=5000), self.session.dir)
            try:
                self.assertTrue(preparing.wait(2))
                joined = S.start(self.execution_root, dict(self.context, actionId=uuid.uuid4().hex),
                                 dict(arguments, yield_time_ms=0), self.session.dir)
                self.assertTrue(joined['reused'])
            finally:
                proceed.set()
            terminal = first.result(timeout=6)
            self.assertEqual(terminal['operationId'], joined['operationId'])
            self.assertEqual(terminal['verification']['status'], 'passed')
            observed = S.query(self.execution_root, self.context, dict(
                resource_id=self.r['id'], operation_id=joined['operationId'], wait_ms=5000))
            self.assertEqual(observed['verification']['status'], 'passed')
        self.assertEqual(len(launches), 1)
        self.assertFalse(any(event.get('backgroundCheck') and event.get('operationId') == joined['operationId']
                             for event in self.session.events()))

    @unittest.skipUnless(os.name == 'nt', 'Windows directory observations')
    def test_git_metadata_churn_joins_but_changed_grant_does_not(self):
        from loop.filelock import FileLock

        _, launches = self.launcher(immediate=True)
        args = dict(resource_id=self.r['id'], script='assert True', yield_time_ms=0)
        def start():
            return S.start(self.execution_root, dict(self.context, actionId=uuid.uuid4().hex),
                           args, self.session.dir)

        with FileLock(W.writer_lock_path(self.ws['path'])):
            original = start()
            marker = self.code / '.git' / 'observe.tmp'
            marker.touch()
            marker.unlink()
            joined = start()
            self.grant(permission='read', execute=True, write=False, confirm=True)
            changed = start()
        for started in (original, changed):
            receipt = S.query(self.execution_root, self.context,
                              dict(resource_id=self.r['id'], operation_id=started['operationId'], wait_ms=5000))
            self.assertEqual(receipt['verification']['status'], 'passed', receipt)
        self.assertTrue(joined.get('reused'), joined)
        self.assertEqual(joined['operationId'], original['operationId'])
        self.assertNotEqual(changed['operationId'], original['operationId'])
        self.assertEqual(len(launches), 2)

    @unittest.skipUnless(os.name == 'nt', 'Windows directory observations')
    def test_changes_during_preparation_get_distinct_checks(self):
        _, launches = self.launcher(immediate=True)
        for change in ('workspace', 'runtime'):
            with self.subTest(change=change):
                preparing, proceed = threading.Event(), threading.Event()
                invoke = C.invoke

                def hold_preflight(*args, **kwargs):
                    preparing.set()
                    proceed.wait(5)
                    return invoke(*args, **kwargs)

                first_call = dict(self.context, actionId=uuid.uuid4().hex)
                second_call = dict(self.context, actionId=uuid.uuid4().hex)
                args = dict(resource_id=self.r['id'], script='assert True', yield_time_ms=0)
                with patch.dict(os.environ, HARNESS_CHECK_MEMORY_MIB='256'), patch.object(C, 'invoke', side_effect=hold_preflight):
                    try:
                        first = S.start(self.execution_root, first_call, args, self.session.dir)
                        self.assertTrue(preparing.wait(2))
                        if change == 'workspace':
                            changed = self.code / 'calc.py'
                            stat = changed.stat()
                            changed.write_bytes(changed.read_bytes().replace(b'a-b', b'a+b'))
                            os.utime(changed, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                        else:
                            os.environ['HARNESS_CHECK_MEMORY_MIB'] = '512'
                        second = S.start(self.execution_root, second_call, args, self.session.dir)
                    finally:
                        proceed.set()
                    self.assertNotEqual(first['operationId'], second['operationId'])
                    self.assertFalse(second.get('reused'))
                    for receipt in (first, second):
                        result = S.query(self.execution_root, self.context, dict(resource_id=self.r['id'],
                            operation_id=receipt['operationId'], wait_ms=5000))
                        self.assertEqual(result['verification']['status'], 'passed', result)
        self.assertEqual(len(launches), 4)

    @unittest.skipUnless(os.name == 'nt', 'Windows directory observations')
    def test_default_l0_joined_terminal_keeps_the_original_check_owner(self):
        from loop import agent_gateway
        from loop.loop import run
        from loop.provider import MockProvider
        from loop.tools import current_call

        _, launches = self.launcher(immediate=True)
        proceed = threading.Event()
        invoke = C.invoke
        self.session.run_id = W.RT.register(self.session.dir, os.getpid())['run_id']
        self.session.save(taskInput=self.session.task_input)
        arguments = dict(resource_id=self.r['id'], script='assert True',
                         expected_revision=W.current_revision(self.ws))
        receipts = []

        def hold_preflight(*args, **kwargs):
            proceed.wait(6)
            return invoke(*args, **kwargs)

        def dispatch(operation, **args):
            validations = 0

            def live():
                nonlocal validations
                validations += 1
                if receipts and validations == 3:
                    proceed.set()  # The second request is already waiting for its chosen operation.

            context = current_call()
            receipt = agent_gateway.dispatch(self.t['id'], dict(operation=operation, context=context, args=args),
                                             validate_live=live, server=self.sv)
            receipts.append((context['actionId'], receipt))
            return receipt

        provider = MockProvider([
            dict(tool='run_project_check', args=dict(arguments, yield_time_ms=0)),
            dict(tool='run_project_check', args=dict(arguments, yield_time_ms=5000)),
            dict(text='Checked'),
        ])
        try:
            with (patch.dict(os.environ, HARNESS_L0_COMPLETION_REVIEW='0', HARNESS_AGENT_URL='http://fixture.invalid'),
                  patch.object(agent_gateway, '_request', side_effect=dispatch),
                  patch.object(C, 'invoke', side_effect=hold_preflight)):
                result = run('Check current work', provider, self.reg, lambda: dict(ok=True),
                             session=self.session, execution_core=self.core, executor_only=True)
        finally:
            proceed.set()
        first, joined = receipts
        self.assertEqual(result['status'], 'success')
        self.assertEqual(len(launches), 1)
        self.assertEqual(joined[1]['evidenceActionId'], first[0])
        self.assertEqual(joined[1]['verification']['status'], 'passed')
        self.assertEqual(set(self.core.read()['checks']), {first[0]})

    @unittest.skipUnless(os.name == 'nt', 'Windows directory observations')
    def test_completion_review_joins_the_unregistered_check_without_using_check_budget(self):
        from loop import agent_gateway
        from loop.loop import run
        from loop.provider import MockProvider
        from loop.tools import current_call
        from tools.test_l0_completion_review import failed_check

        _, launches = self.launcher(immediate=True)
        proceed = threading.Event()
        invoke = C.invoke
        self.session.run_id = W.RT.register(self.session.dir, os.getpid())['run_id']
        self.session.save(taskInput=self.session.task_input)
        arguments = dict(resource_id=self.r['id'], script='assert True', yield_time_ms=0,
                         expected_revision=W.current_revision(self.ws))
        original = []

        def hold_preflight(*args, **kwargs):
            proceed.wait(6)
            return invoke(*args, **kwargs)

        def dispatch(operation, **args):
            receipt = agent_gateway.dispatch(self.t['id'],
                dict(operation=operation, context=current_call(), args=args), server=self.sv)
            if operation == 'check-start':
                original.append(receipt['operationId'])
            return receipt

        class Provider(MockProvider):
            def chat(self, messages, tools, should_stop=None):
                if self.i == 3:
                    proceed.set()
                return super().chat(messages, tools, should_stop=should_stop)

        step = dict(tool='run_project_check', args=arguments)
        provider = Provider([step, dict(text='First draft'), step, dict(text='Reviewed')])
        try:
            with (patch.dict(os.environ, HARNESS_L0_COMPLETION_REVIEW='1', HARNESS_AGENT_URL='http://fixture.invalid'),
                  patch.object(agent_gateway, '_request', side_effect=dispatch),
                  patch.object(C, 'invoke', side_effect=hold_preflight),
                  patch.object(C, 'executor_verification', return_value=failed_check())):
                result = run('Check current work', provider, self.reg, lambda: dict(ok=True),
                             session=self.session, execution_core=self.core, executor_only=True)
        finally:
            proceed.set()
        finished = next(row for row in result['actions'] if row['act'] == 'completion_review' and row['status'] == 'finished')
        settled = next(row for row in result['actions'] if row['act'] == 'completion_review_wait')
        self.assertEqual(finished['checkRequests'], 0, finished)
        self.assertEqual(settled['checks'][0]['operationId'], original[0])
        self.assertEqual(settled['checks'][0]['status'], 'passed')
        self.assertEqual(len(original), 1)
        self.assertEqual(len(launches), 1)

    @unittest.skipUnless(os.name == 'nt', 'Windows directory observations')
    def test_review_can_follow_its_own_preparing_check_with_the_original_timeout(self):
        from loop import agent_gateway
        from loop.loop import run
        from loop.provider import MockProvider
        from loop.tools import current_call
        from tools.test_l0_completion_review import failed_check

        _, launches = self.launcher(immediate=True)
        proceed = threading.Event()
        invoke = C.invoke
        self.session.run_id = W.RT.register(self.session.dir, os.getpid())['run_id']
        self.session.save(taskInput=self.session.task_input)
        args = dict(resource_id=self.r['id'], script='assert True', yield_time_ms=0, timeout=120,
                    expected_revision=W.current_revision(self.ws))
        step = dict(tool='run_project_check', args=args)
        starts = []

        def hold_preflight(*invoke_args, **kwargs):
            proceed.wait(6)
            return invoke(*invoke_args, **kwargs)

        def dispatch(operation, **values):
            if operation == 'check-settle':
                proceed.set()
            receipt = agent_gateway.dispatch(self.t['id'],
                dict(operation=operation, context=current_call(), args=values), server=self.sv)
            if operation == 'check-start':
                starts.append(receipt['operationId'])
            return receipt

        try:
            with (patch.dict(os.environ, HARNESS_L0_COMPLETION_REVIEW='1', HARNESS_AGENT_URL='http://fixture.invalid'),
                  patch.object(agent_gateway, '_request', side_effect=dispatch),
                  patch.object(C, 'invoke', side_effect=hold_preflight),
                  patch.object(C, 'executor_verification', return_value=failed_check())):
                result = run('Check current work', MockProvider([dict(text='Draft'), step, step]),
                             self.reg, lambda: dict(ok=True), session=self.session, execution_core=self.core,
                             executor_only=True)
        finally:
            proceed.set()
        joined = [event['impact'] for event in result['actions'] if (event.get('impact') or {}).get('reused')]
        self.assertEqual([receipt['operationId'] for receipt in joined], starts)
        self.assertEqual(len(launches), 1)
        review = next(event for event in result['actions']
                      if event['act'] == 'completion_review' and event['status'] == 'finished')
        self.assertEqual(review['checkRequests'], 1)

    @unittest.skipUnless(os.name == 'nt', 'Windows directory observations')
    def test_resumed_review_rejoins_its_recorded_check_before_registration(self):
        from loop import agent_gateway
        from loop.completion_review import CompletionReview
        from loop.tools import current_call

        _, launches = self.launcher(immediate=True)
        preparing, proceed = threading.Event(), threading.Event()
        prepare = C.prepare_check
        task = self.session.task_input
        origin = self.context['runId']
        review = CompletionReview(self.session, origin)
        self.assertEqual(review.start([dict(operationId='failed-check')], 2, draft='Draft',
                                      checks={}, acceptance={}, task=task), 'started')
        review.reserve('modelRequests', 2)
        arguments = dict(resource_id=self.r['id'], script='assert True', yield_time_ms=0)
        receipts = []

        def hold_registration(ident, op):
            preparing.set()
            proceed.wait(8)
            return prepare(ident, op)

        def dispatch(operation, **args):
            value = agent_gateway.dispatch(self.t['id'],
                dict(operation=operation, context=current_call(), args=args), server=self.sv)
            receipts.append((operation, value))
            return value

        with (patch.dict(os.environ, HARNESS_L0_COMPLETION_REVIEW='1', HARNESS_AGENT_URL='http://fixture.invalid'),
              patch.object(agent_gateway, '_request', side_effect=dispatch),
              patch.object(C, 'prepare_check', side_effect=hold_registration)):
            try:
                started = S.start(self.execution_root, self.context, arguments, self.session.dir)
                self.assertEqual(started['execution']['state'], 'starting')
                self.assertTrue(preparing.wait(5))
                review.follow_check(self.r['id'], started, origin)
                self.session.save(status='running', run_id=origin, completionReviewId=origin)
                self.session.task_input = dict(task, kind='resume', previousStatus='running', previousRunId=origin)
                run_id = W.RT.register(self.session.dir, os.getpid())['run_id']
                resumed = CompletionReview.enabled(self.session, run_id)
                self.assertEqual(resumed.review_id, origin)
                token = set_call(dict(self.context, runId=run_id, actionId=uuid.uuid4().hex,
                                      completionReviewId=origin, completionReviewDeadline=resumed.deadline))
                try:
                    tool = self.reg.get('run_project_check')
                    joined = resumed.run_check(tool, self.execution_root, arguments)
                finally:
                    reset_call(token)
                self.assertEqual(joined['operationId'], started['operationId'], receipts)
                self.assertTrue(joined['reused'])
                self.assertEqual(resumed.state['checkRequests'], 0)
                self.assertEqual(list(resumed.state['checkOperations'].values()), [
                    dict(operationId=started['operationId'], resourceId=self.r['id'], runId=origin)])
            finally:
                proceed.set()
            result = S.query(self.execution_root, self.context, dict(
                resource_id=self.r['id'], operation_id=started['operationId'], wait_ms=5000))
            self.assertEqual(result['verification']['status'], 'passed', result)
        self.assertEqual(len(launches), 1)

    def test_yielded_check_that_fails_before_recording_keeps_its_original_failure(self):
        _, launches = self.launcher()
        proceed = threading.Event()

        def invalid_before_launch(*args, **kwargs):
            proceed.wait(5)
            return dict(ok=False, code='invalid_arguments', error='Fixture refused before launch')

        with patch.object(C, 'invoke', side_effect=invalid_before_launch) as invoke:
            try:
                started = self.start(yield_time_ms=0)
                self.assertEqual(started['execution']['state'], 'starting', started)
                query = dict(resource_id=self.r['id'], operation_id=started['operationId'])
            finally:
                proceed.set()
            failed = S.query(self.execution_root, self.context, dict(query, wait_ms=5000))
            replay = self.start(yield_time_ms=0)
        self.assertEqual(failed['code'], 'invalid_arguments', failed)
        self.assertFalse(failed['execution']['executed'])
        self.assertEqual(failed['operationId'], started['operationId'])
        self.assertEqual(replay['code'], failed['code'])
        self.assertEqual(launches, [])
        invoke.assert_called_once()

    def test_long_check_yields_then_same_process_finishes_without_relaunch(self):
        release,launches=self.launcher()
        pending=self.start()
        self.assertTrue(S.pending(pending),pending)
        self.assertIsNone(pending['execution']['exitCode'])
        self.assertEqual(self.query(pending,wait_ms=10)['execution']['state'],'running')
        duplicate=self.start()
        self.assertEqual(duplicate['processId'],pending['processId'])
        release.set()
        final=self.query(pending,wait_ms=5000)
        self.assertEqual(final['verification']['status'],'passed',final)
        self.assertIn('1 passed',final['text'])
        self.assertEqual(final['operationId'],pending['operationId'])
        self.assertEqual(len(launches),1)
        self.assertEqual(self.query(pending)['verification']['status'],'passed')

    def finished_child(self, *, run=None, resources=()):
        from loop import subtasks

        _, child = self.call("POST")
        parent = self.t["id"]
        run = run or self.context["runId"]
        task = uuid.uuid4().hex
        child_run = uuid.uuid4().hex
        W.change_registry(lambda data: data["threads"][child["id"]].update(
            subtaskOf=dict(parentId=parent, taskId=task, runId=run)))
        row = dict(id=task, parentId=parent, parentRunId=run, childId=child["id"],
                   childRunId=child_run, projectId=self.p["id"], resources=list(resources),
                   state="completed", goal="Verify the draft", reason="success",
                   result=dict(runId=child_run, status="success", final="DRAFT_CHECK_CONFIRMED"))
        subtasks.save(row)
        return row

    def test_wait_returns_for_finished_native_subtask_without_stopping_check(self):
        release, launches = self.launcher()
        pending = self.start()
        self.finished_child()
        result = self.query(pending, wait_ms=200)
        self.assertEqual(result.get("waitReason"), "subtask_ready", result)
        self.assertEqual(result["execution"]["state"], "running", result)
        self.assertEqual(result["operationId"], pending["operationId"])
        self.assertEqual(result["processId"], pending["processId"])
        self.assertEqual(len(launches), 1)
        self.assertFalse(release.is_set())
        release.set()
        deadline = time.monotonic() + 5
        while C.operation(self.t["id"], pending["operationId"])["state"] == "running":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        self.assertEqual(self.query(pending)["verification"]["status"], "passed")

    def test_wait_observes_durable_result_during_wait_with_no_notification(self):
        from loop import subtasks

        release, launches = self.launcher()
        pending = self.start()
        waiting = threading.Event()
        original = subtasks.pending_result

        def inspect(*args):
            result = original(*args)
            waiting.set()
            return result

        def read():
            token = set_call(self.context)
            try:
                return self.query(pending, wait_ms=2000)
            finally:
                reset_call(token)

        with patch.object(subtasks, "pending_result", side_effect=inspect), \
                patch.object(S, "notify_waiters"), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(read)
            self.assertTrue(waiting.wait(2))
            self.finished_child()
            result = future.result(timeout=3)
        self.assertEqual(result["waitReason"], "subtask_ready", result)
        self.assertEqual(result["execution"]["state"], "running")
        self.assertEqual(len(launches), 1)
        self.assertFalse(release.is_set())

    def test_wait_timeout_and_parent_deadline_have_distinct_reasons(self):
        _, launches = self.launcher()
        pending = self.start()
        self.finished_child(run="another-run")
        timed = self.query(pending, wait_ms=15)
        self.assertEqual(timed["waitReason"], "wait_timeout")
        self.assertEqual(timed["execution"]["state"], "running")
        with patch.dict("os.environ", HARNESS_BENCHMARK_DEADLINES="1"):
            cutoff = time.monotonic() + .04
            atomic_json(self.session.dir / "benchmark-deadline.json", dict(work=cutoff, review=cutoff))
            expired = self.query(pending, wait_ms=1000)
        self.assertEqual(expired["waitReason"], "run_deadline")
        self.assertEqual(expired["execution"]["state"], "running")
        self.assertEqual(len(launches), 1)

    def test_stop_takes_precedence_over_ready_subtask(self):
        from loop import control, subtasks

        _, launches = self.launcher()
        pending = self.start()
        self.finished_child()
        original = subtasks.pending_result

        def stop_while_reading(*args):
            control.request_stop(self.session.dir, after_turn=True)
            return original(*args)

        with patch.object(subtasks, "pending_result", side_effect=stop_while_reading):
            result = self.query(pending, wait_ms=500)
        self.assertEqual(result["waitReason"], "stopped", result)
        self.assertEqual(len(launches), 1)

    def test_native_loop_wakes_and_sends_one_child_result_on_next_request(self):
        import os

        from loop import agent_gateway, subtasks
        from loop.loop import run
        from loop.provider import MockProvider
        from loop.tools import current_call

        self.session.run_id = W.RT.register(self.session.dir, os.getpid())["run_id"]
        self.context["runId"] = self.session.run_id
        self.session.save(taskInput=self.session.task_input)
        release, launches = self.launcher()
        pending = self.start(purpose="exploration")
        waiting = threading.Event()
        original = subtasks.pending_result

        def inspect(*args):
            result = original(*args)
            waiting.set()
            return result

        def dispatch(operation, **args):
            return agent_gateway.dispatch(self.t["id"],
                dict(operation=operation, context=current_call(), args=args), server=self.sv)

        provider = MockProvider([
            dict(tool="read_check_output", args=dict(resource_id=self.r["id"],
                process_id=pending["processId"], wait_ms=3000)),
            dict(text="Independent verification received."),
        ])

        def model_run():
            return run("Verify the draft", provider, self.reg, lambda: dict(ok=True),
                       session=self.session, executor_only=True, execution_core=self.core,
                       max_turns=3, parallel_tools=False)

        with patch.dict("os.environ", HARNESS_AGENT_URL="http://127.0.0.1/fixture"), \
                patch.object(agent_gateway, "_request", side_effect=dispatch), \
                patch.object(subtasks, "pending_result", side_effect=inspect), \
                ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(model_run)
            self.assertTrue(waiting.wait(3))
            child = self.finished_child()
            S.notify_waiters(self.t["id"], self.context["runId"])
            S.notify_waiters(self.t["id"], self.context["runId"])
            result = future.result(timeout=6)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(len(provider.seen), 2)
        self.assertNotIn("DRAFT_CHECK_CONFIRMED", " ".join(provider.seen[0]["texts"]))
        received = " ".join(provider.seen[1]["texts"])
        self.assertEqual(received.count("DRAFT_CHECK_CONFIRMED"), 1)
        self.assertIn(child["childRunId"], received)
        self.assertIn('"waitReason": "subtask_ready"', received)
        self.assertEqual(len(self.session.load()["nativeSubtaskDeliveries"]), 1)
        self.assertEqual(len(launches), 1)
        self.assertFalse(release.is_set())
        self.assertEqual(W.process_record(pending["processId"])["state"], "running")

    def test_explicit_same_version_check_still_starts_a_distinct_operation(self):
        _, launches = self.launcher(immediate=True)
        args = dict(resource_id=self.r["id"], script="assert True", yield_time_ms=5000)
        first = S.start(self.execution_root, self.context, args, self.session.dir)
        next_call = dict(self.context, actionId=uuid.uuid4().hex)
        token = set_call(next_call)
        try:
            second = S.start(self.execution_root, next_call, args, self.session.dir)
        finally:
            reset_call(token)
        self.assertEqual(first["verification"]["status"], "passed")
        self.assertEqual(second["verification"]["status"], "passed")
        self.assertNotEqual(first["operationId"], second["operationId"])
        self.assertEqual(len(launches), 2)

    def test_expired_completion_review_does_not_start_a_hosted_check(self):
        _, launches = self.launcher()
        self.context['completionReviewDeadline'] = time.monotonic() - 1
        result = self.start()
        self.assertEqual(result['code'], 'completion_review_budget')
        self.assertEqual(launches, [])

    def test_completion_review_expiring_during_preparation_keeps_original_receipt(self):
        _, launches = self.launcher()
        self.context['completionReviewDeadline'] = time.monotonic() + 30
        preparing, expired = threading.Event(), threading.Event()
        launch = W.launch

        def delayed_launch(*args, **kwargs):
            preparing.set()
            expired.wait(5)
            return launch(*args, **kwargs)

        with patch.object(W, 'launch', delayed_launch), patch(
                'loop.completion_review.remaining_time', side_effect=lambda _: 0 if expired.is_set() else 30):
            pending = self.start(yield_time_ms=0)
            oid = pending['operationId']
            self.assertEqual(pending['execution']['state'], 'starting')
            with S._lock:
                job = S._jobs[S._key(oid)]
            try:
                self.assertTrue(preparing.wait(5))
                self.assertEqual(launches, [])
            finally:
                expired.set()
            self.assertTrue(job.done.wait(5))

        final = S.query(self.execution_root, self.context, dict(resource_id=self.r['id'], operation_id=oid))
        self.assertEqual(final['operationId'], oid)
        self.assertEqual(final['execution'], dict(executed=False, state='cancelled', exitCode=None))
        self.assertEqual(launches, [])

    def test_output_wait_returns_new_bytes_from_same_running_process(self):
        release, launches = self.launcher()
        pending = self.start()
        pid = pending['processId']
        writer = threading.Timer(.08, lambda: W.append_output(pid, 'new evidence\n'))
        writer.start()
        self.addCleanup(writer.join)
        update = self.query(pending, after=pending['next'], wait_ms=500)
        self.assertEqual(update['waitReason'], 'output')
        self.assertEqual(update['text'], 'new evidence\n')
        self.assertEqual(update['execution']['state'], 'running')
        self.assertEqual(update['operationId'], pending['operationId'])
        self.assertEqual(len(launches), 1)
        release.set()
        final = self.query(pending, wait_ms=5000)
        self.assertEqual(final['verification']['status'], 'passed')

    def test_native_loop_waits_in_host_for_one_terminal_failure(self):
        from loop.loop import run
        from loop.provider import MockProvider

        release, launches = self.launcher(exit_code=1, text='AssertionError: WAIT_FAILURE\n')
        pending = self.start()
        provider = MockProvider([
            dict(tool='read_check_output', args=dict(resource_id=self.r['id'],
                 process_id=pending['processId'], wait_ms=5000)),
            dict(text='The requested check failed.'),
        ])
        calls_while_waiting = []

        def wait_for_host(**args):
            def finish():
                calls_while_waiting.append(provider.i)
                release.set()

            completion = threading.Timer(.12, finish)
            completion.start()
            try:
                return S.query(self.execution_root, self.context, args)
            finally:
                completion.join()

        self.reg.get('read_check_output').fn = wait_for_host
        result = run('Wait for the existing check', provider, self.reg, lambda: dict(ok=True),
                     session=self.session, executor_only=True, execution_core=self.core)
        self.assertEqual(result['status'], 'success')
        self.assertEqual(calls_while_waiting, [1])
        self.assertEqual(provider.i, 2)
        self.assertEqual(len(launches), 1)
        last_messages = '\n'.join(provider.seen[-1]['texts'])
        self.assertIn('WAIT_FAILURE', last_messages)
        self.assertNotIn('[context-update:background-checks:', last_messages)

    def test_required_background_check_wakes_the_same_loop_without_another_user_message(self):
        from loop.loop import run
        from loop.provider import MockProvider

        release, launches = self.launcher(exit_code=1, text='AssertionError: ASYNC_REQUIRED_FAILURE\n')
        self.session.run_id = W.RT.register(self.session.dir, os.getpid())['run_id']
        self.context['runId'] = self.session.run_id
        self.session.save(taskInput=self.session.task_input)
        pending = self.start(await_result=True, yield_time_ms=0)
        self.assertTrue(pending['awaitResult'], pending)
        registered, _ = self.core.awaited_background([])
        self.assertEqual(registered, [pending['operationId']], S.awaited(self.t['id'], self.session.task_input['id']))
        provider = MockProvider([dict(text='Premature reply.'), dict(text='The original check failed.')])
        asleep = threading.Event()
        self.session.on_event = lambda event: asleep.set() if (
            event.get('act') == 'background_wait' and event.get('state') == 'waiting') else None
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run, 'Wait for the original result', provider, self.reg, lambda: dict(ok=True),
                                 session=self.session, executor_only=True, execution_core=self.core, max_turns=4)
            try:
                self.assertTrue(asleep.wait(4), future.result() if future.done() else 'loop did not enter wait')
                self.assertEqual(provider.i, 1)
            finally:
                release.set()
            result = future.result(timeout=8)
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual(len(launches), 1)
        self.assertEqual(provider.i, 2)
        received = '\n'.join(provider.seen[-1]['texts'])
        self.assertIn('[context-update:awaited-project-results:', received)
        self.assertIn(pending['operationId'], received)
        self.assertIn('ASYNC_REQUIRED_FAILURE', received)
        self.assertEqual(received.count('[context-update:awaited-project-results:'), 1)

    def test_status_wait_timeout_preserves_explicit_log_and_owned_process(self):
        _, launches = self.launcher()
        pending = self.start()
        text = 'retained evidence\n' * 80
        W.append_output(pending['processId'], text)
        self.context['completionReviewDeadline'] = time.monotonic() + .08
        waiting = self.query(pending, wait_ms=5000)
        self.assertEqual(waiting['waitReason'], 'wait_timeout')
        self.assertEqual(waiting['execution']['state'], 'running')
        self.assertEqual(waiting['operationId'], pending['operationId'])
        self.assertNotIn('text', waiting)
        self.assertEqual(self.query(pending, after=0)['text'], text)
        self.assertEqual(len(launches), 1)

    def test_query_during_archiving_reports_finalizing_until_receipt_exists(self):
        release, launches = self.launcher(exit_code=1, text='AssertionError: ARCHIVE_FAILURE\n')
        archiving, archived = threading.Event(), threading.Event()
        diagnostics = C.check_diagnostics

        def hold_archive(output):
            archiving.set()
            archived.wait(5)
            return diagnostics(output)

        with patch.object(C, 'check_diagnostics', side_effect=hold_archive):
            pending = self.start()
            release.set()
            try:
                self.assertTrue(archiving.wait(3))
                during = self.query(pending, wait_ms=30)
                self.assertEqual(during['execution']['state'], 'finalizing')
                self.assertEqual(during['verification']['status'], 'running')
                self.assertIsNone(during['execution']['exitCode'])
            finally:
                archived.set()
            final = self.query(pending, wait_ms=5000)
        self.assertEqual(final['operationId'], pending['operationId'])
        self.assertEqual(final['verification']['status'], 'failed')
        self.assertIn('ARCHIVE_FAILURE', final['text'])
        self.assertEqual(len(launches), 1)

    def test_wait_revalidates_read_permission_before_returning_log(self):
        release, launches = self.launcher(text='PRIVATE_WAIT_OUTPUT\n')
        pending = self.start()
        revoked = threading.Event()

        def revoke_once():
            if not revoked.is_set():
                self.grant(permission='none', write=False, execute=False, confirm=True)
                revoked.set()
                release.set()
            return False

        with patch('loop.tools.current_stop', return_value=revoke_once), self.assertRaises(W.Problem):
            self.query(pending, after=0, wait_ms=5000)
        self.assertTrue(revoked.is_set())
        self.assertEqual(len(launches), 1)

    def test_yielded_hosted_check_settles_against_completion_review_deadline(self):
        _, launches = self.launcher()
        self.context['completionReviewDeadline'] = time.monotonic() + 30
        expired = threading.Event()
        with patch('loop.completion_review.remaining_time', side_effect=lambda _: 0 if expired.is_set() else 30):
            pending = self.start()
            self.assertTrue(S.pending(pending), pending)
            self.assertEqual(len(launches), 1)
            expired.set()
            deadline = time.monotonic() + 5
            while S.pending(final := self.query(pending)) and time.monotonic() < deadline:
                time.sleep(.05)
        self.assertEqual(final['operationId'], pending['operationId'])
        self.assertEqual(final['execution']['state'], 'interrupted')
        self.assertTrue(final['execution']['executed'])
        self.assertEqual(final['execution']['exitCode'], 130)
        self.assertEqual(W.process_record(pending['processId'])['state'], 'interrupted')
        self.assertEqual(len(launches), 1)

    def test_failure_and_zero_tests_remain_facts_and_feedback_is_delta(self):
        release,_=self.launcher(exit_code=1,text='AssertionError: REAL_FAILURE\n')
        pending=self.start();release.set()
        final=self.query(pending,wait_ms=5000)
        self.assertFalse(final['ok']);self.assertEqual(final['verification']['status'],'failed')
        self.assertEqual(final['diagnostics']['counts'],{})
        messages=[];self.core.feedback(messages)
        count=len(messages);self.core.feedback(messages)
        self.assertEqual(len(messages),count)
        self.assertIn('REAL_FAILURE',json.dumps([m.content for m in messages]))
        self.assertEqual(self.core.state['checks'][self.context['actionId']]['status'],'failed')

    def test_host_mutation_does_not_promote_old_check_to_current_version(self):
        release,_=self.launcher();pending=self.start()
        (self.code/'calc.py').write_text('def add(a,b):\n    return a+b\n')
        release.set();final=self.query(pending,wait_ms=5000)
        self.assertEqual(final['verification']['status'],'stale',final)
        self.assertEqual(final['process']['exitCode'],0)
        self.assertNotEqual(final['projectRevisionAfter'],pending['execution']['sourceRevision'])

    def test_stop_and_revoke_keep_owned_cleanup_available(self):
        _,_=self.launcher();pending=self.start()
        self.grant(permission='none',write=False,execute=False,confirm=True)
        stopped=S.query(self.execution_root,self.context,
            dict(resource_id=self.r['id'],process_id=pending['processId']),stop=True)
        self.assertEqual(stopped['state'],'stopping')
        with self.assertRaises(W.Problem):self.query(pending)

    def test_unknown_owner_is_not_restarted_or_signalled(self):
        _,_=self.launcher();pending=self.start()
        with S._lock:job=S._jobs.pop(S._key(pending['operationId']))
        try:
            value=self.query(pending, wait_ms=5000)
            self.assertEqual(value['code'],'unknown')
        finally:
            with S._lock:S._jobs[S._key(pending['operationId'])]=job

    def test_invalid_query_cannot_hide_failures_or_cross_resource(self):
        _,_=self.launcher();pending=self.start()
        for invalid in [dict(query='x',after=0),dict(wait_ms=True),dict(unknown='x')]:
            with self.subTest(invalid=invalid),self.assertRaises(W.Problem):self.query(pending,**invalid)

    def test_known_background_running_is_not_unknown_or_a_completion_gate(self):
        _,_=self.launcher();self.start()
        summary=C.executor_verification(self.t['id'],self.context['runId'])
        self.assertNotEqual(summary['resources'][0]['status'],'unknown',summary)
        self.assertEqual(summary['resources'][0]['checks'][0]['status'],'running')

    def test_revoked_read_is_not_injected_as_background_context(self):
        release,_=self.launcher(text='PRIVATE_READ_FACT\n');value=self.start()
        release.set();self.query(value,wait_ms=5000)
        self.grant(permission='none',write=False,execute=False,confirm=True)
        messages=[];self.core.feedback(messages)
        self.assertNotIn('PRIVATE_READ_FACT',json.dumps([m.content for m in messages]))

    def test_terminal_already_read_does_not_add_duplicate_runtime_receipt(self):
        from loop.provider import Msg
        from loop.tool_results import project
        release,_=self.launcher();value=self.start();release.set()
        final=self.query(value,wait_ms=5000)
        final=project(self.reg.get('read_check_output'),final).value
        self.assertNotIn('verification',final)
        messages=[Msg('tool',json.dumps(final),tool_call_id='query')]
        self.core.feedback(messages)
        self.assertFalse(any(m.content.startswith('[context-update:background-checks:') for m in messages))

    def test_unconfirmed_receipt_does_not_hide_later_terminal_failure(self):
        from loop.provider import Msg

        release, _ = self.launcher(exit_code=1, text='AssertionError: CONFIRMED_FAILURE\n')
        pending = self.start()
        messages = [Msg('tool', json.dumps(dict(operationId=pending['operationId'],
                    execution=dict(state='unknown', exitCode=None))), tool_call_id='lost-start')]
        release.set()
        self.query(pending, wait_ms=5000)
        self.core.feedback(messages)
        self.core.feedback(messages)
        deliveries = [m.content for m in messages
                      if m.content.startswith('[context-update:background-checks:')]
        self.assertEqual(len(deliveries), 1)
        self.assertIn('CONFIRMED_FAILURE', deliveries[0])
        messages.clear()
        self.core.feedback(messages)
        self.assertTrue(any('CONFIRMED_FAILURE' in m.content for m in messages))
        recovered = self.query(pending, after=0)
        self.assertIn('CONFIRMED_FAILURE', recovered['text'])
        self.assertEqual(recovered['execution']['exitCode'], 1)

    def test_short_check_returns_final_and_is_not_delivered_twice(self):
        self.launcher(immediate=True)
        final=self.start(yield_time_ms=30000)
        self.assertEqual(final['verification']['status'],'passed',final)
        self.core.observe([dict(name='run_project_check',args=dict(resource_id=self.r['id']),
            action_id=self.context['actionId'],i=0)],{0:(final,0)})
        messages=[];self.core.feedback(messages)
        self.assertFalse(any(m.content.startswith('[context-update:background-checks:') for m in messages))

    def test_lost_start_reply_has_recoverable_identity_without_restart(self):
        from loop import agent_gateway as G
        with patch.object(G,'_request',return_value=dict(ok=False,code='unknown')):
            value=G.call('check-start',resource_id=self.r['id'],script='assert True')
        self.assertTrue(S.pending(value));self.assertEqual(value['operationId'],S.operation_identity(self.context))
        release,launches=self.launcher();pending=self.start()
        recovered=S.query(self.execution_root,self.context,dict(resource_id=self.r['id'],operation_id=value['operationId']))
        self.assertEqual(recovered['processId'],pending['processId'])
        self.assertEqual(len(launches),1)
        release.set()

    def test_late_pending_event_cannot_replace_final_immutable_evidence(self):
        from loop import evidence as E
        aid=self.context['actionId']
        self.session.emit('action',action_id=aid,tool='run_project_check',role='executor',
            run_id=self.context['runId'],state='running',args=dict(resource_id=self.r['id']))
        release,_=self.launcher();pending=self.start();release.set();self.query(pending,wait_ms=5000)
        path=self.session.dir/'evidence-output'/(aid+'.json')
        deadline=time.monotonic()+3
        while not path.exists() and time.monotonic()<deadline:time.sleep(.01)
        self.assertTrue(path.exists())
        self.session.emit('tool',action_id=aid,tool='run_project_check',role='executor',
            run_id=self.context['runId'],state='running',backgroundPending=True,out='old pending acknowledgement')
        detail=E.detail(self.t['id'],aid,self.sv)
        self.assertEqual(detail['state'],'completed',detail)
        page=E.output(self.t['id'],aid,0,self.sv)
        self.assertTrue(page['complete']);self.assertIn('passed',page['text'])

    def test_worker_startup_failure_always_settles_the_waiter(self):
        job=S.Job(self.execution_root,self.context,dict(resource_id=self.r['id']),self.session.dir,'d'*32)
        with patch('loop.permissions.profile',side_effect=OSError('profile temporarily unavailable')):
            worker=threading.Thread(target=job.run);worker.start();worker.join(2)
        self.assertTrue(job.done.is_set(),'startup exception must release caller')
        self.assertEqual(job.result['code'],'check_start_failed')
        self.assertNotIn('operationId',job.result)

    def test_final_receipt_written_before_crash_can_publish_once_after_recovery(self):
        from loop import evidence as E
        aid=self.context['actionId']
        self.session.emit('action',action_id=aid,tool='run_project_check',role='executor',
            run_id=self.context['runId'],state='running',args=dict(resource_id=self.r['id']))
        release,_=self.launcher()
        def only_capture(ident,oid,directory):
            E.capture(self.session,aid,S.result(C.operation(ident,oid)),tool='run_project_check')
        with patch.object(S,'publish_result',side_effect=only_capture):
            value=self.start();release.set();self.query(value,wait_ms=5000)
            deadline=time.monotonic()+3
            while S._key(value['operationId']) in S._jobs and time.monotonic()<deadline:time.sleep(.01)
        S.publish_result(self.t['id'],value['operationId'],self.session.dir)
        events=[json.loads(line) for line in self.session.events_path.read_text('utf8').splitlines()]
        self.assertEqual(sum(e.get('backgroundCheck') is True for e in events),1)
        S.publish_result(self.t['id'],value['operationId'],self.session.dir)
        later=[json.loads(line) for line in self.session.events_path.read_text('utf8').splitlines()]
        self.assertEqual(len(events),len(later))

    def test_async_timeout_confirms_stop_and_keeps_output(self):
        self.launcher()
        value=self.start(timeout=1)
        result=self.query(value,wait_ms=5000)
        self.assertEqual(result['verification']['status'],'timed_out',result)
        self.assertIsNotNone(result['process']['exitCode'])

    def test_zero_test_success_is_command_fact_not_acceptance(self):
        self.launcher(immediate=True,text='PRINT_ONLY\n')
        result=self.start(yield_time_ms=30000)
        self.assertEqual(result['process']['exitCode'],0)
        self.assertEqual(result['assessment']['kind'],'command')
        self.assertEqual(result['assessment']['requirementAcceptance'],'not_inferred')
        self.assertEqual(result['diagnostics']['counts'],{})

    def test_late_completion_view_refreshes_without_git_or_acceptance(self):
        release,_=self.launcher();value=self.start()
        view=dict(status='success',label='old',pending=[dict(kind='check',id=value['operationId'],state='running',text='pending')])
        first=S.completion_view(self.t['id'],self.context['runId'],view)
        self.assertIn('仍在运行',first['label'])
        release.set();self.query(value,wait_ms=5000)
        with patch.object(W,'current_revision',side_effect=AssertionError('UI cannot rescan Git')):
            final=S.completion_view(self.t['id'],self.context['runId'],view)
        self.assertEqual(final['pending'][0]['state'],'returned')
        self.assertIn('不代表需求验收',final['pending'][0]['text'])
        self.assertEqual(view['pending'][0]['state'],'running')

    def test_pressure_pruning_keeps_inflight_identity(self):
        from loop import context_view as V
        from loop.context_manager import RequestBody
        raw=dict(ok=True,background=True,operationId='o',processId='p',
            execution=dict(state='running',exitCode=None,sourceRevision='A'),extra='x'*60000)
        body=dict(messages=[dict(role='user',content='Original request'),
            dict(role='assistant',content='',tool_calls=[dict(id='c',type='function',function=dict(name='run_project_check',arguments='{}'))]),
            dict(role='tool',tool_call_id='c',content=json.dumps(raw))],tools=[])
        slim=V.prune_long_results(RequestBody(body,{}))
        result=json.loads(slim['messages'][-1]['content'])
        for field in ('execution','operationId','processId','background'):self.assertEqual(result[field],raw[field])

    def test_confirmed_terminal_clears_only_transient_start_error(self):
        from loop import evidence as E
        aid=self.context['actionId']
        self.session.emit('action',action_id=aid,tool='run_project_check',role='executor',
            run_id=self.context['runId'],state='unknown',backgroundPending=True,
            error='TRANSIENT_START_REPLY_UNKNOWN',args=dict(resource_id=self.r['id']))
        release,_=self.launcher();value=self.start();release.set();self.query(value,wait_ms=5000)
        deadline=time.monotonic()+3
        while not C.operation(self.t['id'],value['operationId']).get('backgroundPublished') and time.monotonic()<deadline:time.sleep(.01)
        detail=E.detail(self.t['id'],aid,self.sv)
        self.assertEqual(detail['state'],'completed')
        self.assertIsNone(detail['error'])
        self.assertIn('TRANSIENT_START_REPLY_UNKNOWN',self.session.events_path.read_text('utf8'))


if __name__=='__main__':unittest.main(verbosity=2)
