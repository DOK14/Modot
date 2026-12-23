"""Model-facing facts at the registered tool projection seam; no network."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from loop.tools import Registry, Tool
from loop.tool_results import install_native_contracts, project
from unittest.mock import patch
from loop import code_service as C


def receipt():
    return dict(ok=True, operationId='o'*32, processId='p'*32,
        execution=dict(executed=True, processId='p'*32, state='completed', exitCode=0,
                       sourceRevision='before', sourceRevisionAfter='before'),
        verification=dict(status='passed', revision='before'),
        assessment=dict(kind='test_report', purpose='acceptance', requirementAcceptance='not_inferred',
                        testCounts=dict(failed=1, passed=24, skipped=1)),
        purpose='acceptance',
        process=dict(id='p'*32, state='completed', exitCode=0, revision='before', pid=999,
                     ownerIdentity='native-owner', argv=['python','.harness-check/input.py']),
        diagnostics=dict(counts=dict(failed=1, passed=24, skipped=1),
            failedCases=[dict(selector='test_example.py::test_public',line=8,after=150,text='FAILED test_example.py::test_public')],
            keyErrors=[dict(line=7,after=100,text='AssertionError: expected original behavior')],
            environmentBlockers=[], testReport=dict(state='failed',requirementAcceptance='not_inferred')),
        _harnessEvidence=dict(actionId='action',runId='run'))


class ExecutionFacts(unittest.TestCase):
    def view(self,name,value,args=None):
        registry=Registry()
        registry.add(Tool(name,'captured check',dict(type='object',properties={}),lambda:None,
                          zone='offflow',kind='exec' if name=='run_project_check' else 'read'))
        install_native_contracts(registry)
        raw=deepcopy(value)
        result=project(registry.get(name),value,args or {}).value
        self.assertEqual(value,raw,'projection must not edit canonical evidence')
        return result

    def test_outer_success_and_inner_failure_have_separate_facts(self):
        raw=receipt();value=self.view('run_project_check',raw)
        self.assertNotIn('verification',value)
        self.assertNotIn('assessment',value)
        self.assertNotIn('ok',value)
        self.assertEqual(value['purpose'], 'acceptance')
        self.assertEqual(value['execution']['exitCode'],0)
        self.assertEqual(value['diagnostics']['testReport']['state'],'failed')
        self.assertEqual(value['diagnostics']['counts'],raw['diagnostics']['counts'])
        self.assertEqual(value['_harnessEvidence'],raw['_harnessEvidence'])

    def test_query_terminal_uses_same_check_view(self):
        raw=receipt();raw.update(text='original output',next=15,hasMore=False,stream='combined')
        start=self.view('run_project_check',raw,dict(resource_id='r'))
        query=self.view('read_check_output',raw,dict(resource_id='r'))
        self.assertEqual(query,start)
        self.assertEqual(query['text'],'original output')
        self.assertEqual(query['next'],15)

    def test_zero_and_absent_test_reports_are_not_task_acceptance(self):
        for status,counts in [('not_reported',{}),('no_tests',{}),('all_skipped',dict(skipped=4))]:
            with self.subTest(status=status):
                raw=receipt();raw['diagnostics'].update(counts=counts,failedCases=[],keyErrors=[],testReport=dict(state=status))
                value=self.view('run_project_check',raw)
                self.assertNotIn('verification',value)
                self.assertNotIn('assessment',value)
                self.assertEqual(value['diagnostics']['testReport']['state'],status)
                self.assertEqual(value['diagnostics']['counts'],counts)

    def test_unconfirmed_start_keeps_error_without_fabricated_execution(self):
        raw=dict(ok=False,state='unknown',code='unknown',error='START_UNCONFIRMED',operationId='o'*32)
        self.assertEqual(self.view('run_project_check',raw),raw)

    def test_special_record_states_and_errors_are_not_lost(self):
        for status in ('stale','unknown','blocked','cancelled','timed_out'):
            with self.subTest(status=status):
                raw=receipt();raw['verification']['status']=status
                raw.update(ok=False,error='RETAIN_ORIGINAL_ERROR',code='original_code')
                value=self.view('run_project_check',raw)
                self.assertNotIn('verification',value)
                self.assertEqual(value['execution']['recordedState'],status)
                self.assertEqual(value['execution']['sourceRevision'],'before')
                self.assertEqual(value['error'],raw['error'])
                self.assertEqual(value['code'],raw['code'])

    def test_reading_failed_command_output_does_not_claim_command_success(self):
        raw=dict(ok=True,text='Traceback: original failure',next=27,hasMore=False,
                 process=dict(id='p'*32,state='failed',exitCode=1,revision='version',pid=111))
        value=self.view('read_check_output',raw)
        self.assertNotIn('ok',value)
        self.assertEqual(value['process']['exitCode'],1)
        self.assertEqual(value['text'],raw['text'])

    def test_pending_has_execution_and_cursor_without_pass_verdict(self):
        raw=receipt();raw.pop('diagnostics');raw.pop('assessment');raw['background']=True
        raw['execution'].update(state='running',exitCode=None)
        raw['verification']['status']='running';raw['process'].update(state='running',exitCode=None)
        raw.update(text='BEGIN',next=5,hasMore=True)
        value=self.view('run_project_check',raw)
        self.assertNotIn('verification',value)
        self.assertNotIn('ok',value)
        self.assertEqual(value['execution']['exitCode'],None)
        self.assertEqual(value['next'],5)
        self.assertEqual(value['processId'],raw['processId'])


class FailureFacts(unittest.TestCase):
    view=ExecutionFacts.view
    def diagnostics(self,text):
        offset=0;rows=[]
        for i,line in enumerate(text.splitlines(True),1):
            rows.append((i,offset,line.strip()));offset+=len(line.encode('utf8'))
        with patch.object(C,'_check_log_lines',return_value=iter(rows)) as scan:
            result=C.check_diagnostics(dict(process=dict(id='fixture')))
        scan.assert_called_once_with('fixture')
        return result

    def test_bare_counts_stay_in_log_tail_without_becoming_a_test_report(self):
        for text in ('1 passed', '=== 1 passed ===', '1 passed to the next step'):
            with self.subTest(text=text):
                result = self.diagnostics(text + '\n')
                self.assertEqual(result['counts'], {})
                self.assertEqual(result['testReport']['state'], 'not_reported')
                self.assertEqual(result['logTail'][-1]['text'], text)

    def test_pytest_summary_and_failed_case_survive_a_later_printed_count(self):
        result = self.diagnostics(
            'FAILED tests/test_api.py::test_fee - AssertionError: original failure\n'
            '=== 1 failed, 2 passed, 1 warning in 62.40s (0:01:02) ===\n'
            '1 passed\n')
        self.assertEqual(result['counts'], dict(failed=1, passed=2))
        self.assertEqual(result['testReport']['state'], 'failed')
        self.assertEqual(result['failedCases'][0]['selector'], 'tests/test_api.py::test_fee')
        self.assertIn('original failure', result['firstFailure']['text'])

    def test_pytest_assertion_cursor_targets_first_colored_crlf_line(self):
        lines = [
            "开始检查费用\r\n",
            "E   captured tool output\r\n",
            "E   assertion metadata\r\n",
            ">   assert total == 12\r\n",
            "\x1b[31mE   assert 11 == 12\x1b[0m\r\n",
            "__________ test_other __________\r\n",
            "E   ValueError: SECOND_FAILURE\r\n",
            "FAILED tests/test_fee.py::test_fee - assert 11 == 12\r\n",
            "FAILED tests/test_fee.py::test_other - ValueError: SECOND_FAILURE\r\n",
            "2 failed in 0.10s\r\n",
        ]
        raw = "".join(lines).encode("utf-8")
        with TemporaryDirectory() as directory:
            log = Path(directory) / "output.log"
            log.write_bytes(raw)
            with patch.object(C.W, "record_path", return_value=log.with_suffix(".json")):
                diagnostics = C.check_diagnostics({"process": {"id": "fixture"}})
            first = diagnostics["firstFailure"]
            self.assertEqual(first["text"], "E   assert 11 == 12")
            self.assertEqual(first["line"], 5)
            with log.open("rb") as stream:
                stream.seek(first["after"])
                self.assertEqual(stream.readline(), lines[4].encode("utf-8"))

        self.assertNotIn("SECOND_FAILURE", json.dumps(first["context"]))
        self.assertEqual(diagnostics["keyErrors"][0]["text"], first["text"])
        self.assertEqual(diagnostics["counts"], {"failed": 2})
        self.assertEqual([case["selector"] for case in diagnostics["failedCases"]],
                         ["tests/test_fee.py::test_fee", "tests/test_fee.py::test_other"])

    def test_neutral_messages_keep_raw_text_positions_and_only_replace_old_buckets(self):
        raw=receipt();raw['diagnostics'].update(
            keyErrors=[dict(line=1,after=0,text="ModuleNotFoundError: No module named 'model_validation'")],
            environmentBlockers=[dict(line=1,after=0,text="ModuleNotFoundError: No module named 'model_validation'",kind='missing_dependency'),
                                 dict(line=3,after=90,text='warning: permission denied',kind='permission')])
        raw['environmentBlocker']='missing_dependency'
        view=self.view('run_project_check',raw)
        self.assertEqual(view['environmentBlocker'], 'missing_dependency')
        self.assertNotIn('keyErrors',view['diagnostics'])
        self.assertNotIn('environmentBlockers',view['diagnostics'])
        self.assertEqual(view['diagnostics']['messages'],[
            dict(line=1,after=0,text="ModuleNotFoundError: No module named 'model_validation'"),
            dict(line=3,after=90,text='warning: permission denied')])
        self.assertEqual(view['diagnostics']['failedCases'],raw['diagnostics']['failedCases'])

    def test_unittest_import_wrapper_keeps_project_location_and_reported_exception(self):
        raw=self.diagnostics('''ERROR: test_api (unittest.loader._FailedTest.test_api)
----------------------------------------------------------------------
ImportError: Failed to import test module: test_api
Traceback (most recent call last):
  File "C:/runtime/Lib/unittest/loader.py", line 419, in _find_test_path
    module = self._get_module_from_name(name)
  File "C:/runtime/Lib/unittest/loader.py", line 362, in _get_module_from_name
    __import__(name)
  File "C:/project/tests/test_api.py", line 20
    from api import readdef test_api():
                           ^^^^^^^^
SyntaxError: invalid syntax
----------------------------------------------------------------------
Ran 1 test in 0.001s
FAILED (errors=1)
''')
        first=raw['firstFailure'];texts='\n'.join(x['text'] for x in first['context'])
        self.assertEqual(first['text'],'SyntaxError: invalid syntax')
        self.assertIn('ImportError: Failed to import',texts)
        self.assertIn('C:/project/tests/test_api.py',texts)
        self.assertLessEqual(len(first['context']),8)
        self.assertEqual(raw['testReport']['state'],'failed')

    def test_separate_failure_reports_are_not_joined(self):
        raw=self.diagnostics('''ERROR: test_first (app.Tests.test_first)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "C:/project/first.py", line 10, in first
    bad_call()
ValueError: FIRST_FAILURE
----------------------------------------------------------------------
ERROR: test_second (app.Tests.test_second)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "C:/project/second.py", line 30, in second
    other_call()
RuntimeError: SECOND_FAILURE
----------------------------------------------------------------------
Ran 2 tests in 0.001s
FAILED (errors=2)
''')
        self.assertEqual(raw['firstFailure']['text'],'ValueError: FIRST_FAILURE')
        self.assertNotIn('SECOND_FAILURE',json.dumps(raw['firstFailure']))
        self.assertEqual(len(raw['failedCases']),2)
        self.assertIn('SECOND_FAILURE',json.dumps(raw['keyErrors']))

    def test_chained_exception_and_pytest_E_lines_remain_one_report(self):
        raw=self.diagnostics('''Traceback (most recent call last):
  File "C:/project/api.py", line 1, in read
    lookup()
KeyError: original
The above exception was the direct cause of the following exception:
Traceback (most recent call last):
  File "C:/project/api.py", line 3, in run
    wrapped()
E   ValueError: REPORTED_FAILURE
=== short test summary info ===
FAILED tests/test_api.py::test_first - ValueError: REPORTED_FAILURE
1 failed in 0.1s
''')
        texts='\n'.join(x['text'] for x in raw['firstFailure']['context'])
        self.assertIn('KeyError: original',texts)
        self.assertIn('C:/project/api.py',texts)
        self.assertEqual(raw['firstFailure']['text'],'E   ValueError: REPORTED_FAILURE')
        self.assertLessEqual(len(raw['firstFailure']['context']),8)
        self.assertEqual(raw['failedCases'][0]['selector'],'tests/test_api.py::test_first')

    def test_unmarked_second_traceback_is_not_inferred_to_be_the_same_chain(self):
        raw=self.diagnostics('''Traceback (most recent call last):
  File "C:/project/first.py", line 1, in first
    fail()
ValueError: FIRST
Traceback (most recent call last):
  File "C:/project/second.py", line 2, in second
    fail()
RuntimeError: SECOND
''')
        self.assertEqual(raw['firstFailure']['text'],'ValueError: FIRST')
        self.assertNotIn('second.py',json.dumps(raw['firstFailure']))
        self.assertIn('SECOND',json.dumps(raw['keyErrors']))

    def test_truncated_first_report_does_not_promote_second_case(self):
        raw=self.diagnostics('''ERROR: test_first (app.Tests.test_first)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "C:/project/first.py", line 1, in first
ERROR: test_second (app.Tests.test_second)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "C:/project/second.py", line 2, in second
ValueError: SECOND
''')
        self.assertIn('test_first',raw['firstFailure']['text'])
        self.assertNotIn('test_second',json.dumps(raw['firstFailure']))
        self.assertIn('SECOND',json.dumps(raw['keyErrors']))

    def test_pruning_keeps_projected_execution_diagnostics_and_log_cursor(self):
        from loop import context_view as V
        from tools.test_context_history_fixes import tool_body
        raw=receipt();raw.update(payload='unrelated data '*6000,next=9000,hasMore=True)
        view=self.view('run_project_check',raw)
        body=tool_body('run_project_check',view)
        slim=V.prune_long_results(body)
        value=json.loads(slim['messages'][-1]['content'])
        for key in ('execution','diagnostics','operationId','_harnessEvidence'):
            self.assertEqual(value[key],view[key])
        self.assertNotIn('verification',value)


if __name__=='__main__':unittest.main(verbosity=2)
