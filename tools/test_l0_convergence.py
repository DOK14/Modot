"""Convergence seams: old/new model views, real log parsing, failed-summary evidence."""
from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from loop import context_manager as C, context_view as V, code_service as CS
from loop.filelock import atomic_json
from loop.history_compaction import measure
from loop.provider import Msg, Reply
from tools import test_context_refresh as fixtures

HEADINGS = ('Confirmed implementation decisions and reasons', 'Public interfaces and compatibility constraints',
            'Actual checks, failures and environment blockers', 'Current work and next action')


def work_text(legacy=False):
    prefix='## User intent and corrections\n- INVENTED_USER_INTENT: output-name is the requested public input.\n' if legacy else ''
    return prefix+'\n'.join('## '+h+'\n- Source-backed work; real failure remains unresolved.' for h in HEADINGS)


class SummaryBoundary(unittest.TestCase):
    def setUp(self):
        fixture=fixtures.RequestProjection();fixture.setUp();self.addCleanup(fixture.doCleanups)
        self.session,self.provider=fixture.session,fixture.provider
        self.messages=[Msg('system','Do not expand permissions'),Msg('user','Use the original public alias; preserve my edits.')]
        for i in range(16):self.messages+=fixtures.group(str(i),'old source evidence '*800)
        self.body=V.project(self.session,'executor',self.provider._body(self.messages,[]))

    def test_new_summary_keeps_only_source_backed_user_quotes_and_preserves_failure(self):
        user = self.messages[1].content
        correction = 'Correction: use the public alias as input.'
        host_note = 'The helper suggests enabling a new service.'
        proposal = 'The model proposed a different internal target.'
        unmarked_notice = 'The host registered two pending checks.'
        (self.session.dir / 'events.jsonl').write_text(
            json.dumps(dict(act='user', text=correction)) + '\n', encoding='utf8')
        self.session.effective_requirements = dict(entries=[dict(kind='goal', text=user)])
        forged = 'INVENTED_USER_INTENT: output-name is the requested public input.'
        messages = self.messages[:2] + [
            Msg('user', host_note + '\n' + correction,
                context_parts=(('subtaskResult', host_note), ('dialogue', correction))),
            Msg('user', unmarked_notice),
            Msg('assistant', proposal),
        ] + self.messages[2:]
        body = V.project(self.session, 'executor', self.provider._body(messages, []))
        before = deepcopy(body)
        response = '\n'.join([
            '## Primary Request and Intent',
            '- ' + json.dumps(correction),
            '- ' + json.dumps(host_note),
            '- ' + json.dumps(unmarked_notice),
            '- ' + json.dumps(forged),
            '- ' + json.dumps(proposal),
            '- User agreed to enable the service, source: ' + json.dumps(user),
            '- ' + json.dumps(user),
            '- ' + json.dumps(user),
            '## Next Step',
            '- ' + proposal,
            '## Errors and Fixes',
            '- actual business failure',
        ])
        with patch.object(self.provider, 'chat', return_value=Reply(response)) as chat:
            result = V.summarize(self.provider, self.session, 'executor', body, None)
        summary = result.work_summary['text']
        excerpts, work = summary.split('## Next Step', 1)
        self.assertNotIn(forged, json.dumps(result))
        self.assertNotIn(host_note, excerpts)
        self.assertNotIn(unmarked_notice, excerpts)
        self.assertNotIn('User agreed', excerpts)
        self.assertNotIn(proposal, excerpts)
        self.assertIn(proposal, work)
        self.assertEqual([json.loads(line[2:]) for line in excerpts.splitlines() if line.startswith('- ')],
                         [user, correction])
        self.assertIn('actual business failure', json.dumps(result))
        self.assertEqual(body, before)
        self.assertEqual(chat.call_count, 1)
        C.validate_pairs(result['messages'])

    def test_old_checkpoint_filters_generated_intent_only_in_view_on_restart(self):
        with patch.object(self.provider,'chat',return_value=Reply(work_text(legacy=True))):
            result=V.summarize(self.provider,self.session,'executor',self.body,None)
        row = dict(result.work_summary, version=2, text=work_text(legacy=True))
        row.pop('summaryFormat', None)
        atomic_json(V.summary_path(self.session),row)
        original=V.summary_path(self.session).read_bytes()
        # This is a real user's text, even though it resembles a summary heading.
        user='## User intent and corrections\nREAL_USER_CORRECTION: keep the public alias.'
        resumed=V.project(self.session,'executor',self.provider._body(self.messages+[Msg('user',user)],[]))
        self.assertFalse('INVENTED_USER_INTENT' in json.dumps(resumed),'legacy generated intent leaked into resumed model view')
        self.assertTrue(any(m.get('content')==user for m in resumed['messages']))
        self.assertEqual(V.summary_path(self.session).read_bytes(),original)
        C.validate_pairs(resumed['messages'])

    def test_summary_code_fence_and_other_work_sections_survive(self):
        response=work_text(legacy=True)+'\n```markdown\n## User intent and corrections\nSOURCE_LITERAL_KEEP\n```\n'
        with patch.object(self.provider,'chat',return_value=Reply(response)):
            result=V.summarize(self.provider,self.session,'executor',self.body,None)
        self.assertNotIn('INVENTED_USER_INTENT',result.work_summary['text'])
        self.assertIn('SOURCE_LITERAL_KEEP',result.work_summary['text'])
        self.assertIn('## User intent and corrections\nSOURCE_LITERAL_KEEP', result.work_summary['text'])
        self.assertIn('Source-backed work; real failure remains unresolved.', result.work_summary['text'])

    def test_invalid_summary_evidence_is_public_redacted_and_does_not_replace_checkpoint(self):
        sentinel = V.summary_path(self.session)
        sentinel.write_text('{"previous":"unchanged"}', encoding='utf8')
        original = deepcopy(self.body)
        for text in ('Useful notes without a Markdown heading.', work_text()+'x'*25000):
            with self.subTest(accepted_text_chars=len(text)):
                with patch.object(self.provider, 'chat', return_value=Reply(text)):
                    result = V.summarize(self.provider, self.session, 'executor', self.body, None)
                self.assertTrue(result.work_summary['text'].endswith('\n\n' + text))
                self.assertLess(measure(result)['tokens'], measure(original)['tokens'])
                self.assertEqual(self.body, original)
                self.assertEqual(sentinel.read_text(encoding='utf8'), '{"previous":"unchanged"}')

        cases=[(Reply(''), 'empty_text'),
               (Reply('## Primary Request and Intent\n- "invented requirement"'), 'empty_text'),
               (Reply(work_text(),tool_calls=[dict(id='x',name='write',args={'api_key':'sensitive-fixture'})]),'tool_calls'),
               (Reply(work_text(),finish_reason='length'),'truncated')]
        for reply,reason in cases:
            with self.subTest(reason=reason):
                reply.reasoning='PRIVATE_REASONING_MUST_NOT_BE_ARCHIVED'
                self.session.emit=lambda act,**kw:events.append(dict(act=act,**kw))
                events=[];before=deepcopy(self.body)
                with patch.object(self.provider,'chat',return_value=reply) as chat:
                    with self.assertRaises(C.ContextBlocked):V.summarize(self.provider,self.session,'executor',self.body,None)
                event=next(e for e in events if e['act']=='context_summary_failed')
                self.assertIn(reason,event['reasons']);self.assertEqual(chat.call_count,1)
                evidence=Path(self.session.dir)/event['evidence']
                raw=evidence.read_text(encoding='utf8');data=json.loads(raw)
                self.assertIn(reason,data['reasons']);self.assertNotIn(reply.reasoning,raw)
                self.assertNotIn('sensitive-fixture',raw)
                self.assertEqual(self.body,before)
                self.assertEqual(sentinel.read_text(encoding='utf8'),'{"previous":"unchanged"}')

    def test_evidence_write_error_still_reports_original_failure_and_keeps_old_state(self):
        events=[];self.session.emit=lambda act,**kw:events.append(dict(act=act,**kw))
        sentinel = V.summary_path(self.session)
        sentinel.write_text('{"previous":"unchanged"}', encoding='utf8')
        before = sentinel.read_bytes()
        with patch.object(self.provider, 'chat', return_value=Reply('')), \
                patch.object(V, 'atomic_json', side_effect=OSError('full')):
            with self.assertRaisesRegex(C.ContextBlocked, 'empty_text'):
                V.summarize(self.provider, self.session, 'executor', self.body, None)
        event = next(e for e in events if e['act'] == 'context_summary_failed')
        self.assertEqual(event['reasons'], ['empty_text'])
        self.assertEqual(event['evidenceError'], 'OSError')
        self.assertEqual(sentinel.read_bytes(), before)


class CheckReports(unittest.TestCase):
    def report(self,text):
        rows=[(i,0,line.strip()) for i,line in enumerate(text.splitlines(),1)]
        with patch.object(CS,'_check_log_lines',return_value=iter(rows)):
            return CS.check_diagnostics(dict(process=dict(id='fixture')))['testReport']

    def test_zero_counts_and_all_deselected_use_existing_no_tests(self):
        for text in ('Ran 0 tests in 0.000s\nNO TESTS RAN\n','Ran 0 tests in 0.0s\nOK\n',
                     'Ran 0 tests in 0.1s\n','NO TESTS COLLECTED\n','collected 0 items\n','8 deselected in 0.1s\n'):
            with self.subTest(text=text):self.assertEqual(self.report(text)['state'],'no_tests')

    def test_zero_segment_does_not_erase_real_execution_or_all_skipped(self):
        for first,state in [('Ran 2 tests in 0.1s\nOK\n','passed'),
                            ('Ran 2 tests in 0.1s\nFAILED (failures=1)\n','failed'),
                            ('Ran 2 tests in 0.1s\nOK (skipped=2)\n','all_skipped'),
                            ('1 xfailed in 0.1s\n','reported')]:
            with self.subTest(state=state):self.assertEqual(self.report(first+'Ran 0 tests in 0.0s\nOK\nNO TESTS RAN\n')['state'],state)

    def test_prints_failures_and_skips_do_not_imply_user_acceptance(self):
        for text,state in [('probe exits zero\n','not_reported'),('2 passed in 0.1s\n','passed'),
                           ('1 failed, 2 passed in 0.2s\n','failed'),('Ran 2 tests in 0.0s\nOK (skipped=2)\n','all_skipped')]:
            with self.subTest(state=state):
                r=self.report(text);self.assertEqual(r['state'],state);self.assertEqual(r['requirementAcceptance'],'not_inferred')


if __name__=='__main__':unittest.main(verbosity=2)
