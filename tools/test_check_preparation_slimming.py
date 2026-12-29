"""Actual isolated check boundaries; no paid model, no child agents."""
import json
import os
import time
from contextlib import contextmanager
import unittest
from unittest.mock import patch
from tools.test_executor_protected_reuse import ExecutorReuse
from loop import workbench as W
from loop import directory_generation as DG, sandbox_lifecycle
from loop import safe_executor as S,verification_workspace as pool
from loop.tools import current_call,set_call,reset_call
from loop.windows_paths import io_path


class CheckPreparation(ExecutorReuse):
    @contextmanager
    def actor(self,action=1):
        with super().actor(action):
            token=set_call(dict(current_call(),nativeExecutor=True,logicalTaskId=getattr(self,'logical_task','same-task')))
            try:yield
            finally:reset_call(token)

    def test_cross_controller_reuses_runtime_and_source_without_replaying(self):
        one = self.check('from calc import add; assert add(3,1)==2; print("FIRST")')
        self.assertTrue(one.get('ok'), one)
        self.assertEqual(one['process']['exitCode'], 0, one)
        pool.cleanup()
        with (patch.object(S, '_copy', wraps=S._copy) as copy,
              patch.object(S, '_health_python', wraps=S._health_python) as health):
            two = self.check('from calc import add; assert add(4,1)==3; print("SECOND")')
        self.assertTrue(two.get('ok'), two)
        self.assertEqual(two['process']['exitCode'], 0, two)
        copy.assert_not_called()
        health.assert_not_called()

    def test_changed_source_after_handoff_is_read_and_never_copied_back(self):
        one=self.check('from calc import add; assert add(3,1)==2')
        self.assertTrue(one.get('ok'),one);pool.cleanup()
        (self.code/'calc.py').write_text('def add(a,b):\n    return a+b\n',encoding='utf8')
        two=self.check('from calc import add; assert add(3,1)==4')
        self.assertTrue(two.get('ok'),two)
        self.assertFalse(two['process']['timingsMs']['sourceDirectReused'])
        self.assertIn('a+b',(self.code/'calc.py').read_text())

    def test_reused_environment_clears_native_temp(self):
        support = (
            "import os; from pathlib import Path; "
            "folder=Path(os.environ['TEMP']); assert folder == Path(os.environ['TMPDIR']); "
            "marker=folder/'previous-command.txt'; "
        )
        first = self.check(support + "marker.write_text('first', encoding='utf8')", environment_id='new')
        self.assertTrue(first['ok'], first)
        environment = first['process']['environmentId']
        second = self.check(support + "assert not marker.exists(); marker.write_text('second', encoding='utf8')",
                            environment_id=environment)
        self.assertTrue(second['ok'], second)
        self.assertTrue(second['process']['timingsMs']['workspaceReused'], second)

    def test_ignored_edit_after_check_before_handoff_cannot_relabel_old_copy(self):
        (self.code/'.gitignore').write_text('ignored.txt\n')
        (self.code/'ignored.txt').write_text('before')
        one=self.check('from pathlib import Path; assert Path("ignored.txt").read_text()=="before"')
        self.assertTrue(one.get('ok'),one)
        (self.code/'ignored.txt').write_text('after')
        pool.cleanup()
        two=self.check('from pathlib import Path; assert Path("ignored.txt").read_text()=="after"')
        self.assertTrue(two.get('ok'),two)
        self.assertFalse(two['process']['timingsMs']['sourceDirectReused'])

    def _settle_git_watch(self):
        """Warm initial Git index bookkeeping and let Windows NTFS/watcher metadata settle before counting hits."""
        for dirpath, dirnames, filenames in os.walk(self.code):
            for name in (*dirnames, *filenames):
                try:
                    os.stat(os.path.join(dirpath, name))
                except OSError:
                    pass
        W.git_status(self.ws)
        W.git_observation.workspace_token(self.ws)
        prev = DG.generation(self.ws['path'])
        for _ in range(10):
            time.sleep(0.03)
            cur = DG.generation(self.ws['path'])
            if cur == prev:
                W.git_observation.workspace_token(self.ws)
                return
            prev = cur

    def test_reused_observation_invalidates_for_source_index_and_watch_loss(self):
        self._settle_git_watch()
        with W.git_observation.operation() as cost:
            first=W.git_status(self.ws)
            # A cold Git read may itself refresh repository bookkeeping. Such
            # a notification must first be observed, not cached over.
            first=W.git_status(self.ws)
            W.check_revision(self.ws,first['revision'])
            self.assertGreater(cost['observationHits'],0)
            (self.code/'user.txt').write_text('keep user content',encoding='utf8')
            with self.assertRaises(W.Problem):W.check_revision(self.ws,first['revision'])
            current=W.git_status(self.ws)
            W.git(self.ws,['add','user.txt'])
            with self.assertRaises(W.Problem):W.check_revision(self.ws,current['revision'])
            staged=W.git_status(self.ws)
            # Change only staged content; restore the worktree's original bytes.
            (self.code/'user.txt').write_text('different staged data',encoding='utf8')
            W.git(self.ws,['add','user.txt'])
            (self.code/'user.txt').write_text('keep user content',encoding='utf8')
            with self.assertRaises(W.Problem):W.check_revision(self.ws,staged['revision'])
            with patch.object(DG,'generation',return_value=None), patch.object(W,'_git_status',wraps=W._git_status) as read:
                W.git_status(self.ws,reuse=True);W.git_status(self.ws,reuse=True)
                self.assertEqual(read.call_count,2,'unknown watch cannot certify reuse')
        self.assertEqual((self.code/'user.txt').read_text(),'keep user content')

    def test_full_pool_replaces_idle_lease_while_its_directory_is_deleted(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        scopes = [(self.t["id"], f"task:slot-{index}", str(self.code))
                  for index in range(pool.MAX_LEASES + 1)]
        leases = [pool.checkout(scope, "new") for scope in scopes[:-1]]
        idle, *running = leases
        pool.release(idle)

        def mark_idle():
            for lease in pool._leases:
                if lease["scope"][0] == self.t["id"]:
                    lease["busy"] = False

        self.addCleanup(mark_idle)
        removing, finish = Event(), Event()
        remove = S._remove

        def hold_removal(base):
            if base == idle["base"]:
                removing.set()
                finish.wait(10)
            return remove(base)

        with (patch.object(S, "_delete_profile", return_value=0),
              patch.object(S, "_remove", side_effect=hold_removal),
              ThreadPoolExecutor(max_workers=1) as calls):
            checkout = calls.submit(pool.checkout, scopes[-1], "new")
            try:
                self.assertTrue(removing.wait(5))
                replacement = checkout.result(2)
                self.assertTrue(idle["base"].is_dir())
                self.assertFalse(idle["journal"].exists())
                self.assertTrue(idle["journal"].with_suffix(".retired").is_file())
                self.assertEqual(len(pool._leases), 8)
                self.assertTrue(all(lease["busy"] and lease["base"].is_dir() for lease in running))
                self.assertTrue(all(lease in pool._leases for lease in [*running, replacement]))
                with self.assertRaises(W.Problem) as retired:
                    pool.checkout(idle["scope"], idle["environmentId"])
                self.assertEqual(retired.exception.code, "environment_unavailable")
                with self.assertRaises(W.Problem) as denied:
                    pool.checkout((self.t["id"], "task:overflow", str(self.code)), "new")
                self.assertEqual(denied.exception.code, "cache_capacity")
            finally:
                finish.set()
                worker = getattr(pool, "_cleanup_worker", None)
                if worker:
                    worker.join(5)
        self.assertFalse(idle["base"].exists())
        self.assertFalse(idle["journal"].with_suffix(".retired").exists())

    def test_idle_cleanup_waits_for_replacement_runtime_preparation(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from loop import contain

        def scope(index):
            return (self.t["id"], f"task:reclaim-{index}", str(self.code))

        leases = [pool.checkout(scope(index)) for index in range(pool.MAX_LEASES)]
        victim = leases[0]
        pool.release(victim)

        def mark_idle():
            for lease in leases:
                lease["busy"] = False

        self.addCleanup(mark_idle)
        ready_or_done, finish, removed = Event(), Event(), Event()
        remove = S._remove

        def fixture_runtime(*args, **kwargs):
            ready_or_done.set()
            finish.wait(10)
            raise W.Problem("fixture_stop", "stop inside runtime preparation")

        def observe_removal(base):
            remove(base)
            if base == victim["base"]:
                removed.set()

        with (patch.object(contain, "ensure_profile",
                           side_effect=lambda name: {"ok": True, "sid": "fixture", "name": name}),
              patch.object(contain, "sid_str", return_value="fixture"),
              patch.object(S, "_acl"),
              patch.object(S, "_delete_profile", return_value=0),
              patch.object(S, "_runtime", side_effect=fixture_runtime),
              patch.object(S, "_remove", side_effect=observe_removal),
              ThreadPoolExecutor(max_workers=1) as calls):
            start = calls.submit(S.start, ["python", "-c", "pass"], cwd=self.code,
                                 defer_cleanup=True, workspace_scope=scope(pool.MAX_LEASES))
            start.add_done_callback(lambda _: ready_or_done.set())
            try:
                self.assertTrue(ready_or_done.wait(5))
                if start.done():
                    start.result()
                    self.fail("检查在进入运行时准备之前已退出")
                self.assertFalse(removed.wait(.4), "old directory removed during runtime preparation")
                self.assertTrue(io_path(victim["journal"].with_suffix(".retired")).is_file())
            finally:
                finish.set()
            with self.assertRaises(W.Problem) as stopped:
                start.result(5)
            self.assertEqual(stopped.exception.code, "fixture_stop")
            self.assertTrue(removed.wait(5))
            worker = pool._cleanup_worker
            if worker:
                worker.join(5)
        self.assertFalse(io_path(victim["journal"].with_suffix(".retired")).exists())

    def test_failed_retirement_keeps_journal_and_releases_only_idle_lock(self):
        from concurrent.futures import ThreadPoolExecutor

        def scope(index):
            return (self.t["id"], f"task:retire-failure-{index}", str(self.code))

        leases = [pool.checkout(scope(index), "new") for index in range(pool.MAX_LEASES)]
        for lease in leases:
            self.addCleanup(pool.discard, lease)
        victim, active = leases[:2]
        pool.release(victim)
        journal = victim["journal"]

        with (patch.object(pool.lifecycle, "retire_journal", side_effect=PermissionError(13, "fixture rename denied")),
              ThreadPoolExecutor(max_workers=1) as calls):
            future = calls.submit(pool.checkout, scope(len(leases)), "new")
            with self.assertRaises(W.Problem) as failed:
                future.result(timeout=3)
        self.assertEqual(failed.exception.code, "verification_retire_failed")
        self.assertIn("fixture rename denied", failed.exception.message)
        self.assertTrue(io_path(journal).is_file())
        self.assertTrue(victim["base"].is_dir())
        self.assertFalse(io_path(journal.with_suffix(".retired")).exists())
        with pool.lifecycle.lease_lock(journal):
            row = pool.lifecycle._read(journal)
            self.assertFalse(row["busy"])
            self.assertFalse(row["clean"])
        self.assertTrue(active["busy"])
        self.assertFalse(pool.lifecycle.lease_lock(active["journal"]).acquire())
        with self.assertRaises(W.Problem) as unavailable:
            pool.checkout(victim["scope"], victim["environmentId"])
        self.assertEqual(unavailable.exception.code, "environment_retire_pending")

        replacement = pool.checkout(scope(len(leases)), "new")
        self.addCleanup(pool.discard, replacement)
        worker = pool._cleanup_worker
        if worker:
            worker.join(5)
        self.assertFalse(victim["base"].exists())
        self.assertFalse(io_path(journal).exists())
        self.assertFalse(io_path(journal.with_suffix(".retired")).exists())
        self.assertTrue(active["base"].is_dir())

    def test_interrupted_retirement_is_retried_after_child_exit_is_confirmed(self):
        scope = (self.t["id"], "task:retired", str(self.code))
        lease = pool.checkout(scope, "new")
        self.addCleanup(pool.discard, lease)
        pool.release(lease)
        child = 2**31 - 1
        lease.update(childPid=child, childIdentity="previous-command")
        pool.record(lease)
        # Leave the durable retirement record as if the worker had not run before exit.
        with pool._lock:
            retired = pool._retire(lease["journal"])
            pool._leases.remove(lease)
            lease.pop("useLock").release()
        self.addCleanup(retired.unlink, missing_ok=True)
        identity = W.RT.identity
        for current_child in ("unknown", None):
            with patch.object(W.RT, "identity", side_effect=lambda pid: current_child if pid == child else identity(pid)):
                with pool._lock:
                    pool.scavenge()
                    worker = pool._cleanup_worker
                if worker:
                    worker.join(5)
            self.assertEqual(retired.exists(), current_child == "unknown")
            self.assertEqual(lease["base"].exists(), current_child == "unknown")

    def test_abandoned_cleanup_leaves_all_live_lease_slots_available(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        lease = pool.checkout((self.t["id"], "abandoned", str(self.code)))
        owner = 2**31 - 1
        with pool._lock:
            pool._leases.remove(lease)
            lease.update(pid=owner, identity="previous-controller")
            pool.lifecycle._edit(lease["base"], pid=owner, identity="previous-controller")
            pool.record(lease)
            lease.pop("useLock").release()
        self.addCleanup(pool.discard, lease)

        removing, finish = Event(), Event()
        remove = S._remove
        identity = W.RT.identity
        current = []

        def wait_on_old_directory(base):
            if base == lease["base"]:
                removing.set()
                finish.wait(10)
            return remove(base)

        def reserve():
            for index in range(pool.MAX_LEASES):
                current.append(pool.checkout((self.t["id"], f"fresh-{index}", str(self.code))))
            with self.assertRaises(W.Problem) as denied:
                pool.checkout((self.t["id"], "overflow", str(self.code)))
            return denied.exception.code

        with (patch.object(W.RT, "identity", side_effect=lambda pid: None if pid == owner else identity(pid)),
              patch.object(S, "_delete_profile", return_value=0),
              patch.object(S, "_remove", side_effect=wait_on_old_directory),
              ThreadPoolExecutor(max_workers=1) as calls):
            admitted = calls.submit(reserve)
            try:
                self.assertTrue(removing.wait(5))
                self.assertEqual(admitted.result(3), "cache_capacity")
                self.assertEqual(len(current), 8)
                self.assertTrue(lease["journal"].with_suffix(".retired").exists())
            finally:
                finish.set()
                worker = getattr(pool, "_cleanup_worker", None)
                if worker:
                    worker.join(5)
                for item in current:
                    item["busy"] = False
        self.assertFalse(lease["journal"].exists())
        self.assertFalse(lease["base"].exists())

    def test_clean_task_environment_survives_controller_cleanup(self):
        from loop import verification_workspace as pool
        scope=(self.t['id'],'task:continued-task',str(self.code))
        lease=pool.checkout(scope)
        (lease['base']/'workspace').mkdir()
        (lease['base']/'scratch').mkdir()
        (lease['base']/'workspace'/'ready.txt').write_text('prepared')
        lease.update(busy=False,bytes=8)
        base=lease['base']
        pool.cleanup()
        self.assertTrue(base.exists(),'normal controller exit discarded a reusable task directory')
        restored=pool.checkout(scope)
        self.assertEqual(restored['base'],base)
        self.assertTrue(restored['reused'])
        restored['busy']=False
        pool.discard(restored)

    def _checkout_handoff_fixture(self, scope):
        lease = pool.checkout(scope)
        self.addCleanup(self._reclaim_handoff_fixture, lease)
        return lease

    def _reclaim_handoff_fixture(self, lease):
        base, journal = lease['base'], lease['journal']
        self.assertEqual(journal, W.home() / 'verification-leases' / (base.name + '.json'))
        with pool._lock:
            pooled = next((item for item in pool._leases if item['journal'] == journal), None)
        if pooled is not None:
            self.assertEqual(pooled['base'], base)
            # These fixtures create handoff records without starting a process.
            pooled['busy'] = False
            pool.discard(pooled)
        elif io_path(journal).is_file():
            with sandbox_lifecycle.lease_lock(journal):
                saved = json.loads(io_path(journal).read_text(encoding='utf8'))
                self.assertEqual((saved['base'], saved['name']), (str(base), lease['name']))
                self.assertEqual(tuple(saved['scope']), tuple(lease['scope']))
                # Undo the simulated handoff/PIDs using the original fixture owner.
                pool.record(dict(lease, busy=False, clean=False))
            outcome, _ = sandbox_lifecycle.retire_owned(base)
            self.assertEqual(outcome, 'removed')

        self.assertFalse(io_path(journal).exists(), journal)
        self.assertFalse(io_path(journal.with_suffix('.retired')).exists(), journal)
        self.assertFalse(io_path(base).exists(), base)

    def test_retained_cache_tampering_does_not_gain_trust_with_restored_mtime(self):
        import os
        scope=(self.t['id'],'task:tamper',str(self.code))
        lease=self._checkout_handoff_fixture(scope);base=lease['base']
        (base/'workspace').mkdir();(base/'scratch').mkdir()
        file=base/'workspace/ready.txt';file.write_text('before')
        lease.update(busy=False,bytes=6);pool.cleanup()
        stamp=file.stat();file.write_text('edited');os.utime(file,ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
        self.assertIsNone(pool.restore(scope),'changed cache content must not be trusted across controllers')

    def test_unknown_process_and_other_task_are_not_adopted(self):
        scope=(self.t['id'],'task:unknown',str(self.code))
        lease=self._checkout_handoff_fixture(scope);(lease['base']/'workspace').mkdir();(lease['base']/'scratch').mkdir()
        self.assertIsNone(pool.restore(scope),'in-flight directory is not a clean handoff')
        lease['busy']=False;pool.cleanup()
        self.assertIsNone(pool.restore((self.t['id'],'task:other',str(self.code))))
        journal=W.home()/'verification-leases'/(lease['base'].name+'.json')
        row=json.loads(journal.read_text(encoding='utf8'));row['pid']=12345;row['childPid']=67890
        journal.write_text(json.dumps(row),encoding='utf8')
        self.assertIsNone(pool.restore(scope),'unknown owner/child cannot be assumed stopped')
        with patch.object(W.RT, "identity", side_effect=lambda pid: "unknown" if pid == row["childPid"] else None):
            pool._clean_unused([journal])
        self.assertTrue(journal.exists())
        self.assertTrue(lease["base"].is_dir())

    def test_handoff_discards_old_process_notification_cursor(self):
        scope=(self.t['id'],'task:watch-cursor',str(self.code))
        lease=pool.checkout(scope);(lease['base']/'workspace').mkdir();(lease['base']/'scratch').mkdir()
        lease.update(busy=False,bytes=0,copyState=dict(cursor=[1,0],files={},sourceKind='live'))
        pool.cleanup();restored=pool.checkout(scope)
        self.assertIsNone(restored['copyState']['cursor'])
        restored['busy']=False;pool.discard(restored)

    def test_legacy_candidate_bookkeeping_is_not_persisted_as_native_state(self):
        lease=pool.checkout((self.t['id'],'legacy-review',str(self.code)))
        lease['copyState']=dict(touched={'legacy-internal-set'})
        pool.record(lease)
        saved=json.loads(lease['journal'].read_text(encoding='utf8'))
        self.assertNotIn('copyState',saved)
        lease['busy']=False;pool.discard(lease)

    def test_worktree_external_index_and_branch_changes_invalidate_observation(self):
        linked=self.root/'linked';W.git(self.ws,['worktree','add','-b','agent/linked',str(linked),'HEAD'])
        ws=dict(path=str(linked))
        with W.git_observation.operation():
            W.git_status(ws);before=W.git_status(ws)
            W.check_revision(ws,before['revision'])
            (linked/'calc.py').write_text('def add(a,b):\n    return a+b\n')
            W.git(ws,['add','calc.py'])
            (linked/'calc.py').write_text('def add(a,b):\n    return a-b\n')
            with self.assertRaises(W.Problem):W.check_revision(ws,before['revision'])
            W.git(ws,['switch','-c','agent/changed'])
            self.assertEqual(W.git_status(ws,reuse=True)['branch'],'agent/changed')

    def test_external_ignore_and_alternate_index_are_not_hidden_by_reuse(self):
        import os
        ignore=self.root/'external-ignore';ignore.write_text('ignored.txt\n')
        (self.code/'ignored.txt').write_text('user data')
        W.git(self.ws,['config','core.excludesfile',str(ignore)])
        with W.git_observation.operation():
            W.git_status(self.ws);first=W.git_status(self.ws)
            ignore.write_text('')
            with self.assertRaises(W.Problem):W.check_revision(self.ws,first['revision'])
        with patch.dict(os.environ,GIT_INDEX_FILE=str(self.root/'alternate-index')):
            W.git(self.ws,['read-tree','HEAD'])
            with W.git_observation.operation():
                W.git_status(self.ws);first=W.git_status(self.ws)
                W.git(self.ws,['read-tree','--empty'])
                with self.assertRaises(W.Problem):W.check_revision(self.ws,first['revision'])

    def test_revoke_during_preparation_cannot_reuse_authority_or_launch(self):
        original=S._runtime
        def revoke(*args,**kwargs):
            self.grant(permission='read',write=True,execute=False,confirm=True)
            return original(*args,**kwargs)
        with patch.object(S,'_runtime',side_effect=revoke),patch('loop.sandbox_windows.launch',side_effect=AssertionError('revoked command launched')):
            result=self.check('raise AssertionError("must never execute")')
        self.assertFalse(result.get('ok'),result)
        self.assertEqual(result['code'],'resource_denied')

    def test_failed_launch_receipt_closes_the_suspended_owned_process(self):
        from loop import sandbox_windows
        native=[];launch=sandbox_windows.launch;record=pool.record
        def started(*args,**kwargs):
            handles=launch(*args,**kwargs);native.append((handles[0].pid,W.RT.identity(handles[0].pid)));return handles
        def fail(lease):
            if lease.get('childPid'):raise OSError('fixture lease write failure')
            return record(lease)
        with patch.object(sandbox_windows,'launch',side_effect=started),patch.object(pool,'record',side_effect=fail):
            result=self.check('raise AssertionError("must stay suspended")')
        self.assertFalse(result.get('ok'),result)
        self.assertEqual(len(native),1)
        pid,identity=native[0]
        self.assertNotEqual(W.RT.identity(pid),identity,'failed receipt left an owned process alive')

    def test_runtime_change_rebuilds_runtime_but_keeps_explicit_preparation(self):
        first=self.check('import os; from pathlib import Path; Path(os.environ["MODOT_TEST_ENV"],"memo").write_text("ready")',environment_id='new')
        self.assertTrue(first.get('ok'),first);ident=first['process']['environmentId'];pool.cleanup()
        original=S._runtime_fingerprint
        with patch.object(S,'_runtime_fingerprint',side_effect=lambda root:original(root)+':changed-runtime'):
            second=self.check('import os; from pathlib import Path; assert Path(os.environ["MODOT_TEST_ENV"],"memo").read_text()=="ready"; print("RECHECKED")',environment_id=ident)
        self.assertTrue(second.get('ok'),second)
        self.assertEqual(second['process']['environmentId'],ident)
        self.assertFalse(second['process']['timingsMs']['runtimeReused'])
        self.assertFalse(second.get('reused',False),'old successful receipt cannot substitute for changed runtime')

    def test_runtime_fingerprint_detects_same_size_preserved_timestamp(self):
        import os
        runtime=self.root/'changed-runtime';runtime.mkdir();file=runtime/'lib.py';file.write_text('one')
        first=S._runtime_fingerprint(runtime);stamp=file.stat()
        file.write_text('two');os.utime(file,ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
        # Restarted controllers cannot rely on the old process's watch serial.
        S._runtime_signatures.pop(str(runtime.resolve()),None)
        self.assertNotEqual(S._runtime_fingerprint(runtime),first,'metadata alone aliases real runtime changes')

    def test_new_environment_failure_and_same_environment_retest_share_identity(self):
        from loop.executor_core import ExecutorCore
        self.session.task_input=dict(id='same-task',revision=1)
        core=ExecutorCore(self.session,self.execution_root)
        script='import os\nfrom pathlib import Path\np=Path(os.environ["MODOT_TEST_ENV"],"once")\nready=p.exists()\np.write_text("ready")\nassert ready,"FIRST_ONLY_FAILURE"\n'
        first=self.check(script,environment_id='new')
        self.assertFalse(first.get('ok'),first);first_action=f'{self.n:032x}'
        ident=first['process']['environmentId']
        second=self.check(script,environment_id=ident)
        self.assertTrue(second.get('ok'),second)
        self.assertEqual(first['checkKey'],second['checkKey'],'new is a request, not the real environment identity')
        for action,result,environment in [(first_action,first,'new'),(f'{self.n:032x}',second,ident)]:
            core.observe([dict(i=0,name='run_project_check',action_id=action,args=dict(resource_id=self.r['id'],
                argv=['python','-c',script],environment_id=environment))],{0:(result,0)})
        # Current L0 keeps failed observations without inventing delivery duties.
        self.assertEqual(core.read()['issues'], {})
        self.assertEqual(core.read()['checks'][first_action]['status'], 'failed')
        self.assertEqual(core.read()['checks'][f'{self.n:032x}']['status'], 'passed')

    def test_anonymous_check_cannot_reuse_a_named_environments_pass(self):
        script='import os; assert "MODOT_TEST_ENV" in os.environ'
        first=self.check(script,environment_id='new');self.assertTrue(first.get('ok'),first)
        second=self.check(script)
        self.assertFalse(second.get('ok'),second)
        self.assertFalse(second.get('reused',False))

    def test_check_observes_source_at_two_boundaries_not_every_validation(self):
        self._settle_git_watch()
        calls=[]
        original=W.git
        def git(ws,args,**kwargs):
            calls.append(args)
            return original(ws,args,**kwargs)
        with patch.object(W,'git',side_effect=git):
            out=self.check('from calc import add; assert add(3,1)==2; print("CONTRACT_OK")')
        self.assertTrue(out.get('ok'),out)
        statuses=[args for args in calls if 'status' in args]
        print('CHECK_GIT_BASELINE',json.dumps(dict(statusCalls=len(statuses),gitProcesses=len(calls),
            costs=out.get('operationCosts'),sandbox=out['process'].get('timingsMs')),ensure_ascii=False),flush=True)
        self.assertLessEqual(len(statuses),3,'full Git status repeated for mechanical sandbox validation')


if __name__=='__main__':unittest.main(verbosity=2)
