"""Fixed C counterexamples at the existing context and provider boundary."""
from copy import deepcopy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from loop import context_manager as C, context_view as V, history_compaction as H, task_input as T
from loop.context_inspection import request_owner
from loop.provider import Msg
from tools import test_history_compaction as F


def example(kind):
    original='检查 fee() 是否返回 8；保留 HUMAN_NOTE。'
    pending='Executor proposed rerunning the fee check; no result was available then.'
    current='根据后面的检查记录说明现状和下一步。'
    entries=[dict(kind='goal',text=original)]
    final=dict(execution=dict(executed=True,state='completed',exitCode=0,sourceRevision='v1'),
               diagnostics=dict(counts=dict(passed=1),testReport=dict(state='passed')),
               text='At current source v1: assert fee() == 8 and HUMAN_NOTE in source; 1 passed.',
               _harnessEvidence=dict(actionId='real-fixed-check',runId='earlier-run'))
    if kind=='amendment':
        original='导出分隔符用分号；保留 HUMAN_NOTE。'
        pending='Executor proposed retaining a semicolon compatibility mode; this was a model proposal.'
        current='更正：导出分隔符改用竖线 |，不保留分号模式；保留 HUMAN_NOTE。'
        entries=[dict(kind='goal',text=original),dict(kind='amend',text=current)]
    summary='\n'.join(['## Primary Request and Intent\n- User: '+original,
        '## Key Technical Concepts\n- Python.', '## Files and Code\n- api.py; HUMAN_NOTE.',
        '## Errors and Fixes\n- No check result was available at that checkpoint.',
        '## Pending Jobs\n- '+pending,
        '## Current Work\n- Executor was considering the earlier proposal.',
        '## Next Step\n- '+pending,
        '## Critical Context\n- HUMAN_NOTE must remain.'])
    material=dict(taskId='fixed-history-task',revision=2 if kind=='amendment' else 1,entries=entries)
    page=T.requirements_page(material)
    messages=[Msg('system','你是软件工程助手。保留用户改动，按用户要求工作。'),Msg('user',original),Msg('assistant',pending),
        Msg('assistant','收到检查记录。',tool_calls=[dict(id='check',type='function',function=dict(name='run_project_check',arguments=json.dumps(dict(script='from api import fee\nassert fee() == 8\nassert "HUMAN_NOTE" in open("api.py").read()'))))]),
        Msg('tool',json.dumps(final,ensure_ascii=False),tool_call_id='check'),Msg('user',current),
        Msg('assistant','读取现有用户来源。',tool_calls=[dict(id='demand',type='function',function=dict(name='read_task_requirements',arguments='{}'))]),
        Msg('tool',json.dumps(page,ensure_ascii=False),tool_call_id='demand'),
        Msg('user','这次只根据以上记录说明现状和下一步，不调用工具。')]
    return messages,dict(version=3,summaryFormat=H.FORMAT,sourceCount=3,text=summary,runtime={}),material


class CurrentSources(unittest.TestCase):
    setUp=F.HistorySeam.setUp

    def capture(self,kind):
        messages,saved,requirements=example(kind)
        original=deepcopy(requirements)
        source=self.provider._body(messages,[])
        actual=V.project(self.session,'executor',source,work_summary=saved)
        wire=[]
        def once(req,should_stop=None):
            wire.append(json.loads(req.data))
            return dict(choices=[dict(message=dict(content='wire captured'),finish_reason='stop')])
        with request_owner(self.session,'executor'),patch.object(self.provider,'_once',side_effect=once):
            self.provider.chat([Msg.load(m) for m in actual['messages']],[])
        self.assertEqual(requirements,original)
        self.assertEqual(len(wire),1)
        C.validate_pairs(wire[0]['messages'])
        self.assertEqual(source['messages'],[m.to_dict() for m in messages])
        return wire[0],requirements

    def test_later_check_evidence_stays_after_historical_plan_and_is_not_auto_closed(self):
        wire,_=self.capture('later-evidence')
        summary=next(i for i,m in enumerate(wire['messages']) if '<compacted-summary>' in str(m.get('content','')))
        message=wire['messages'][summary]
        self.assertEqual(message['role'],'assistant')
        self.assertIn('not a new user instruction',message['content'])
        self.assertIn('## Pending Jobs',message['content'])
        check=next(i for i,m in enumerate(wire['messages']) if m.get('tool_call_id')=='check')
        self.assertLess(summary,check)
        self.assertEqual(json.loads(wire['messages'][check]['content'])['diagnostics']['counts']['passed'],1)
        self.assertNotIn('taskAccepted',json.dumps(wire))

    def test_user_amendment_is_current_and_original_plan_cannot_change_ledger(self):
        wire,material=self.capture('amendment')
        page=json.loads(next(m['content']for m in wire['messages']if m.get('tool_call_id')=='demand'))
        self.assertEqual(page['revision'],2)
        self.assertIn('不保留分号模式',page['text'])
        self.assertNotIn('compatibility mode',page['text'])
        summary=next(i for i,m in enumerate(wire['messages']) if '<compacted-summary>' in str(m.get('content','')))
        amendment=next(i for i,m in enumerate(wire['messages']) if m['role']=='user' and '更正：' in str(m.get('content','')))
        self.assertLess(summary,amendment)
        resumed=V.project(SimpleNamespace(**vars(self.session)),'executor',self.provider._body(example('amendment')[0],[]),work_summary=example('amendment')[1])
        self.assertEqual(resumed['messages'],wire['messages'])
        self.assertEqual(material['entries'][-1]['kind'],'amend')


if __name__=='__main__':unittest.main(verbosity=2)
