"""Regression boundaries for isolated source reuse and command receipts."""
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from tools.test_conversations import ConversationFixture


if __name__ == '__main__':
    unittest.main()


class PreparedSource(unittest.TestCase):
    def test_same_readonly_version_skips_copy_and_acl_but_new_version_does_not(self):
        from loop import safe_executor as S
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / 'copy'
            target.mkdir()
            lease = dict(reused=True)
            populate = Mock()
            with patch.object(S, '_acl') as acl:
                def prepare(revision, readonly=True):
                    return S._prepare_source(root, target, lease, source_revision=revision,
                        readonly_source=readonly, trusted_source=True, populate_workspace=populate,
                        source_guard=None, validate=lambda: None, verify_copy=lambda p: None, sid='fixture')
                self.assertFalse(prepare('first'))
                self.assertTrue(prepare('first'))
                self.assertEqual(populate.call_count, 1)
                self.assertEqual(acl.call_count, 1)
                self.assertFalse(prepare('second'))
                self.assertFalse(prepare('second', False))
                self.assertFalse(prepare('second', False))
                self.assertEqual(populate.call_count, 4)

    def test_each_material_is_fresh_and_readonly_token_not_persisted(self):
        from loop import safe_executor as S, check_material
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lease = dict(reused=True)
            with patch.object(S, '_acl'):
                for i in range(2):
                    reused = S._prepare_source(root, root, lease, source_revision='v1', readonly_source=True,
                        trusted_source=True, populate_workspace=lambda p: None, source_guard=None,
                        validate=lambda: None, verify_copy=lambda p: check_material.stage(p, str(i).encode()), sid='fixture')
                    self.assertEqual(reused, bool(i))
                    self.assertEqual((root/'.harness-check/input.py').read_text(), str(i))


class ProjectLog(ConversationFixture, unittest.TestCase):
    from tools.test_agent_code import AgentCodeTests
    grant = AgentCodeTests.grant
    def test_log_preserves_full_command_and_isolates_other_conversation(self):
        from types import SimpleNamespace
        from tools.test_agent_code import AgentCodeTests
        from loop import code_service as C, project_activity as A, projects
        AgentCodeTests.setup_code(self)
        base = dict(operation='check', resourceId=self.r['id'], beforeRevision='candidate-a',
                    source=dict(role='executor', runId='a'*32, actionId='observed-check'),
                    target=dict(argv=['python', 'tests/runtests.py', 'constraints', '--parallel', '1']),
                    result=dict(verification=dict(status='passed')))
        C.record(self.t['id'], dict(base, id='our-check'))
        status, other = self.call('POST')
        self.assertEqual(status, 200, other)
        projects.set_scope(
            other['id'], dict(projectId=self.p['id'], resourceIds=[self.r['id']]), self.sv
        )
        projects.snapshot(other['id'])
        C.record(other['id'], dict(base, id='secret-check', target=dict(argv=['private-command'])))
        self.assertEqual([row['argv'] for row in A.check_log(other['id'])], [['private-command']])
        rows = A.check_log(self.t['id'])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['argv'], base['target']['argv'])
        self.assertEqual(rows[0]['status'], 'passed')
        self.assertNotIn('private-command', json.dumps(rows))
        from loop import context_manager as CM, working_context as WC
        from loop.context_inspection import request_owner
        from loop.provider import Msg

        provider = SimpleNamespace(base_url='http://127.0.0.1:1/v1', model='fixture')

        def prepare_check_log(role):
            messages = [Msg('system', 'Role'), Msg('user', 'Task')]
            WC.append_updates(self.session, role, messages)
            WC.append_updates(self.session, role, messages)
            body = CM.RequestBody(
                dict(messages=[m.to_dict() for m in messages]),
                {i: m.context_parts for i, m in enumerate(messages) if m.context_parts},
            )
            with request_owner(self.session, role):
                return CM.prepare(provider, body)

        with patch.object(CM, 'capacity_for', return_value=0):
            for role in ('executor', 'planner', 'reviewer'):
                sent = prepare_check_log(role)
                logs = [
                    m['content'] for i, m in enumerate(sent['messages'])
                    if CM.runtime_update_name(m, sent.parts.get(i, ())) == 'check-log'
                ]
                self.assertEqual(len(logs), 1)
                sent_rows = json.loads(logs[0].rsplit('\n', 1)[1])
                self.assertEqual([row['argv'] for row in sent_rows], [base['target']['argv']])
                with patch.object(A, '_scope', return_value=('project', {})):
                    revoked = prepare_check_log(role)
                self.assertNotIn('observed-check', json.dumps(revoked))
        with patch.object(A, '_scope', return_value=('project', {})):
            self.assertEqual(A.check_log(self.t['id']), [])

    def test_unlimited_defaults_still_count_calls_and_honor_explicit_caps(self):
        from loop import execution_policy as E, parallel_budget as B
        from tools.test_execution_modes import ExecutionTests
        ExecutionTests.thread(self)
        E.begin(self.sess, E.defaults(), self.root_dir)
        for i in range(130):
            B.consume(E.path(self.sess), 'reviewer' if i % 2 else 'executor')
        self.assertEqual(json.loads(E.path(self.sess).read_text(encoding='utf-8'))['usedCalls'], 130)


class RealReuse(ConversationFixture, unittest.TestCase):
    def test_real_isolation_reuses_protected_source_without_copying(self):
        import os
        from loop import safe_executor as S, verification_workspace as pool
        code = self.root / 'source'
        code.mkdir()
        (code/'value.txt').write_text('original')
        scope = ('reuse-fixture', 'a'*32, str(code))
        self.addCleanup(pool.finish_scope, scope[0], scope[1])
        with patch.dict(os.environ, HARNESS_SANDBOX_PYTHON_ROOT=str(Path(os.sys.executable).parent)):
            for i in range(2):
                with patch.object(S, '_copy', wraps=S._copy) as copy:
                    proc = S.start(['python', '-c', "from pathlib import Path;assert Path('value.txt').read_text()=='original';print('SOURCE_OK')"],
                        cwd=code, defer_cleanup=True, workspace_scope=scope, readonly_source=True,
                        trusted_source=True, source_revision='version-one')
                    self.assertEqual(proc.wait(30), 0, proc.stderr.read())
                    proc.stdout.close()
                    proc.stderr.close()
                    self.assertEqual(proc.startup_timings['sourceDirectReused'], bool(i))
                    if i:
                        self.assertFalse(any(call.args[0] == code for call in copy.call_args_list))
            proc = S.start(['python', '-c', "from pathlib import Path;Path('value.txt').write_text('bad')"],
                cwd=code, defer_cleanup=True, workspace_scope=scope, readonly_source=True,
                trusted_source=True, source_revision='version-one')
            self.assertNotEqual(proc.wait(30), 0)
            proc.stdout.close()
            proc.stderr.close()
            self.assertEqual((code/'value.txt').read_text(), 'original')
