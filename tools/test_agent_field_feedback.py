"""Regression cases from the November 20 field report, using disposable projects."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from loop import change_history as H, code_service as C, projects, work_folders, workbench as W
from loop.executor_core import ExecutorCore
from loop import change_ranges, check_sessions, project_task_view, restorations
from loop.verification_workspace import finish_scope
from loop.tools import current_call, default_registry, reset_call, set_call
from tools import test_agent_code as fixtures
from tools.test_conversations import ConversationFixture


class FieldFeedbackTests(ConversationFixture, unittest.TestCase):
    setup_code = fixtures.AgentCodeTests.setup_code
    grant = fixtures.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        self.project = self.setup_code()
        # 本测试集专门覆盖 Dokan 隔离暂存/草稿交接语义，显式开启正交的 sandboxDraft 开关。
        from loop import permissions as _P
        _cur = _P.profile(self.t['id'])
        _P.change_preset(dict(sandboxDraft=True, expectedRevision=_cur['revision']), self.t['id'])
        self.session.task_input = dict(id=self.t['taskId'], revision=1)
        self.addCleanup(finish_scope, self.t['id'], 'task:' + self.t['taskId'])
        self.start_run()

    def start_run(self, *, native=True):
        run_id = uuid4().hex
        token = set_call(dict(sessionId=self.t['id'], runId=run_id, role='executor',
                              actionId=uuid4().hex, nativeExecutor=native, logicalTaskId=self.t['taskId']))
        self.addCleanup(reset_call, token)
        self.addCleanup(project_task_view.settle, self.t['id'], run_id, 'paused')

    def publish(self, paths):
        receipt, = project_task_view.settle(self.t['id'], current_call()['runId'], 'success')
        self.assertEqual((receipt['state'], receipt['paths']), ('published', paths), receipt)
        return receipt

    def invoke(self, op, **kw):
        return C.invoke(self.execution_root, op, self.r['id'], **kw)

    def plain_folder(self):
        folder = self.root / '季度 资料'
        folder.mkdir()
        (folder / 'numbers.txt').write_bytes(b'3\n4\n5\n')
        route = '/api/v2/projects/' + self.p['id'] + '/resources'
        _, self.r = W.handle('POST', route, {}, dict(path=str(folder), kind='code'), self.sv)
        self.grant(permission='read', write=False, execute=True, confirm=True)
        projects.set_scope(self.t['id'], dict(projectId=self.p['id'], resourceIds=[self.r['id']]), self.sv)
        projects.snapshot(self.t['id'])
        return folder

    @unittest.skipUnless(os.name == 'nt', 'Windows project terminal')
    def test_live_project_shell_reads_the_original_folder_without_a_project_snapshot(self):
        from loop import permissions, project_shell

        session = self.t['id']
        permissions.change_preset(dict(mode='full', expectedRevision=permissions.profile(session)['revision'],
                                       confirm=True), session)
        self.addCleanup(reset_call, set_call(dict(current_call(), tool='run_project_shell')))
        with patch.dict(os.environ, HARNESS_DATA=str(self.root)):
            for kind in ('git', 'folder'):
                with self.subTest(kind=kind):
                    root = self.project if kind == 'git' else self.plain_folder()
                    self.grant(permission='read', write=True, execute=True, confirm=True)
                    projects.snapshot(session)
                    (root / 'marker.txt').write_bytes(b'live project')
                    argv = [sys.executable, '-c', "from pathlib import Path; print(Path('marker.txt').read_text())"]
                    with patch.object(W, 'check_source_state', side_effect=AssertionError('scanned live source')), \
                            patch.object(W, 'current_revision', side_effect=AssertionError('scanned live checkout')):
                        result = project_shell.run(self.execution_root, self.r['id'], argv, 15)
                    self.assertTrue(result['ok'], result)
                    self.assertEqual((result['output'].strip(), result['isolation']),
                                     ('live project', 'appcontainer-project-overlay'))
                    self.assertEqual(result['stagedFiles'], [])
                    process = W.process_record(result['processId'])
                    self.assertEqual(process['source']['sessionId'], session)
                    self.assertEqual(process['revision'], result['projectRevision'])

    @unittest.skipUnless(os.name == 'nt', 'Windows project terminal')
    def test_large_isolated_project_shell_reads_on_demand_in_every_preset(self):
        from loop import permissions, project_shell, verification_workspace

        folder = self.plain_folder()
        archive = folder / 'archive.bin'
        archive.write_bytes(b'x' * 1025)
        session = self.t['id']
        read = ['python', '-c', "from pathlib import Path; print(Path('numbers.txt').read_text().splitlines()[-1])"]
        with (patch.dict(os.environ, HARNESS_DATA=str(self.root)),
              patch.object(verification_workspace, 'MAX_RETAINED_BYTES', 1024),
              patch.object(W, 'check_source_state', side_effect=AssertionError('scanned the complete project'))):
            for mode, writable in [('ask', True), ('auto', True), ('full', False)]:
                with self.subTest(mode=mode, writable=writable):
                    permissions.change_preset(dict(mode=mode, expectedRevision=permissions.profile(session)['revision'],
                                                   confirm=True), session)
                    self.grant(permission='read', write=writable, execute=True, confirm=True)
                    projects.snapshot(session)
                    self.start_run()
                    result = project_shell.run(self.execution_root, self.r['id'], read, 15)
                    self.assertEqual((result['exitCode'], result['output'].strip()), (0, '5'), result)
                    self.assertEqual(result['isolation'], 'appcontainer-project-overlay')
                    self.assertEqual(result['stagedFiles'], [])
                    self.assertEqual(project_task_view.settle(session, current_call()['runId'], 'success'), [])
        self.assertEqual(archive.read_bytes(), b'x' * 1025)
        projects.set_scope(session, dict(projectId=self.p['id'], resourceIds=[]), self.sv)
        self.start_run()
        with patch.object(W, 'launch') as launch, self.assertRaises(W.Problem) as revoked:
            project_shell.run(self.execution_root, self.r['id'], read, 15)
        self.assertEqual(revoked.exception.code, 'resource_denied')
        launch.assert_not_called()

    def test_plain_folder_runs_isolated_argv_and_writable_script_without_git(self):
        folder = self.plain_folder()
        read = "from pathlib import Path; print(sum(map(int, Path('numbers.txt').read_text().split())))"
        with patch.object(W, 'safe_git', side_effect=AssertionError('ordinary checks invoked Git')):
            result = self.invoke('check', argv=['python', '-c', read], purpose='exploration')
            self.assertTrue(result.get('ok'), result)
            self.assertIn('12', C.output_page(self.t['id'], result['process']['id'])['text'])
            backend = 'appcontainer' if os.name == 'nt' else 'seatbelt' if sys.platform == 'darwin' else 'bubblewrap'
            self.assertEqual(result['process']['isolation'], backend + '-project-overlay')
            before = result['verification']['revision']
            modified_copy = self.invoke('check', script="from pathlib import Path; Path('numbers.txt').write_text('9'); assert False, 'case-failed'",
                                        writable_copy=True, expected_revision=before)
            self.assertEqual(modified_copy.get('verification', {}).get('status'), 'failed', modified_copy)
            self.assertEqual((folder/'numbers.txt').read_bytes(), b'3\n4\n5\n')
            # The overlay revision above identifies draft edits. An original-folder
            # version pins the bytes the check expects to read through that overlay.
            ws = dict(path=str(folder))
            source_revision = W.check_source_state(ws)['revision']
            (folder/'numbers.txt').write_bytes(b'9\n8\n7\n')
            stale = self.invoke('check', script=read, expected_revision=source_revision)
            self.assertEqual(stale.get('code'), 'revision_conflict', stale)
            self.assertNotIn('process', stale)
            current_source_revision = W.check_source_state(ws)['revision']
            self.assertNotEqual(current_source_revision, source_revision)
            fresh = self.invoke('check', script=read, expected_revision=current_source_revision)
            self.assertTrue(fresh.get('ok'), fresh)
            self.assertIn('24', C.output_page(self.t['id'], fresh['process']['id'])['text'])
        self.assertFalse((folder/'.git').exists())
        self.grant(permission='read', write=False, execute=False, confirm=True)
        denied = self.invoke('check', script=read)
        self.assertEqual(denied.get('code'), 'resource_denied')

    def test_plain_folder_capture_does_not_run_or_modify_source(self):
        folder = self.plain_folder()
        attempt = self.invoke('check', capture_changes=True, expected_revision='non-git',
                              script="from pathlib import Path; Path('numbers.txt').write_text('9')")
        self.assertFalse(attempt.get('ok'), attempt)
        self.assertNotIn('process', attempt)
        self.assertEqual((folder/'numbers.txt').read_bytes(), b'3\n4\n5\n')

    def test_plain_folder_cache_restarts_revalidate_content_and_watch_loss_fails_closed(self):
        folder = self.plain_folder()
        from loop import verification_workspace as pool
        ws = dict(path=str(folder))
        # This cache identifies an original source folder for checks without a task overlay.
        self.start_run(native=False)
        with patch.object(pool, 'fingerprint', wraps=pool.fingerprint) as hashed:
            self.assertTrue(self.invoke('inspect')['ok'])
            self.assertEqual(hashed.call_count, 0)
            version = self.invoke('inspect', include_check_revision=True)['checkRevision']
            self.assertEqual(W.check_source_state(ws)['revision'], version)
            if os.name == "nt":
                self.assertEqual(hashed.call_count, 1)
            calls = hashed.call_count
            W._folder_fingerprint.cache_clear()
            self.assertEqual(W.check_source_state(ws)['revision'], version)
            if os.name == "nt":
                self.assertEqual(hashed.call_count, 2)
            else:
                self.assertGreater(hashed.call_count, calls)
            saved = folder / 'scratch'
            saved.mkdir()
            note = saved/'input.txt'
            note.write_bytes(b'A')
            scratch_rev = W.check_source_state(ws)['revision']
            ts = note.stat()
            note.write_bytes(b'B')
            os.utime(note, ns=(ts.st_atime_ns, ts.st_mtime_ns))
            self.assertNotEqual(W.check_source_state(ws)['revision'], scratch_rev)
            self.assertEqual(self.invoke('check', script="print(1)", expected_revision=version)['code'], 'revision_conflict')
        with patch('loop.directory_generation.generation', return_value=None):
            old = self.invoke('check', script="print(1)", expected_revision=version)
            self.assertEqual(old['code'], 'folder_version_unavailable' if os.name == 'nt' else 'revision_conflict', old)
            self.assertNotIn('process', old)

    @unittest.skipUnless(os.name == "posix", "POSIX directory checks without a continuous watch")
    def test_plain_folder_without_draft_runs_the_current_input(self):
        from loop import permissions
        session = self.t['id']
        permissions.change_preset(dict(sandboxDraft=False, expectedRevision=permissions.profile(session)['revision']), session)
        folder = self.plain_folder()
        version = self.invoke("inspect", include_check_revision=True)["checkRevision"]
        run = self.invoke("check", script="print(open('numbers.txt').read())", expected_revision=version)
        self.assertTrue(run.get("ok"), run)
        self.assertEqual(run["verification"]["revision"], version)
        self.assertIn("3\n4\n5", C.output_page(session, run["process"]["id"])["text"])
        (folder / "numbers.txt").write_bytes(b"5\n6\n7\n")
        stale = self.invoke("check", script="print(1)", expected_revision=version)
        self.assertEqual(stale["code"], "revision_conflict")
        self.assertNotIn("process", stale)

    def test_plain_folder_write_only_finish_does_not_fingerprint_the_tree(self):
        folder = self.plain_folder()
        self.grant(permission='read', write=True, execute=False, confirm=True)
        projects.snapshot(self.t['id'])
        edited = self.invoke('write', relative_path='numbers.txt',
                             expected_revision=W.digest((folder/'numbers.txt').read_bytes()), text='11\n')
        self.assertTrue(edited.get('ok'), edited)
        op = C.operations(self.t['id'])['operations'][-1]
        with patch('loop.verification_workspace.fingerprint', side_effect=AssertionError('write-only finish scanned tree')):
            row = C.executor_verification(self.t['id'], op['source']['runId'])['resources'][0]
        self.assertEqual((row['revision'], row['status'], row['checks']),
                         (edited['projectRevision'], 'unverified', []))
        self.assertEqual((folder / 'numbers.txt').read_bytes(), b'3\n4\n5\n')

    def test_plain_folder_preparing_join_observes_changes_without_git(self):
        import threading
        from loop import directory_changes
        from loop.tools import current_call
        folder = self.plain_folder()
        if directory_changes.source_generation(folder) is None:
            self.skipTest("continuous filesystem observation unavailable")
        ready, proceed = threading.Event(), threading.Event()
        invoke = C.invoke
        def hold(*pos, **kw):
            ready.set()
            if not proceed.wait(8):
                raise AssertionError('preparation was never released')
            return invoke(*pos, **kw)
        context = dict(current_call(), tool='run_project_check', demandRevision=1)
        args = dict(resource_id=self.r['id'], script="print('ok')", purpose='exploration', yield_time_ms=0)
        def start():
            return check_sessions.start(self.execution_root, dict(context, actionId=uuid4().hex),
                                        args, self.session.dir)
        owners = []
        with patch.object(W, 'safe_git', side_effect=AssertionError('ordinary preparation invoked Git')), \
                patch.object(C, 'invoke', side_effect=hold):
            try:
                first = start()
                owners.append(first['operationId'])
                self.assertTrue(ready.wait(3))
                joined = start()
                if joined['operationId'] not in owners:
                    owners.append(joined['operationId'])
                self.assertEqual(joined['operationId'], first['operationId'])
                self.assertTrue(joined['reused'])
                path = folder / 'numbers.txt'
                old = path.stat()
                path.write_bytes(b'9\n8\n7\n')
                os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
                changed = start()
                owners.append(changed['operationId'])
                self.assertNotEqual(changed['operationId'], first['operationId'])
            finally:
                proceed.set()
                for operation_id in set(owners):
                    end = check_sessions.query(self.execution_root, context, dict(resource_id=self.r['id'],
                                               operation_id=operation_id, wait_ms=15000))
                    self.assertEqual(end['execution']['exitCode'], 0, end)

    def test_missing_command_returns_unstarted_receipt(self):
        folder = self.plain_folder()
        result = self.invoke('check', argv=['modot-fixture-missing-program.exe'], purpose='exploration')
        self.assertEqual(result.get('code'), 'command_not_found', result)
        self.assertEqual(result['verification']['status'], 'blocked')
        self.assertFalse(result['execution']['executed'])
        self.assertNotIn('process', result)
        self.assertFalse((folder/'.git').exists())

    def test_present_host_utility_without_an_isolated_runtime_does_not_launch(self):
        import shutil
        self.plain_folder()
        name = 'modot-fixture-host-only.exe'
        binary = self.root / name
        binary.write_bytes(b'test fixture')
        original = shutil.which
        with patch('loop.safe_executor.shutil.which',
                   side_effect=lambda cmd, *a, **kw: str(binary) if cmd == name else original(cmd, *a, **kw)):
            result = self.invoke('check', argv=[name], purpose='exploration')
        self.assertEqual(result.get('code'), 'unsupported_runtime', result)
        self.assertFalse(result['execution']['executed'])
        self.assertIsNone(result['execution']['exitCode'])
        self.assertNotIn('process', result)

    def test_plain_folder_restore_checks_original_bytes_and_user_edits(self):
        folder = self.plain_folder()
        self.grant(permission='read', write=True, execute=True, confirm=True)
        projects.snapshot(self.t['id'])
        path = folder / 'numbers.txt'
        original = path.read_bytes()
        def change():
            edited = self.invoke('write', relative_path=path.name, expected_revision=W.digest(original),
                                 text='5\n4\n3\n')
            self.assertTrue(edited.get('staged'), edited)
            self.assertEqual(path.read_bytes(), original)
            receipt = self.publish([path.name])
            self.assertEqual(path.read_bytes(), b'5\n4\n3\n')
            return '/' + self.t['id'] + '/project-work/rollbacks/' + receipt['rollbackId']
        rollback = change()
        status, denied = self.call('POST', rollback, dict(action='rollback'))
        self.assertEqual((status, denied['code']), (400, 'invalid_action'), denied)
        self.assertEqual(path.read_bytes(), b'5\n4\n3\n')
        status, restored = self.call('POST', rollback, dict(action='rollback', confirm=True))
        self.assertEqual((status, restored['state'], restored['paths']),
                         (200, 'rolled_back', [path.name]), restored)
        self.assertEqual(path.read_bytes(), original)
        self.start_run()
        rollback = change()
        path.write_bytes(b'user edit\n')
        status, conflict = self.call('POST', rollback, dict(action='rollback', confirm=True))
        self.assertEqual((status, conflict['code']), (409, 'revision_conflict'), conflict)
        self.assertEqual(path.read_bytes(), b'user edit\n')
        self.assertFalse((folder/'.git').exists())

    def test_default_project_outside_dev_checkout_and_old_paths_preserved(self):
        with tempfile.TemporaryDirectory() as user_data, patch.object(W.P, 'app_root', return_value=self.root), \
                patch.dict(os.environ, HARNESS_USER_DATA=user_data):
            previous = self.r['path']
            p = projects.route('POST', ['projects'], dict(name='fresh', createFolder=True))[1]
            workspace = Path(p['resources'][p['folderResourceId']]['path'])
            self.assertFalse(workspace.is_relative_to(self.root))
            self.assertTrue(workspace.is_relative_to(Path(user_data)))
            self.assertEqual(W.local_writer_root(workspace), workspace)
            self.assertEqual(projects.scope(self.t['id'])['resources'][0]['path'], previous)

    def test_reading_git_in_a_scoped_subdirectory_does_not_advertise_outer_revision(self):
        nested = self.project / 'subdir'
        nested.mkdir()
        _, resource = W.handle('POST', '/api/v2/projects/' + self.p['id'] + '/resources', {},
                               dict(path=str(nested), kind='code'), self.sv)
        project_path = '/api/v2/projects/' + self.p['id'] + '/resources/' + resource['id'] + '/permission'
        W.handle('POST', project_path, {}, dict(permission='read', write=True, execute=True, confirm=True), self.sv)
        projects.set_scope(self.t['id'], dict(projectId=self.p['id'], resourceIds=[resource['id']]), self.sv)
        projects.snapshot(self.t['id'])
        value = C.invoke(self.execution_root, 'inspect', resource['id'])
        self.assertTrue(value['ok'])
        self.assertFalse(value['git']['available'])
        self.assertIsNone(value['git'].get('branch'))
        self.assertEqual(C.invoke(self.execution_root, 'initialize', resource['id'],
                                  branch='agent/probe', expected_revision='non-git')['code'], 'repository_root_required')
        # Monorepo subdirectory can still write files without hitting repository_root_required.
        created = C.invoke(self.execution_root, 'write', resource['id'],
                           relative_path='note.txt', text='subdir write ok\n', create=True)
        self.assertTrue(created.get('ok'), created)
        inspected = C.invoke(self.execution_root, 'inspect', resource['id'], relative_path='note.txt')
        self.assertEqual(inspected.get('text'), 'subdir write ok\n')

    def test_check_start_preserves_denial_and_still_honors_an_actual_stop(self):
        from loop.tools import current_call
        self.grant(permission='read', execute=False, write=False, confirm=True)
        for cancelled, expected in ((False, 'resource_denied'), (True, 'cancelled')):
            job = check_sessions.Job(self.execution_root, current_call(),
                                     dict(resource_id=self.r['id'], script="print('check')"),
                                     self.session.dir, uuid4().hex)
            if cancelled:
                job.cancel.set()
            job.run()
            self.assertEqual(job.result.get('code'), expected, job.result)
            self.assertIsNone(job.process)

    def test_isolated_checks_on_protected_branch_and_source_writeback_gate(self):
        original = (self.project/'calc.py').read_bytes()
        script = "from pathlib import Path; assert Path('calc.py').is_file(); print('scope-probe')"
        for writable in (False, True):
            with self.subTest(writable=writable):
                result = self.invoke('check', purpose='exploration', writable_copy=writable,
                                     script=script + ("; Path('calc.py').write_text('copy only')" if writable else ''))
                self.assertTrue(result.get('ok'), result)
                self.assertEqual(result['process']['exitCode'], 0)
                self.assertEqual((self.project/'calc.py').read_bytes(), original)
        captured = self.invoke('check', argv=['python', '-c', script + "; Path('calc.py').write_text('captured')"],
                               capture_changes=True, expected_revision=W.current_revision(self.ws))
        self.assertEqual(captured['process']['exitCode'], 0, captured)
        self.assertEqual((self.project / 'calc.py').read_bytes(), original)
        candidate = self.invoke('inspect', relative_path='calc.py')
        self.assertEqual(candidate['text'], 'captured')
        written = self.invoke('write', relative_path='calc.py', text='override',
                              expected_revision=candidate['revision'])
        self.assertTrue(written.get('staged'), written)
        self.assertEqual((self.project / 'calc.py').read_bytes(), original)
        self.publish(['calc.py'])
        self.assertEqual((self.project / 'calc.py').read_bytes(), b'override')
        self.assertEqual(W.git_status(self.ws)['branch'], 'master')
        self.grant(permission='read', write=True, execute=False, confirm=True)
        self.assertEqual(self.invoke('check', script=script)['code'], 'resource_denied')

    def test_branch_validates_before_history_and_preserves_dirty_files_and_index(self):
        modified = self.project/'calc.py'
        modified.write_bytes(b'user staged\n')
        W.safe_git(self.ws, ['add', 'calc.py'])
        modified.write_bytes(b'user unstaged\n')
        staged = W.safe_git(self.ws, ['show', ':calc.py']).stdout
        head = W.git_status(self.ws)['head']
        revision = W.current_revision(self.ws)
        with patch.object(H, 'MAX_SOURCE_BYTES', 1):
            self.assertEqual(self.invoke('branch', branch='master', expected_revision=revision)['code'], 'invalid_branch')
            self.assertEqual(self.invoke('branch', branch='agent/probe', expected_revision='0')['code'], 'revision_conflict')
            result = self.invoke('branch', branch='agent/probe', expected_revision=revision)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['git']['branch'], 'agent/probe')
        self.assertEqual(result['git']['head'], head)
        self.assertEqual(modified.read_bytes(), b'user unstaged\n')
        self.assertEqual(W.safe_git(self.ws, ['show', ':calc.py']).stdout, staged)
        self.assertEqual(H.detail(self.t['id'], result['changeId'])['files'], [])
        with H.database() as db:
            self.assertFalse(db.execute('SELECT 1 FROM run_baselines WHERE thread=?', (self.t['id'],)).fetchone())
        write = self.invoke('write', relative_path='new.txt', create=True, text='after branch')
        self.assertTrue(write.get('staged'), write)
        created = self.project / 'new.txt'
        self.assertFalse(created.exists())
        delivery = self.publish(['new.txt'])
        self.assertEqual(H.detail(self.t['id'], delivery['changeId'])['files'][0]['path'], 'new.txt')
        self.assertEqual(created.read_bytes(), b'after branch')
        self.assertEqual(modified.read_bytes(), b'user unstaged\n')
        self.assertEqual(W.safe_git(self.ws, ['show', ':calc.py']).stdout, staged)

    def test_bad_keywords_are_structured_at_the_registered_tools(self):
        registry = default_registry(self.execution_root)
        ExecutorCore(self.session, self.execution_root).install(registry)
        cases = [('read_check_queue', {'resource_id': self.r['id']}),
                 ('prepare_file_restoration', {'relative_path':'calc.py'}),
                 ('record_delivery_evidence', {'resource_id': self.r['id']}),
                 ('test_workroom', {'resource_id':self.r['id'], 'script':'print(1)'}),
                 ('read_artifact', {'view':'disk'})]
        for name, args in cases:
            with self.subTest(name=name):
                tool = registry.get(name)
                result = tool(args)
                self.assertEqual(result.get('code'), 'invalid_arguments', result)
                self.assertEqual(set(result['allowedParameters']), set(tool.parameters['properties']))
        self.assertTrue(registry.get('read_check_queue')({})['ok'])
        history = registry.get('read_code_history')
        malformed = history(dict(target=dict(sourceKind='operation', id='abc'), resource_id=self.r['id']))
        self.assertEqual(malformed['unknownParameters'], ['resource_id'])
        written = self.invoke('branch', branch='agent/history', expected_revision=W.current_revision(self.ws))
        self.assertTrue(history(dict(target=dict(sourceKind='operation', id=written['changeId'])))['ok'])

    def test_missing_artifact_and_rejected_path_report_only_observed_facts(self):
        from loop import artifacts
        with self.assertRaises(W.Problem) as missing:
            artifacts.artifact(self.t['id'], uuid4().hex)
        self.assertEqual(missing.exception.code, 'not_found')
        self.assertIn('未找到', str(missing.exception))
        for relative, message in (('../outside', '相对路径'), ('.git/HEAD', 'Git 元数据')):
            with self.subTest(relative=relative), self.assertRaises(W.Problem) as denied:
                W.file_path(self.ws, relative)
            self.assertEqual(denied.exception.code, 'invalid_path')
            self.assertIn(message, str(denied.exception))

    def test_first_write_in_real_66_mib_project_retains_exact_bytes(self):
        for index in range(33):
            (self.project / ('body-%02d.txt' % index)).write_bytes(bytes([65 + index % 26]) * (2 * 1024 * 1024))
        branch = self.invoke('branch', branch='agent/large', expected_revision=W.current_revision(self.ws))
        self.assertTrue(branch['ok'], branch)
        self.assertEqual(H.detail(self.t['id'], branch['changeId'])['files'], [])
        original = (self.project / 'calc.py').read_bytes()
        write = self.invoke('write', relative_path='calc.py', text='probe', expected_revision=W.digest(original))
        self.assertTrue(write.get('staged'), write)
        self.assertEqual((self.project / 'calc.py').read_bytes(), original)
        delivery = self.publish(['calc.py'])
        self.assertEqual((self.project / 'calc.py').read_bytes(), b'probe')
        change = H.authorized_record(self.t['id'], delivery['changeId'])
        self.assertEqual([file['path'] for file in change['files']], ['calc.py'])
        self.assertEqual(H.raw_content(change['files'][0]['before']), original)
        self.assertEqual(H.raw_content(change['files'][0]['after']), b'probe')

    def test_first_write_requires_only_its_target_when_source_snapshot_exceeds_limit(self):
        target = self.project / 'calc.py'
        original = target.read_bytes()
        self.assertTrue(self.invoke('branch', branch='agent/limited', expected_revision=W.current_revision(self.ws))['ok'])
        with patch.object(H, 'MAX_SOURCE_BYTES', len(original)):
            result = self.invoke('write', relative_path='calc.py', text='point edit', expected_revision=W.digest(original))
            self.assertTrue(result.get('staged'), result)
            self.assertEqual(target.read_bytes(), original)
            delivery = self.publish(['calc.py'])
        change = H.authorized_record(self.t['id'], delivery['changeId'])
        self.assertEqual([file['path'] for file in change['files']], ['calc.py'])
        self.assertEqual(H.raw_content(change['files'][0]['before']), original)
        self.assertEqual(H.raw_content(change['files'][0]['after']), b'point edit')
        self.assertEqual(target.read_bytes(), b'point edit')

    @unittest.skipUnless(os.name == "nt", "Windows exclusive byte recovery")
    def test_scoped_history_cas_keeps_user_edits_and_restores_with_explicit_approval(self):
        # Exercise the operation-based restoration contract for direct-write records.
        self.start_run(native=False)
        ident = self.t['id']
        target = self.project / 'calc.py'
        other = self.project / 'check.py'
        target.write_bytes(b'# staged calc\r\n')
        other.write_bytes(b'# staged check\r\n')
        W.safe_git(self.ws, ['add', 'calc.py', 'check.py'])
        staged = W.safe_git(self.ws, ['ls-files', '--stage']).stdout
        original = b'\xef\xbb\xbf# human first\r\nvalue = 1\r\n'
        target.write_bytes(original)
        other.write_bytes(b'# human check\r\n')
        branch = self.invoke('branch', branch='agent/scoped', expected_revision=W.current_revision(self.ws))
        self.assertTrue(branch['ok'], branch)

        def edit(before, old_text, new_text):
            return self.invoke('edit', relative_path='calc.py', expected_revision=W.digest(before),
                               old_text=old_text, new_text=new_text)

        save = W.save_bytes

        def competing_write(*args):
            target.write_bytes(b'# same-file external edit\n')
            return save(*args)

        with patch.object(H, "MAX_SOURCE_BYTES", len(original)), patch.object(W, "save_bytes", side_effect=competing_write):
            conflict = edit(original, 'value = 1', 'value = 2')
        self.assertEqual(conflict['code'], 'revision_conflict')
        self.assertEqual(target.read_bytes(), b'# same-file external edit\n')
        self.assertIsNone(H.detail(ident, conflict['changeId'])['after'])
        target.write_bytes(original)

        with patch.object(H, "MAX_SOURCE_BYTES", len(original)):
            first = edit(original, 'value = 1', 'value = 2')
        self.assertTrue(first['ok'], first)
        middle = original.replace(b'value = 1', b'value = 2')
        self.assertEqual(target.read_bytes(), middle)
        self.assertEqual(self.invoke('undo', source_operation_id=first['operationId'])['code'],
                         'project_baseline_unavailable')

        other.write_bytes(b'# later unrelated human edit\r\n')
        run_id = uuid4().hex
        second_turn = set_call(dict(sessionId=ident, runId=run_id, role='executor',
                                    actionId=uuid4().hex, logicalTaskId=self.t['taskId']))
        self.addCleanup(reset_call, second_turn)
        with patch.object(H, "MAX_SOURCE_BYTES", len(original)):
            second = edit(middle, 'value = 2', 'value = 3')
        self.assertTrue(second['ok'], second)
        latest = middle.replace(b'value = 2', b'value = 3')
        for scope, expected in [('run', middle), ('task', original)]:
            frame = change_ranges.materialize(ident, self.r['id'], scope, run_id)
            self.assertTrue(frame['incomplete'])
            self.assertEqual(frame['projectBaseline'], 'unavailable')
            self.assertEqual([f['path'] for f in frame['files']], ['calc.py'])
            self.assertEqual(H.raw_content(frame['files'][0]['before']), expected)
            self.assertEqual(H.raw_content(frame['files'][0]['after']), latest)

        plan = restorations.prepare(ident, second['operationId'])
        self.assertEqual(plan['workspaceComparison'], 'unavailable')
        self.assertEqual(restorations.baseline_page(ident, plan['id'], 0)['hash'], W.digest(middle))
        approval = dict(confirm=True, expectedPlanRevision=plan['planRevision'])
        with self.assertRaises(W.Problem) as needs_ack:
            restorations.approve(ident, plan['id'], approval)
        self.assertEqual(needs_ack.exception.code, 'project_advanced')
        restorations.approve(ident, plan['id'], dict(approval, acknowledgeProjectAdvance=True))
        restorations.route(ident, [plan['id'], 'revoke'], 'POST', {})
        self.assertEqual(self.invoke('restore', plan_id=plan['id'])['code'], 'authorization_required')
        self.assertEqual(target.read_bytes(), latest)

        plan = restorations.prepare(ident, second['operationId'])
        restorations.approve(ident, plan['id'], dict(confirm=True, expectedPlanRevision=plan['planRevision'],
                                                    acknowledgeProjectAdvance=True))
        self.grant(permission='read', execute=False, write=False, confirm=True)
        self.assertEqual(self.invoke('restore', plan_id=plan['id'])['code'], 'resource_denied')
        self.assertEqual(target.read_bytes(), latest)
        self.grant(permission='read', execute=True, write=True, confirm=True)
        projects.snapshot(ident)
        restored = self.invoke('restore', plan_id=plan['id'])
        self.assertTrue(restored['ok'], restored)
        self.assertEqual(target.read_bytes(), middle)
        self.assertEqual(other.read_bytes(), b'# later unrelated human edit\r\n')
        self.assertEqual(W.safe_git(self.ws, ['ls-files', '--stage']).stdout, staged)

    def test_after_image_is_the_verified_write_even_if_user_edits_after_the_commit(self):
        # Verified after-images on historical direct-write records are retained before saving.
        self.start_run(native=False)
        ident = self.t['id']
        target = self.project / 'calc.py'
        original = target.read_bytes()
        manual = b'# externally edited immediately after write\n'
        self.assertTrue(self.invoke('branch', branch='agent/after-image', expected_revision=W.current_revision(self.ws))['ok'])
        save = W.save_bytes

        def save_then_edit(*args):
            receipt = save(*args)
            target.write_bytes(manual)
            return receipt

        with patch.object(H, 'MAX_SOURCE_BYTES', len(original)), patch.object(W, 'save_bytes', side_effect=save_then_edit):
            written = self.invoke('write', relative_path='calc.py', text='verified write',
                                  expected_revision=W.digest(original))
        self.assertTrue(written['ok'], written)
        self.assertEqual(target.read_bytes(), manual)
        change = H.authorized_record(ident, written['changeId'])
        self.assertEqual(change['files'][0]['attribution'], 'verified_file_write')
        self.assertEqual(H.raw_content(change['files'][0]['after']), b'verified write')

    def test_listing_and_out_of_range_source_report_observed_facts(self):
        r = self.r['id']
        def listing():
            return projects.read_resource(self.t['id'], r, '.', confirm=True)
        before = listing()
        self.assertEqual(before['listingRevision'], listing()['listingRevision'])
        (self.project/'more.txt').write_text('visible')
        self.assertNotEqual(before['listingRevision'], listing()['listingRevision'])
        self.assertEqual(before['path'], '.')
        incoming = self.project / 'incoming'
        incoming.mkdir()
        empty = projects.read_resource(self.t['id'], r, 'incoming', confirm=True)
        for index in range(301):
            (incoming / f'record-{index}.txt').touch()
        populated = projects.read_resource(self.t['id'], r, 'incoming', confirm=True)
        self.assertEqual((len(empty['entries']), len(populated['entries'])), (0, 301))
        self.assertEqual((empty['resourceId'], empty['path']), (populated['resourceId'], populated['path']))
        self.assertNotEqual(empty['listingRevision'], populated['listingRevision'])
        page = self.invoke('inspect', relative_path='calc.py', line=99999)
        self.assertEqual((page['text'], page['hasMore'], page['requestedLine'], page['pastEndOfFile']),
                         ('', False, 99999, True))

    def test_code_child_and_integration_distinguish_host_from_independent_checkout(self):
        from loop import integrations, subtask_snapshot
        revision = W.current_revision(self.ws)
        def preflight():
            subtask_snapshot.preflight(self.ws, revision, scope=None, sealed=None, check=lambda: None)
        with patch.object(W.P, 'app_root', return_value=self.project):
            with self.assertRaises(W.Problem) as child:
                preflight()
            self.assertEqual(child.exception.code, 'protected_runtime')
            with self.assertRaises(W.Problem) as target:
                integrations.target(self.t['id'], self.r['id'], write=True)
            self.assertEqual(target.exception.code, 'protected_target')
        preflight()
        resource, _ = integrations.target(self.t['id'], self.r['id'], write=True)
        self.assertEqual(resource['id'], self.r['id'])
