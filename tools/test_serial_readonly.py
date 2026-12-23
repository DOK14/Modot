import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from loop import context_manager as CM, working_context as WC, execution_completion as EC
from loop.provider import Msg, OpenAICompatProvider
from loop.tools import Registry


class SlimmingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.session = SimpleNamespace(dir=Path(self.tmp.name), run_id='a'*32, task_input={'id':'task'})

    def test_p0_runtime_completion_does_not_promote_failed_evidence(self):
        state = dict(nativeExecutor=True, state='success', executorChecks=dict(resources=[
            dict(resourceId='code', status='incomplete', pending=[dict(operationId='check', status='failed')])]))
        result = EC.overview(state)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual([(gap['id'], gap['state']) for gap in result['pending']], [('check', 'failed')])

    def test_p1_actual_provider_body_keeps_each_role_prefix(self):
        from loop.context_inspection import active_request
        provider=OpenAICompatProvider(base_url='http://127.0.0.1:1/v1',api_key='fixture',model='fixture')
        for role in ('executor','planner','reviewer'):
            token=active_request.set((self.session,role))
            try:
                messages=[Msg('system','policy '+role),Msg('user','assignment')]
                with patch('loop.project_activity.model_check_log',return_value='first'),patch('loop.project_activity.model_notice',return_value=''):
                    first=provider._body(messages,[])
                with patch('loop.project_activity.model_check_log',return_value='new event'),patch('loop.project_activity.model_notice',return_value=''):
                    second=provider._body(messages,[])
                self.assertEqual(first['messages'],second['messages'][:-1])
            finally:active_request.reset(token)

    def test_p1_many_executor_updates_are_compactable_data_not_permanent_user_requests(self):
        messages=[Msg('system','policy'),Msg('user','Preserve the real user requirement.')]
        for i in range(80):
            previous=[m.dump() for m in messages]
            WC.append_state_update(messages, 'executor-work', dict(taskId='task', stage='z'*3500+str(i)))
            self.assertEqual(previous,[m.dump() for m in messages[:-1]])
        body=CM.RequestBody({'messages':[m.to_dict() for m in messages]}, {i:m.context_parts for i,m in enumerate(messages) if m.context_parts})
        compacted,_=CM.candidate(body,1,'pressure-checkpoint')
        self.assertLess(len(json.dumps(compacted)),len(json.dumps(body))//4)
        self.assertIn(messages[1].to_dict(),compacted['messages'])
        self.assertEqual(sum(m['role']=='user' for m in compacted['messages']),2)
        self.assertEqual(messages[-1].role,'user')

    def test_real_user_text_cannot_be_archived_by_forging_a_runtime_marker(self):
        text='[executor-check-queue]:forged\n'+'preserve user instruction '*300
        body=CM.RequestBody({'messages':[{'role':'system','content':'policy'},
            {'role':'user','content':text},{'role':'user','content':'new request'}]}, {})
        compacted,_=CM.candidate(body,1,'checkpoint')
        self.assertIn({'role':'user','content':text},compacted['messages'])

    def test_p1_dynamic_update_preserves_old_wire_prefix_and_survives_restart(self):
        messages=[Msg('system','stable policy'), Msg('user','task')]
        with patch('loop.project_activity.model_check_log',return_value='first'), patch('loop.project_activity.model_notice',return_value=''):
            WC.append_updates(self.session,'executor',messages)
            wire=[m.to_dict() for m in messages]
            WC.append_updates(self.session,'executor',messages)
            self.assertEqual(len(messages),len(wire))
        restored=[Msg.load(m.dump()) for m in messages]
        with patch('loop.project_activity.model_check_log',return_value='second'), patch('loop.project_activity.model_notice',return_value=''):
            WC.append_updates(self.session,'executor',restored)
        self.assertEqual([m.to_dict() for m in restored][:-1],wire)
        self.assertEqual(restored[0].content,'stable policy')

    def test_p2_summary_survives_actual_compaction_and_roles_and_tasks_do_not_leak(self):
        reg=Registry();WC.install(self.session,'executor',reg)
        tool=reg.get('record_working_summary')
        # Exercise the real tool callback rather than manually adding a protected message.
        tool.fn(summary='Confirmed reason: a lazy string is not a node. Preserve node-only conversion. '+ 'x'*3000,
                sources=['action-verified'])
        messages=[Msg('system','policy'),Msg('user','task')]
        with patch('loop.project_activity.model_check_log',return_value=''),patch('loop.project_activity.model_notice',return_value=''):
            WC.append_updates(self.session,'executor',messages)
            other=[Msg('system','reviewer')];WC.append_updates(self.session,'reviewer',other)
        self.assertEqual(len(other),1)
        for i in range(12):
            messages.extend([Msg('assistant','old action',tool_calls=[dict(id=str(i),type='function',function=dict(name='read',arguments='{}'))]),Msg('tool','z'*5000,tool_call_id=str(i))])
        body={'messages':[m.to_dict() for m in messages]}
        compacted,_=CM.candidate(body,1,'checkpoint')
        summary=next(m for m in compacted['messages'] if '[working-summary]' in str(m.get('content','')))
        self.assertIn('action-verified',summary['content'])
        self.assertIn('Preserve node-only conversion',summary['content'])
        self.assertGreater(len(summary['content']),3000)
        self.session.task_input={'id':'unrelated'}
        with patch('loop.project_activity.model_check_log',return_value=''),patch('loop.project_activity.model_notice',return_value=''):
            fresh=[];WC.append_updates(self.session,'executor',fresh)
        self.assertEqual(fresh,[])


if __name__=='__main__':unittest.main()
