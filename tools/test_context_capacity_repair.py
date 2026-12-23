"""Real compaction seam: input-only budget and profitable pruning/fallback."""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from loop import context_manager as C, context_view as V
from loop.context_inspection import request_owner
from loop.provider import Msg, Reply
from tools.context_fixtures import group, projection_fixture


SUMMARY='\n'.join('## '+title+'\n- Preserve public contract and real unresolved failure; old preparation was completed.'
    for title in ['User intent and corrections','Confirmed implementation decisions and reasons',
                  'Public interfaces and compatibility constraints','Actual checks, failures and environment blockers',
                  'Current work and next action'])+'\nUser requested KEEP PUBLIC INPUT AND USER CHANGES.'


class ContextCapacityRepair(unittest.TestCase):
    def setUp(self):
        fixture = projection_fixture(self)
        self.session, self.provider = fixture.session, fixture.provider
        del self.provider.count_input_tokens
        self.session.request_context_limit=131072

    def history(self):
        msgs=[Msg('system','CURRENT PERMISSIONS'),Msg('user','KEEP PUBLIC INPUT AND USER CHANGES')]
        for i in range(48):msgs.append(Msg('assistant',f'confirmed implementation {i}: '+('useful old details '*350)))
        msgs+=group('current','CURRENT REAL FAILURE',script='assert current_behavior == required_behavior')
        return self.provider._body(msgs,[])

    def test_summary_input_fits_even_when_output_ceiling_exceeds_input_cap(self):
        self.provider.max_tokens=256000
        body=V.project(self.session,'executor',self.history());original=deepcopy(body)
        with patch.object(self.provider,'chat',return_value=Reply(SUMMARY,usage={'prompt_tokens':10000})) as chat:
            result=V.summarize(self.provider,self.session,'executor',body,None,131072)
        self.assertEqual(chat.call_count,1)
        self.assertEqual(original,body)
        self.assertLess(len(json.dumps(result)),len(json.dumps(body)))
        self.assertIn('CURRENT REAL FAILURE',json.dumps(result))
        C.validate_pairs(result['messages'])

    def test_tail_retention_uses_same_input_cap_independent_of_output_ceiling(self):
        body=V.project(self.session,'executor',self.history())
        body['max_tokens']=1024
        first=V._summary_boundaries(body,131072,body.source_positions)
        body['max_tokens']=256000
        self.assertEqual(first,V._summary_boundaries(body,131072,body.source_positions))

    def nested_receipts(self):
        msgs=[Msg('system','CURRENT PERMISSIONS'),Msg('user','KEEP PUBLIC INPUT AND USER CHANGES')]
        for i in range(4):
            msgs+=group('old'+str(i),'unused')
            msgs[-1].content=json.dumps(dict(ok=False,error='REAL BUSINESS FAILURE',
                readOutput=dict(text='nested log data '*2000),_harnessEvidence=dict(actionId='old'+str(i))))
        msgs+=group('current','CURRENT REAL FAILURE')
        return self.provider._body(msgs,[])

    def test_pruning_nested_receipt_never_enlarges_the_request(self):
        body=V.project(self.session,'executor',self.nested_receipts());before=deepcopy(body)
        pruned=V.prune_long_results(body)
        self.assertLessEqual(len(json.dumps(pruned,ensure_ascii=False).encode('utf8')),
                             len(json.dumps(body,ensure_ascii=False).encode('utf8')))
        self.assertEqual(body,before)
        self.assertIn('REAL BUSINESS FAILURE',json.dumps(pruned))
        C.validate_pairs(pruned['messages'])

    def test_unprofitable_pruning_falls_back_to_summary_at_confirmed_limit(self):
        source=self.nested_receipts();before=deepcopy(source)
        with patch('loop.memory_runtime.prepare_body',side_effect=lambda s,r,b:b),\
             patch.object(self.provider,'chat',return_value=Reply(SUMMARY,usage={'prompt_tokens':8000})) as chat,\
             request_owner(self.session,'executor'):
            result=C.prepare(self.provider,source,limit_evidence=dict(kind='provider_usage',inputTokens=131073,limit=131072))
        self.assertEqual(chat.call_count,1)
        self.assertEqual(source,before)
        self.assertLess(len(json.dumps(result)),len(json.dumps(source)))
        self.assertTrue(V.summary_path(self.session).exists())
        self.assertIn('KEEP PUBLIC INPUT AND USER CHANGES',json.dumps(result))
        self.assertIn('CURRENT REAL FAILURE',json.dumps(result))
        C.validate_pairs(result['messages'])


if __name__=='__main__':unittest.main(verbosity=2)
