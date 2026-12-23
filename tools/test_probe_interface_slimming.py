"""Native L0: failed observations are not invented duties; definitions are bounded."""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch
from loop import code_service as C, working_context as WC
from tools import test_l0_exploration_slimming as fixtures


class ProbeDutyTests(unittest.TestCase):
    setUp = fixtures.ExplorationSlimmingTests.setUp
    observe = fixtures.ExplorationSlimmingTests.observe
    finish = fixtures.ExplorationSlimmingTests.finish

    def test_explicit_acceptance_probe_failures_stay_visible_without_five_duties(self):
        for i in range(5):
            self.observe('probe-'+str(i), purpose='acceptance')
        self.observe('print', status='passed')
        self.observe('actual', purpose='acceptance', status='passed')
        self.assertEqual(len(self.core.read()['checks']), 7)
        self.assertEqual(self.core.read()['issues'], {})
        completion = self.finish(dict(ok=False, verifierOk=True))
        self.assertEqual(completion['pending'], [])
        self.assertNotIn('checkSummary',completion)
        self.assertNotIn('满足', completion['label'])
        messages = []
        self.core.feedback(messages)
        view = WC.fold_state_updates(m.content for m in messages)
        self.assertEqual(view['issues'], {})
        self.assertEqual(view['checks'], {})
        self.assertEqual(sum(c['status']=='failed' for c in self.core.read()['checks'].values()), 5)

    def test_failed_command_receipts_and_required_gap_are_independent(self):
        self.observe('real-business', purpose='acceptance')
        self.observe('unrelated', purpose='acceptance', status='passed')
        completion = self.finish(dict(ok=False, verifierOk=True,
            codeChecks=dict(resources=[dict(resourceId='code', status='incomplete',
                checks=[dict(status='failed', purpose='acceptance')],
                pending=[dict(operationId='op', actionId='real-business', status='failed', text='REAL_FAILURE')])]),
            acceptance=dict(ok=False, requirements=[dict(id='required',text='original public behavior',status='failed')])))
        self.assertEqual([p['id'] for p in completion['pending']], ['required'])
        self.assertEqual(self.core.read()['checks']['real-business']['status'], 'failed')
        self.assertNotIn('checkSummary',completion)

    def test_known_legacy_duplicates_are_projected_not_deleted(self):
        self.observe('legacy', purpose='acceptance')
        self.core.state['issues']['legacy-issue'] = dict(issueId='legacy-issue', resourceId='code',
            signature='检查未通过', origin='check', state='investigating', purpose='acceptance',
            attempts=[], latestActionId='legacy', checkKey='legacy', revision='v1')
        before = deepcopy(self.core.state)
        self.assertEqual(self.core.current_view()['issues'], {})
        self.assertEqual(self.finish()['pending'], [])
        self.assertEqual(self.core.state, before)
        self.assertIn('legacy-issue', self.core.read()['issues'])
        self.core.state['issues']['legacy-issue']['attempts'] = [dict(result='confirmed actual defect')]
        self.assertTrue(self.finish()['pending'])

    def test_failure_old_version_does_not_become_new_recheck_task(self):
        self.observe('failed', purpose='acceptance')
        self.core.state['versions']['code'] = 'v2'
        self.assertEqual(self.core.read()['pending'], [])
        self.assertEqual(self.core.current_view()['checks'][0]['versionRelation'], 'historical')
        self.assertNotIn('checkSummary',self.finish())

    def test_explicit_defect_keeps_original_failed_scope_when_print_succeeds(self):
        self.observe('real',purpose='acceptance',key='original-assertion')
        with patch('loop.executor_core.C.context_resource'):
            issue=self.core.troubleshoot('code','actual defect','wrong output','original assertion fails',
                'investigating',evidence_action_id='real')['issue_id']
            self.observe('print',purpose='acceptance',status='passed',key='different-script')
            result=self.core.troubleshoot('code','actual defect','assume fixed','a print succeeded',
                'resolved',issue_id=issue,evidence_action_id='print')
        self.assertEqual(result['issue']['state'],'awaiting_verification')
        self.assertTrue(self.finish()['pending'])


class DefinitionReadTests(unittest.TestCase):
    @staticmethod
    def read(text, line=1, **kwargs):
        return C._read_code_page(dict(ok=True,path='api.py',text=text,revision='file-revision'),
                                 dict(line=line,definition=True,**kwargs))

    def test_return_shape_beyond_search_window_and_decorator_are_returned(self):
        source='@marker\ndef encode(value):\n    """Return text then imports."""\n'+''.join('    # context\n' for _ in range(12))+'    return str(value), {"import helper"}\n\ndef other():\n    return 0\n'
        result=self.read(source,2)
        self.assertIn('return str(value)', result['text'])
        self.assertNotIn('def other', result['text'])
        self.assertTrue(result['definition']['complete'])
        self.assertEqual(result['startLine'], 1)
        self.assertEqual(result['revision'], 'file-revision')

    def test_same_named_nested_method_uses_requested_line_not_first_name(self):
        source='class A:\n    def encode(self):\n        return 1\nclass B:\n    def encode(self):\n        def nested():\n            return "target"\n        return nested()\n'
        r=self.read(source,7)
        self.assertIn('def nested',r['text'])
        self.assertNotIn('return 1',r['text'])
        self.assertTrue(r['definition']['complete'])

    def test_long_definition_is_explicitly_partial_and_resumes_normally(self):
        source='def long():\n'+''.join('    # line\n' for _ in range(2030))+'    return "end"\n'
        first=self.read(source)
        self.assertFalse(first['definition']['complete'])
        self.assertLessEqual(len(first['text'].encode('utf8')),50*1024)
        self.assertLessEqual(first['endLine']-first['startLine']+1,2000)
        next_page=C._read_code_page(dict(path='api.py',text=source),dict(line=first['nextLine'],line_count=60))
        self.assertNotEqual(next_page['startLine'],first['startLine'])
        self.assertIn('return "end"',next_page['text'])

    def test_unsupported_or_incomplete_source_falls_back_without_false_completeness(self):
        for path,source in [('api.js','function api() { return 1; }'),('api.py','def broken(:\n    return 1')]:
            with self.subTest(path=path):
                r=C._read_code_page(dict(path=path,text=source),dict(line=1,definition=True))
                self.assertEqual(r['text'],source)
                self.assertFalse(r['definition']['available'])
                self.assertFalse(r['definition']['complete'])

    def test_static_definition_read_never_executes_and_long_line_resumes_by_offset(self):
        source='raise RuntimeError("MUST_NOT_EXECUTE")\ndef api():\n    return '+repr('汉字'*10000)+'\n'
        first=self.read(source,2)
        self.assertFalse(first['definition']['complete'])
        self.assertLessEqual(max(map(len,first['text'].splitlines())),2000)
        more=C._read_code_page(dict(path='api.py',text=source),dict(offset=first['nextOffset']))
        self.assertEqual(first['text']+more['text'],source[source.index('def api'):first['nextOffset']+len(more['text'])])


if __name__ == '__main__':
    unittest.main(verbosity=2)
