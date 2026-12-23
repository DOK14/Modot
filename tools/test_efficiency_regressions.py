"""Real file/CAS regressions, distinct from model scheduling tests."""
import tempfile
import json
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from loop import code_service as C, safe_executor as S
from tools import test_agent_code
from tools.test_conversations import ConversationFixture
from loop.tools import set_call, reset_call


class OperationTests(ConversationFixture, TestCase):
    setup_code = test_agent_code.AgentCodeTests.setup_code
    grant = test_agent_code.AgentCodeTests.grant

    def setUp(self):
        super().setUp(cleanup_verification=True)

    def test_actual_appcontainer_reuse_resets_modified_and_added_files(self):
        import time
        from loop import verification_workspace as pool

        root = self.setup_code()
        C.W.safe_git(self.ws, ['switch', '-c', 'agent/reuse'])
        source = root / 'calc.py'
        original = source.read_bytes()
        run_id = 'a' * 32

        def owned_leases():
            return [lease for lease in pool._leases if tuple(lease['scope'][:2]) == (self.t['id'], run_id)
                    and lease['journal'].is_relative_to(self.root)]

        def wait_for_idle(lease):
            deadline = time.monotonic() + 5
            while lease['busy'] and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(lease['busy'], 'The fixture still owns a running check')

        cases = (
            ("from pathlib import Path;Path('calc.py').write_text('polluted');"
             "Path('debris.txt').write_text('output');"
             "assert Path('calc.py').read_text() == 'polluted';"
             "assert Path('debris.txt').read_text() == 'output';print('first-ok')",
             'Create intentional isolated source pollution'),
            ("from pathlib import Path;assert 'return a-b' in Path('calc.py').read_text();"
             "assert not Path('debris.txt').exists();print('second-ok')",
             'Verify workspace reset removes prior source pollution'),
        )
        with patch.dict(os.environ, HARNESS_SANDBOX_PYTHON_ROOT=str(Path(os.sys.executable).parent)):
            for index, (code, purpose) in enumerate(cases):
                token = set_call(dict(sessionId=self.t['id'], runId=run_id, actionId=f'{index:032x}', role='executor'))
                try:
                    result = C.invoke(self.execution_root, 'check', self.r['id'], argv=['python', '-c', code],
                                      timeout=20, scope_reason=purpose, writable_copy=True)
                finally:
                    reset_call(token)
                self.assertTrue(result['ok'], result)
                self.assertEqual(result['process']['timingsMs']['workspaceReused'], bool(index))
                lease, = owned_leases()
                wait_for_idle(lease)
                self.assertEqual(source.read_bytes(), original)
                self.assertFalse((root / 'debris.txt').exists())

    def test_atomic_batch_one_receipt_and_failed_batch_has_no_history(self):
        root = self.setup_code()
        C.W.safe_git(self.ws, ['switch', '-c', 'agent/atomic'])
        p = root / 'calc.py'
        p.write_bytes(b'\xef\xbb\xbfalpha = 1\r\nbeta = 2\r\ngamma = 3\r\n')
        token = set_call(dict(sessionId=self.t['id'], runId='a'*32, actionId='b'*32, role='executor'))
        self.addCleanup(reset_call, token)
        def edit(edits, version=None):
            return C.invoke(self.execution_root, 'edit', self.r['id'], relative_path='calc.py',
                            expected_revision=version or C.W.digest(p.read_bytes()), edits=edits)
        original = p.read_bytes()
        failed = edit([dict(old_text='alpha = 1', new_text='a=10'), dict(old_text='a', new_text='x')])
        self.assertFalse(failed['ok'])
        self.assertEqual(p.read_bytes(), original)
        self.assertNotIn('changeId', failed)
        good = edit([dict(old_text='alpha = 1', new_text='a=10'), dict(old_text='beta = 2', new_text='b=20')])
        self.assertTrue(good['ok'], good)
        self.assertEqual(p.read_bytes(), b'\xef\xbb\xbfa=10\r\nb=20\r\ngamma = 3\r\n')
        backup = json.loads((C.W.home()/'code-backups'/(good['backupId']+'.json')).read_text())
        import base64
        self.assertEqual(base64.b64decode(backup['original']), original)
        self.assertEqual(edit([dict(old_text='gamma = 3', new_text='g=30')], C.W.digest(original))['code'], 'revision_conflict')

    def test_git_filter_include_change_invalidates_operation_observation(self):
        root = self.setup_code()
        include = self.root / 'filter-config'
        include.write_text('[filter "probe"]\n clean = old-command\n', encoding='utf8')
        C.W.git(self.ws, ['config', 'include.path', str(include)])
        calls = []
        original = C.W.git
        def git(ws, args, **kw):
            calls.append(args)
            return original(ws, args, **kw)
        with patch.object(C.W, 'git', side_effect=git), C.W.git_observation.operation():
            C.W.safe_git(self.ws, ['rev-parse','HEAD'])
            C.W.safe_git(self.ws, ['rev-parse','HEAD'])
            include.write_text('[filter "different"]\n process = new-command\n', encoding='utf8')
            C.W.safe_git(self.ws, ['rev-parse','HEAD'])
        queries = [args for args in calls if args[:1]==['config']]
        self.assertEqual(len(queries), 4)
        self.assertIn('filter.different.process=', calls[-1])

    def test_filter_config_changed_during_first_observation_is_not_cached_as_current(self):
        self.setup_code()
        include=self.root/'filter-race'
        include.write_text('[filter "old"]\n clean = old-command\n',encoding='utf8')
        C.W.git(self.ws,['config','include.path',str(include)])
        calls=[];original=C.W.git;changed=False
        def git(ws,args,**kw):
            nonlocal changed
            calls.append(args)
            result=original(ws,args,**kw)
            if args[:1]==['config'] and not changed:
                changed=True;include.write_text('[filter "new"]\n process = new-command\n',encoding='utf8')
            return result
        with patch.object(C.W,'git',side_effect=git), C.W.git_observation.operation():
            C.W.safe_git(self.ws,['rev-parse','HEAD'])
            C.W.safe_git(self.ws,['rev-parse','HEAD'])
        self.assertTrue(any('filter.new.process=' in args for args in calls))

    def test_explicit_entry_replacement_keeps_failure_and_requires_equivalent_scope(self):
        from loop.executor_core import ExecutorCore
        self.setup_code()
        revision = C.W.current_revision(self.ws)
        self.session.run_id = C.W.RT.register(self.session.dir, os.getpid())['run_id']
        self.session.task_input = dict(id='task', revision=1)
        core = ExecutorCore(self.session, self.execution_root)
        token = set_call(dict(sessionId=self.t['id'], runId=self.session.run_id, actionId='replace', role='executor'))
        self.addCleanup(reset_call, token)

        def record(ident, argv, status, **extra):
            core.state['checks'][ident] = dict(runId=self.session.run_id, resourceId=self.r['id'])
            C.record(self.t['id'], dict(id=ident, resourceId=self.r['id'], workspaceId=self.ws['id'],
                operation='check', beforeRevision=revision, state='completed',
                source=dict(runId=self.session.run_id,role='executor',actionId=ident),
                target=dict(argv=argv,environment=C.check_environment()),
                result=dict(verification=dict(status=status),**extra)))
        record('wrong', ['python', '-m', 'django', 'test', 'constraints', '--settings=test_sqlite'],
               'failed', environmentBlocker='missing_dependency')
        for ident, command in (
            ('different-settings', ['python', 'tests/runtests.py', 'constraints', '--settings=test_postgres']),
            ('unrelated-suite', ['python', 'tests/runtests.py', 'other', '--settings=test_sqlite']),
        ):
            with self.subTest(replacement=ident):
                record(ident, command, 'passed')
                with self.assertRaises(C.W.Problem) as denied:
                    core.replace_entry('wrong', ident, 'Check whether this is the same scope')
                self.assertEqual(denied.exception.code, 'check_replacement_denied')
                self.assertNotIn('entryReplacement', C.operation(self.t['id'], 'wrong'))

        record('right', ['python', 'tests/runtests.py', 'constraints', '--settings', 'test_sqlite', '-v', '2'],
               'passed')
        result = core.replace_entry('wrong', 'right', 'Same settings and constraints suite through its supported runner')
        self.assertTrue(result['originalFailureRetained'])
        failed = C.operation(self.t['id'], 'wrong')
        self.assertEqual(failed['result']['verification']['status'], 'failed')
        self.assertEqual(failed['entryReplacement']['operationId'], 'right')
        self.assertEqual(C.executor_verification(self.t['id'], self.session.run_id)['status'], 'checked')


class AtomicEditsTests(TestCase):
    def test_three_hunks_use_original_ranges_and_preserve_bom_crlf(self):
        raw = b'\xef\xbb\xbfalpha = 1\r\nbeta = 2\r\ngamma = 3\r\n'
        self.assertEqual(C.edit_hunks(raw, [dict(old_text='alpha = 1', new_text='beta = 2'),
            dict(old_text='beta = 2', new_text='beta = 20'),
            dict(old_text='gamma = 3', new_text='gamma = 30')]),
            b'\xef\xbb\xbfbeta = 2\r\nbeta = 20\r\ngamma = 30\r\n')

    def test_ambiguous_or_overlapping_batch_is_rejected(self):
        for edits in ([dict(old_text='a', new_text='x')],
                      [dict(old_text='aba', new_text='x'), dict(old_text='ba', new_text='y')]):
            with self.assertRaises(C.W.Problem):
                C.edit_hunks(b'aba', edits)


class RuntimeDataTests(TestCase):
    def test_same_unhealthy_runtime_is_not_copied_again_until_dependencies_change(self):
        with tempfile.TemporaryDirectory() as root:
            error=C.W.Problem('sandbox_runtime','deterministic missing dependency',503)
            error.deterministic_runtime_health=True
            with patch.object(S,'_python_cache',{}),patch.object(S,'_runtime_fingerprint',return_value='old') as version, \
                 patch.object(S,'_copy') as copy,patch.object(S,'_bootstrap_python'),patch.object(S,'_acl'), \
                 patch.object(S,'_health_python',side_effect=error),patch.object(S,'_python_failures',{},create=True):
                for _ in range(2):
                    with self.assertRaises(C.W.Problem):S._shared_python(Path(root),False)
                self.assertEqual(copy.call_count,1)
                version.return_value='new'
                with self.assertRaises(C.W.Problem):S._shared_python(Path(root),False)
                self.assertEqual(copy.call_count,2)

    def test_environment_receipt_changes_when_runtime_dependency_changes(self):
        with tempfile.TemporaryDirectory() as root:
            app=Path(root)/'app';runtime=app/'desktop/python';(runtime/'Lib').mkdir(parents=True)
            (runtime/'python.exe').write_bytes(b'fixture')
            dependency=runtime/'Lib/dependency.py';dependency.write_text('VERSION=1')
            with patch.object(C.W.P,'app_root',return_value=app):
                before=C.check_environment();dependency.write_text('VERSION=2')
                self.assertNotEqual(C.check_environment(),before)

    def test_bad_runtime_cache_is_quarantined_without_deleting_a_possible_active_reader(self):
        with tempfile.TemporaryDirectory() as root:
            runtime=Path(root)/'source';runtime.mkdir()
            cached=Path(root)/'old/python';(cached/'Lib').mkdir(parents=True)
            (cached/'Lib/ssl.py').write_text('damaged')
            key=(runtime,False,'fingerprint')
            def copy(source,target,**kw):
                (target/'Lib').mkdir(parents=True)
                (target/'Lib/ssl.py').write_text('healthy')
            with patch.object(S,'_python_cache',{key:(cached,{'Lib/ssl.py':'old-digest'})}), \
                 patch.object(S,'_runtime_fingerprint',return_value='fingerprint'), \
                 patch.object(S,'_acl'),patch.object(S,'_copy',side_effect=copy), \
                 patch.object(S,'_health_python',return_value={}),patch.object(S.atexit,'register'), \
                 patch.object(S,'_remove') as remove:
                result=S._shared_python(runtime,False)
                self.addCleanup(S._remove,result.parent)
                self.assertNotEqual(result,cached)
                remove.assert_not_called()
                self.assertTrue((cached/'Lib/ssl.py').is_file())
            # The generated healthy fixture is ours; explicit safe removal validates its Temp parent.

    def test_public_python_ssl_data_copied_but_project_pem_and_private_keys_are_not(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / 'src'
            (source / 'Lib').mkdir(parents=True)
            (source / 'Lib/ssl.py').write_text('# public module', encoding='utf8')
            (source / 'Lib/codex-rejected-cas.pem').write_text(
                '-----BEGIN TRUSTED CERTIFICATE-----\nYWJj\n-----END TRUSTED CERTIFICATE-----\n', encoding='ascii')
            (source / 'Lib/private.pem').write_text('-----BEGIN PRIVATE KEY-----\nsecret', encoding='ascii')
            for trusted in (False, True):
                target = Path(root) / str(trusted)
                S._copy(source, target, trusted=trusted, public_data=trusted)
                self.assertEqual((target / 'Lib/codex-rejected-cas.pem').exists(), trusted)
                self.assertFalse((target / 'Lib/private.pem').exists())


class CompletionAndEvidenceTests(TestCase):
    def test_native_l0_summary_and_final_reply_keep_stale_check_pending(self):
        from loop import execution_policy as E, working_context
        from loop.native_entry import NativeEntry
        from loop.provider import MockProvider
        from loop.tools import default_registry

        fixture = OperationTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        root = fixture.setup_code()
        session = fixture.session
        session.run_id = C.W.RT.register(session.dir, os.getpid())['run_id']
        session.task_input = dict(id='current-task', revision=1, kind='new')
        E.begin(session, E.defaults(), fixture.execution_root, entry='native_l0')
        ident = fixture.t['id']
        old_revision = C.W.current_revision(fixture.ws)
        C.record(ident, dict(id='previous-pass', resourceId=fixture.r['id'], workspaceId=fixture.ws['id'],
            operation='check', beforeRevision=old_revision, state='completed',
            source=dict(runId=session.run_id, role='executor', actionId='previous-pass'),
            target=dict(argv=['python', 'check.py'], environment=C.check_environment()),
            result=dict(verification=dict(status='passed'))))
        self.assertEqual(C.executor_verification(ident, session.run_id)['status'], 'checked')
        with (root / 'calc.py').open('a', encoding='utf8') as source:
            source.write('\n# Changed after the passing check.\n')
        self.assertNotEqual(C.W.current_revision(fixture.ws), old_revision)

        goal = 'Check the current code'
        summary = 'Implementation changed; the current version still needs a check.'
        final = 'The code changed and still needs reverification.'
        provider = MockProvider([
            dict(tool='record_working_summary', args=dict(summary=summary, sources=['calc.py'])),
            dict(text=final),
        ])
        registry = default_registry(fixture.execution_root)
        entry = NativeEntry(session, fixture.execution_root, lambda: False)
        try:
            system, fragments, _, _ = entry.prepare(
                registry, 'Validate the current version', 'Validate the current version',
                session.task_input, [], goal, [('task', goal)], None)
            result = entry.run(goal, E.provider(provider, session, 'executor'), registry, lambda: dict(ok=True),
                session=session, system=system, system_fragments=fragments, max_turns=4)
        finally:
            entry.close()

        self.assertEqual(provider.i, 2)
        saved = session.load()
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual(saved['final'], final)
        self.assertEqual(C.W.read(working_context.summary_path(session, 'executor'))['summary'], summary)
        self.assertEqual(C.operation(ident, 'previous-pass')['result']['verification']['status'], 'passed')
        pending = result['verify']['codeChecks']['resources'][0]['pending']
        self.assertTrue(any(gap['operationId'] == 'previous-pass' and gap['status'] == 'stale' for gap in pending), pending)
        completion = saved['executorCompletion']['completion']
        self.assertTrue(any(item['id'] == 'previous-pass' and item['state'] == 'stale'
                            for item in completion['pending']), completion)
