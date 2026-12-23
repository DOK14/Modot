"""Write views keep operation/path identity without duplicate aliases or verdicts."""
from copy import deepcopy
import json
import unittest

from loop.tools import Registry, Tool
from loop.tool_results import install_native_contracts, project, source_receipt


class WriteProjection(unittest.TestCase):
    def registry(self):
        reg = Registry()
        for name in ('edit_project_file', 'write_project_file', 'inspect_code'):
            reg.add(Tool(name, 'unchanged', {'type': 'object', 'properties': {}},
                         lambda: None, zone='offflow', readonly=True))
        install_native_contracts(reg)
        return reg

    def receipt(self, **values):
        return dict(path='first/same.txt', revision='current', previousRevision='old',
                    fileChangeRevision='pending:operation', projectRevision=None,
                    backupId='operation', changeId='operation', ok=True,
                    operationId='operation', _harnessEvidence={'actionId': 'action', 'runId': 'run'},
                    **values)

    def test_write_identity_first_and_only_equal_aliases_removed(self):
        reg = self.registry()
        for name in ('edit_project_file', 'write_project_file'):
            raw = self.receipt()
            before = deepcopy(raw)
            view = project(reg.get(name), raw).value
            self.assertEqual(list(view)[:2], ['operationId', 'path'])
            self.assertNotIn('backupId', view)
            self.assertNotIn('changeId', view)
            self.assertEqual(raw, before)
            for key in ('ok', 'revision', 'previousRevision', 'fileChangeRevision',
                        'projectRevision', 'operationId', 'path', '_harnessEvidence'):
                self.assertEqual(view[key], raw[key])

    def test_nonaliases_unknown_fields_and_failure_remain(self):
        raw = self.receipt()
        raw.update(backupId='independent-backup', changeId='independent-change',
                   ok=False, error='real conflict', code='revision_mismatch',
                   future={'unknown': True})
        view = project(self.registry().get('edit_project_file'), raw).value
        self.assertEqual(view['backupId'], 'independent-backup')
        self.assertEqual(view['changeId'], 'independent-change')
        for key in ('error', 'code', 'future', 'ok'):
            self.assertEqual(view[key], raw[key])

    def test_absent_operation_does_not_drop_null_alias_or_infer_a_reference(self):
        raw = dict(ok=False, path='a.txt', backupId=None, changeId=None)
        view = project(self.registry().get('write_project_file'), raw).value
        self.assertNotIn('operationId', view)
        self.assertIn('backupId', view)
        self.assertIn('changeId', view)

    def test_same_content_revision_does_not_merge_different_paths(self):
        reg = self.registry()
        a = self.receipt()
        b = self.receipt()
        b.update(path='second/same.txt', operationId='second-operation')
        left = project(reg.get('write_project_file'), a).value
        right = project(reg.get('write_project_file'), b).value
        self.assertEqual(left['revision'], right['revision'])
        self.assertNotEqual(left['path'], right['path'])
        self.assertNotEqual(left['operationId'], right['operationId'])

    def test_source_reads_keep_their_existing_projection(self):
        tool = self.registry().get('inspect_code')
        self.assertIs(tool.result_renderer, source_receipt)
        raw = self.receipt(text='class Rule: pass', hasMore=False)
        self.assertEqual(project(tool, raw).value, raw)

    def test_pressure_pruning_keeps_path_operation_and_error(self):
        from loop import context_view as V
        from loop.context_manager import RequestBody, validate_pairs
        raw = self.receipt(extra='unrelated details ' * 6000)
        raw.update(ok=False, error='REAL_WRITE_FAILURE', code='revision_mismatch')
        value = project(self.registry().get('edit_project_file'), raw).value
        body = RequestBody(dict(messages=[
            dict(role='user', content='Original user requirement'),
            dict(role='assistant', content='', tool_calls=[dict(
                id='write', type='function', function=dict(name='edit_project_file', arguments='{}'))]),
            dict(role='tool', tool_call_id='write', content=json.dumps(value))], tools=[]), {})
        slim = V.prune_long_results(body)
        validate_pairs(slim['messages'])
        receipt = json.loads(slim['messages'][-1]['content'])
        for key in ('path', 'operationId', '_harnessEvidence', 'error', 'ok', 'revision'):
            self.assertEqual(receipt[key], raw[key])
        self.assertEqual(slim['messages'][0], body['messages'][0])


class RecoveryDescription(unittest.TestCase):
    def test_recovery_scope_does_not_offer_deleting_new_files(self):
        from tools.test_l0_contract_notes import ContractNotes
        fixture = ContractNotes()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.reg.get('use_tool_group').fn(group='recovery')
        scopes = {
            'undo_own_project_write': '对既有文件的最后一次已确认写入',
            'prepare_file_restoration': '不删除新建文件',
        }
        for name, scope in scopes.items():
            tool = fixture.reg.get(name)
            self.assertIn(scope, tool.description, name)
            self.assertIn('operation_id', tool.parameters['properties'])
            self.assertNotIn('source_operation_id', tool.parameters['properties'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
