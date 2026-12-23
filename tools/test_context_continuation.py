"""Repeated durable compaction and actual working-list adoption, no paid calls."""
import json
import unittest
from unittest.mock import patch
from loop import context_manager as C
from loop.provider import Msg
from loop.context_inspection import request_owner
from tools import test_context_checkpoints as F


class ContinuationTests(unittest.TestCase):
    setUp=F.CheckpointTests.setUp
    body=F.CheckpointTests.body
    def test_large_call_arguments_are_archived_and_three_cycles_adopt_without_losing_instructions(self):
        working=[Msg('system','permission: read explicit source only'),Msg('user','goal: implement feature and preserve my files')]
        for cycle in range(3):
            for i in range(14):
                ident=f'{cycle}-{i}'
                working.extend([Msg('assistant','record '+ident,tool_calls=[dict(id=ident,type='function',
                    function=dict(name='write_project_file',arguments=json.dumps(dict(text='x'*9000))))]),
                    Msg('tool',json.dumps(dict(ok=True,text='reply '+ident)),tool_call_id=ident)])
            original=self.provider._body(working,[])
            with request_owner(self.session,'executor'):actual=C.prepare(self.provider,original)
            count=len(working)
            self.assertTrue(C.adopt(self.session,'executor',working))
            self.assertLess(len(working),count)
            self.assertEqual([m.to_dict() for m in working],actual['messages'])
            self.assertEqual(working[0].content,'permission: read explicit source only')
            self.assertEqual(working[1].content,'goal: implement feature and preserve my files')
            C.validate_pairs([m.to_dict() for m in working])
            self.assertFalse(C.adopt(self.session,'executor',working))
            self.assertLess(C.assess(self.provider._body(working,[]),50000)['estimatedTotal'],50000)
        records=[json.loads(p.read_text(encoding='utf8')) for p in (self.root/'context-checkpoints').glob('cp-*.json')]
        self.assertEqual(len(records),3)
        self.assertTrue(all(len(r['original']['messages'])<60 for r in records))
        first=min(records,key=lambda r:r['at'])
        index=json.loads(first['candidate']['messages'][2]['content'])
        self.assertEqual(index['messageIndices'][:4],[2,3,4,5])
        self.assertIn('x'*9000,first['original']['messages'][2]['tool_calls'][0]['function']['arguments'])

    def test_request_only_charter_is_not_persisted_and_other_roles_do_not_adopt_it(self):
        original=self.body()
        working=[Msg.load(dict(m,reasoning=m.get('reasoning_content',''))) for m in original['messages']]
        requested=[working[0],Msg('system','temporary current-turn charter'),*working[1:]]
        with request_owner(self.session,'executor'):C.prepare(self.provider,self.provider._body(requested,[]))
        self.assertFalse(C.adopt(self.session,'planner',working,requested))
        self.assertTrue(C.adopt(self.session,'executor',working,requested))
        self.assertNotIn('temporary current-turn charter',[m.content for m in working])
        self.assertEqual([m.content for m in working if m.role=='user'],[m['content'] for m in original['messages'] if m['role']=='user'])

    def test_project_activity_is_counted_and_persisted_as_append_only_runtime_data(self):
        original = self.body()
        working = [Msg.load(dict(m, reasoning=m.get("reasoning_content", ""))) for m in original["messages"]]
        notice = "项目动态：共享文件 shared.txt 已变更"
        with request_owner(self.session, "executor"), patch("loop.project_activity.model_notice", return_value=notice):
            actual = C.prepare(self.provider, self.provider._body(working, []))
        self.assertTrue(any(notice in message['content'] for message in actual['messages']))
        self.assertGreater(C.assess(actual)["breakdown"]["projectActivity"], 0)
        self.assertTrue(C.adopt(self.session, "executor", working))
        self.assertTrue(any(notice in message.content for message in working))
        self.assertEqual([message.to_dict() for message in working], actual['messages'])

    def test_compaction_adopts_after_memory_refresh_rewrites_a_tool_receipt(self):
        original = self.body()
        working = [Msg.load(dict(m, reasoning=m.get("reasoning_content", ""))) for m in original["messages"]]
        tool = next(m for m in reversed(working) if m.role == "tool")
        tool.content = "old memory receipt"
        refreshed = "记忆工具的旧结果或不完整页已刷新；以本次双树材料为准，需要详情时重新查询。"

        def refresh(_session, _role, body):
            rows = [dict(m, content=refreshed) if m.get("tool_call_id") == tool.tool_call_id else m
                    for m in body["messages"]]
            return C.RequestBody(dict(body, messages=rows), body.parts)

        with request_owner(self.session, "executor"), patch("loop.memory_runtime.prepare_body", side_effect=refresh):
            actual = C.prepare(self.provider, self.provider._body(working, []))
        self.assertTrue(C.adopt(self.session, "executor", working))
        self.assertEqual([message.to_dict() for message in working], actual["messages"])
        self.assertIn(refreshed, [message.content for message in working])

    def test_actual_model_windows_are_isolated_and_unknown_stays_unknown(self):
        from types import SimpleNamespace
        main=SimpleNamespace(base_url='main',model='m',api_key='x')
        other=SimpleNamespace(base_url='review',model='r',api_key='x',request_context_limit=0)
        C.bind_capacity(self.session,main,50000)
        with patch('loop.limits.probe_window',return_value=None) as probe:
            self.assertEqual(C.capacity_for(self.session,main),50000)
            self.assertEqual(C.capacity_for(self.session,other),0)
            self.assertEqual(C.capacity_for(self.session,other),0)
            probe.assert_called_once()


if __name__=='__main__':unittest.main()
