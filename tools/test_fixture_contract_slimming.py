"""Existing diagnostics retain unittest error identities, never infer acceptance."""
import unittest
from unittest.mock import patch
from loop import code_service as C


class ErrorIdentityTests(unittest.TestCase):
    def diagnose(self, text):
        rows=[];offset=0
        for n,line in enumerate(text.splitlines(keepends=True),1):
            rows.append((n,offset,line.strip()));offset+=len(line.encode('utf8'))
        with patch.object(C,'_check_log_lines',return_value=iter(rows)):
            return C.check_diagnostics(dict(process=dict(id='captured')))

    def test_unittest_errors_and_failures_retain_each_case_and_offset(self):
        text=('ERROR: test_condition (tests.Api.test_condition)\n'
              'TypeError: wrong fixture signature\n'
              'ERROR: test_fields (tests.Api.test_fields)\n'
              'RuntimeError: registration missing\n'
              'FAIL: test_real (tests.Api.test_real)\nAssertionError: real behavior\n'
              'Ran 5 tests in 0.01s\nFAILED (failures=1, errors=2)\n')
        result=self.diagnose(text)
        self.assertEqual([c['text'] for c in result['failedCases']],
            [line for line in text.splitlines() if line.startswith(('ERROR: test_','FAIL: test_'))])
        self.assertGreater(result['failedCases'][1]['after'],result['failedCases'][0]['after'])
        self.assertEqual(result['counts'],dict(failed=1,errors=2,passed=2))
        self.assertEqual(result['testReport']['state'],'failed')
        self.assertEqual(result['testReport']['requirementAcceptance'],'not_inferred')
        self.assertTrue(any('AssertionError' in e['text'] for e in result['keyErrors']))

    def test_generic_error_is_not_a_testcase_and_dependency_stays_blocked(self):
        result=self.diagnose('ERROR: missing runtime (not a testcase)\n'
            "ModuleNotFoundError: No module named 'unavailable'\n")
        self.assertEqual(result['failedCases'],[])
        self.assertEqual(result['environmentBlockers'][0]['kind'],'missing_dependency')
        self.assertNotEqual(result['testReport']['state'],'passed')
        self.assertTrue(result['keyErrors'])

    def test_pytest_and_unittest_error_only_reports_do_not_become_passes(self):
        for text in ['FAILED tests/test_api.py::test_public - AssertionError\n1 failed in 0.01s\n',
                     'ERROR: test_public (tests.Api.test_public)\nTypeError: fixture\nRan 1 test in 0.01s\nFAILED (errors=1)\n']:
            with self.subTest(text=text):
                result=self.diagnose(text)
                self.assertEqual(len(result['failedCases']),1)
                self.assertEqual(result['testReport']['state'],'failed')

    def test_locating_environment_error_does_not_turn_it_into_a_business_assertion(self):
        from tools.test_pending_context_slimming import PendingContextTests
        from loop.execution_completion import validate_entry_replacement
        failed,passed=PendingContextTests.operations()
        failed['result']['diagnostics']=self.diagnose(
            'ERROR: test_public (tests.Api.test_public)\n'
            "ModuleNotFoundError: No module named 'dependency'\n"
            'Ran 1 test in 0.01s\nFAILED (errors=1)\n')
        result=validate_entry_replacement(failed,passed,'v1','same tests after environment entry correction')
        self.assertEqual(result['actionId'],'b')

    def test_errored_case_is_not_automatically_a_replaceable_environment_failure(self):
        from tools.test_pending_context_slimming import PendingContextTests
        from loop.execution_completion import validate_entry_replacement
        from loop.workbench import Problem
        for detail in ['TypeError: actual API error','ModuleNotFoundError: dependency\nAssertionError: real failure']:
            failed,passed=PendingContextTests.operations()
            text='ERROR: test_public (tests.Api.test_public)\n'+detail+'\nRan 1 test in 0.01s\nFAILED (errors=1)\n'
            failed['result'].update(text=text,diagnostics=self.diagnose(text))
            with self.subTest(detail=detail),self.assertRaises(Problem):
                validate_entry_replacement(failed,passed,'v1','must retain real failure')

    def test_pytest_failure_exposes_exact_selector_without_choosing_a_command(self):
        node='tests/test_api.py::TestPublic::test_value[a b]'
        result=self.diagnose('FAILED '+node+' - AssertionError: actual failure\n1 failed in 0.1s\n')
        case=result['failedCases'][0]
        self.assertEqual(case['selector'],node)
        self.assertEqual(case['framework'],'pytest')
        self.assertTrue(case['text'].startswith('FAILED '+node))
        self.assertNotIn('argv',case)
        self.assertEqual(result['testReport']['state'],'failed')

    def test_pytest_setup_error_also_retains_its_test_selector(self):
        node='tests/test_api.py::test_public'
        result=self.diagnose('ERROR '+node+' - RuntimeError: fixture setup\n1 error in 0.1s\n')
        self.assertEqual(result['failedCases'][0]['selector'],node)
        self.assertEqual(result['failedCases'][0]['framework'],'pytest')
        self.assertEqual(result['testReport']['state'],'failed')

    def test_unittest_failure_selectors_accept_both_report_identity_forms(self):
        result=self.diagnose('FAIL: test_public (tests.Api)\n'
            'ERROR: test_fields (tests.Api.test_fields)\nRan 2 tests in 0.1s\nFAILED (failures=1, errors=1)\n')
        self.assertEqual([x['selector'] for x in result['failedCases']],
                         ['tests.Api.test_public','tests.Api.test_fields'])
        self.assertTrue(all(x['framework']=='unittest' for x in result['failedCases']))

    def test_incomplete_or_redacted_selector_is_not_presented_as_runnable_identity(self):
        for node in ['tests/test_api.py::test_value[truncated...',
                     'tests/test_api.py::test_value[a - b]']:
            with self.subTest(node=node):
                case=self.diagnose('FAILED '+node+' - AssertionError\n1 failed\n')['failedCases'][0]
                self.assertNotIn('selector',case)
                self.assertTrue(case['text'].startswith('FAILED '))
        with patch.object(C,'redact',side_effect=lambda text:text.replace('private-value','<redacted>')):
            case=self.diagnose('FAILED tests/test_api.py::test_value[private-value] - AssertionError\n1 failed\n')['failedCases'][0]
        self.assertNotIn('selector',case)
        self.assertNotIn('private-value',case['text'])

    def test_unittest_loader_placeholder_does_not_become_a_test_selector(self):
        result=self.diagnose('ERROR: missing_module (unittest.loader._FailedTest.missing_module)\n'
            "ModuleNotFoundError: No module named 'missing_module'\n"
            'Ran 1 test in 0.01s\nFAILED (errors=1)\n')
        self.assertEqual(len(result['failedCases']),1)
        self.assertNotIn('selector',result['failedCases'][0])
        self.assertEqual(result['testReport']['state'],'failed')


if __name__=='__main__':unittest.main(verbosity=2)
