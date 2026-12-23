"""Actual check and model-projection seams; no provider network."""
from copy import deepcopy
import json
import threading
import time
import unittest
from unittest.mock import patch

from tools import test_async_checks as existing
from loop import code_service as C, workbench as W, check_sessions as S
from loop.tool_results import install_native_contracts, project
from loop.tools import Registry, Tool


class ShortCheckWindow(existing.AsyncCheckToolTests):
    def deferred(self, *, exit_code=0, text='1 passed\n'):
        release, launches = self.launcher(exit_code=exit_code, text=text)
        original = W.launch
        def launch(*args, **kwargs):
            value = original(*args, **kwargs)
            timer = threading.Timer(1.6, release.set)
            timer.start()
            self.addCleanup(timer.cancel)
            return value
        with patch.object(W, 'launch', side_effect=launch):
            value = S.start(self.execution_root, self.context,
                dict(resource_id=self.r['id'], script='assert True'), self.session.dir)
        self.assertFalse(S.pending(value), 'short check must return terminal without a query')
        self.assertEqual(len(launches), 1)
        self.assertNotEqual(C.operation(self.t['id'], value['operationId'])['state'], 'running')
        return value

    def test_default_window_returns_short_success_without_query(self):
        value = self.deferred(text='1 passed in 0.01s\n')
        self.assertEqual(value['verification']['status'], 'passed')
        self.assertEqual(value['diagnostics']['counts'], {'passed': 1})
        report = value['diagnostics']['testReport']
        self.assertEqual(report['state'], 'passed')
        self.assertEqual(report['requirementAcceptance'], 'not_inferred')

    def test_default_window_returns_short_failure_without_query(self):
        value = self.deferred(exit_code=1, text='AssertionError: FIXED_REAL_FAILURE\n')
        self.assertFalse(value['ok'])
        self.assertEqual(value['verification']['status'], 'failed')
        self.assertIn('FIXED_REAL_FAILURE', json.dumps(value))

    def test_default_window_still_yields_long_check(self):
        release, launches = self.launcher()
        started = time.monotonic()
        value = S.start(self.execution_root, self.context,
            dict(resource_id=self.r['id'], script='assert True'), self.session.dir)
        self.assertTrue(S.pending(value))
        self.assertLess(time.monotonic()-started, 5.5)
        self.assertEqual(launches[0]['state'], 'running')
        release.set()
        self.assertEqual(self.query(value, wait_ms=5000)['verification']['status'], 'passed')


class PendingProjection(unittest.TestCase):
    def tool(self):
        registry=Registry()
        registry.add(Tool('run_project_check', 'same check', {'type':'object','properties':{}},
            lambda:None, zone='offflow', kind='exec'))
        install_native_contracts(registry)
        return registry.get('run_project_check')

    def pending(self):
        env=dict(cwd='C:/isolated/workspace',temporaryDirectory='C:/isolated/scratch',
            sourceMode='readonly',writableDirectories=['C:/isolated/scratch'])
        return dict(ok=True,background=True,operationId='o'*32,processId='p'*32,
            execution=dict(executed=True,state='running',exitCode=None,processId='p'*32,sourceRevision='A'),
            verification=dict(status='running',revision='A'),text='BEGIN\n',next=6,hasMore=True,stream='combined',
            process=dict(id='p'*32,workspaceId='w',state='running',exitCode=None,revision='A',
                argv=['python','.harness-check/input.py'],pid=1234,identity='native-identity',
                ownerPid=5678,ownerIdentity='owner-native-identity',
                source=dict(sessionId='thread',runId='run',actionId='action',nativeExecutor=True),
                executionEnvironment=env),
            _harnessEvidence=dict(actionId='action',runId='run'))

    def test_pending_through_registered_projection_slims_only_model_view(self):
        raw=self.pending();before=deepcopy(raw)
        projection=project(self.tool(),raw,dict(resource_id='r'))
        self.assertEqual(projection.metadata['state'],'rendered')
        value=projection.value
        for field in ('pid','identity','ownerPid','ownerIdentity','source'):
            self.assertNotIn(field,value['process'])
        for field in ('background','operationId','processId','execution',
                      'text','next','hasMore','stream','_harnessEvidence'):
            self.assertEqual(value[field],raw[field])
        self.assertNotIn('ok',value)
        self.assertNotIn('verification',value)
        self.assertEqual(value['executionEnvironment'],raw['process']['executionEnvironment'])
        self.assertNotIn('diagnostics',value)
        self.assertEqual(value['readOutput']['process_id'],raw['processId'])
        self.assertEqual(raw,before)
        self.assertLess(len(json.dumps(value)),len(json.dumps(raw)))

    def test_unconfirmed_start_remains_exact_failure_without_fake_process(self):
        raw=dict(ok=False,code='unknown',state='unknown',operationId='o'*32,error='START_UNCONFIRMED')
        self.assertEqual(project(self.tool(),raw).value,raw)

    def test_terminal_failure_and_zero_test_facts_are_not_downgraded(self):
        raw=self.pending();raw.pop('background')
        raw.update(ok=False,error='REAL_FAILURE',diagnostics=dict(counts={},keyErrors=[dict(line=1,after=0,text='REAL_FAILURE')]))
        raw['verification']['status']='failed';raw['process'].update(state='failed',exitCode=1)
        raw['execution'].update(state='failed',exitCode=1)
        before=deepcopy(raw);rendered=project(self.tool(),raw);value=rendered.value
        self.assertEqual(rendered.metadata['state'],'rendered')
        for field in ('error','execution','operationId'):
            self.assertEqual(value[field],raw[field])
        self.assertNotIn('ok',value)
        self.assertNotIn('verification',value)
        self.assertEqual(value['diagnostics']['counts'],{})
        self.assertEqual(value['diagnostics']['messages'],raw['diagnostics']['keyErrors'])
        self.assertEqual(raw,before)


if __name__=='__main__':unittest.main(verbosity=2)
