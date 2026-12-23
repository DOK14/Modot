"""Selected sibling repositories, actual Node workers, and evidence boundaries."""
import os
import shutil
import unittest
import uuid

from loop import check_sessions, code_service, projects, workbench as W
from loop.tools import reset_call, set_call
from loop.verification_workspace import cleanup
from tools import test_agent_code as fixtures
from tools.test_conversations import ConversationFixture


@unittest.skipUnless(os.name == 'nt' and shutil.which('node'), 'requires Windows AppContainer and Node')
class SelectedCheckTests(ConversationFixture, unittest.TestCase):
    setup_code = fixtures.AgentCodeTests.setup_code
    grant = fixtures.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        self.addCleanup(cleanup)
        self.code = self.setup_code()
        for folder in ('one', 'two'):
            child = self.code/folder
            child.mkdir()
            W.git({'path':str(child)}, ['init','-q'])
            (child/'entry.mjs').write_text("import {spawnSync} from 'node:child_process';"
                "import {resolve} from 'node:path';"
                "process.exitCode=spawnSync(process.execPath,['--test','a.mjs',resolve('b.mjs')],{stdio:'inherit'}).status??2;",
                encoding='utf8')
            (child/'value.mjs').write_text(f"export const value='{folder}';", encoding='utf8')
            for file in ('a','b'):
                (child/(file+'.mjs')).write_text(
                    "import test from 'node:test';import assert from 'node:assert/strict';"
                    "import {mkdtempSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';"
                    "import {value} from './value.mjs';"
                    f"test('{file}',()=>{{assert.equal(globalThis.mark,undefined);globalThis.mark=1;"
                    "mkdtempSync(join(tmpdir(),'unit-'));"
                    + ("assert.equal(value,'two');" if file=='b' else "") + "});", encoding='utf8')

    def select(self, name):
        projects.attach_repository(self.t['id'], dict(confirm=True, path=str(self.code/name),
            scopeRevision=projects.scope(self.t['id'])['revision']), self.sv)
        projects.snapshot(self.t['id'])

    def check(self, **options):
        ctx=dict(sessionId=self.t['id'], runId='1'*32, actionId=uuid.uuid4().hex, tool='run_project_check',
                 role='executor', nativeExecutor=True, logicalTaskId='selected-dir', demandRevision=1)
        token=set_call(ctx)
        try:
            args=dict(resource_id=self.r['id'], argv=['node','entry.mjs'], yield_time_ms=30000)
            result=check_sessions.start(self.execution_root,ctx,dict(args,**options),self.session.dir)
            if not result.get('operationId'):
                return result
            while check_sessions.pending(result):
                result=check_sessions.query(self.execution_root,ctx,dict(resource_id=self.r['id'],
                    operation_id=result['operationId'],wait_ms=10000))
            return code_service.operation(self.t['id'],result['operationId'])
        finally:
            reset_call(token)

    def test_default_selected_directory_and_explicit_root(self):
        self.select('one')
        one=self.check()
        self.select('two')
        two=self.check(writable_copy=True)
        self.assertEqual([op['target']['directory'] for op in (one,two)], ['one','two'])
        for op, counts, code in [(one,(1,1),1),(two,(2,0),0)]:
            actual=op['result']
            self.assertEqual(actual['execution']['exitCode'],code)
            self.assertEqual(actual['diagnostics']['testReport']['framework'],'node:test')
            self.assertEqual(tuple(actual['diagnostics']['counts'][k] for k in ('passed','failed')),counts)
        root=self.check(directory='.',argv=['node','-e',"console.log('CHECK FAILED; 1 passed')"])
        self.assertEqual(root['result']['execution']['exitCode'],0)
        self.assertEqual(root['result']['diagnostics']['testReport']['state'],'not_reported')
        self.assertNotIn('判定 passed',root['result']['summary'])
        self.assertNotEqual(code_service.check_key({'directory':'one'}),code_service.check_key({'directory':'two'}))
        self.assertFalse(self.check(directory='../other-directory')['ok'])
        self.grant(permission='none',write=False,execute=False,confirm=True)
        self.assertEqual(self.check()['code'], 'resource_denied')
