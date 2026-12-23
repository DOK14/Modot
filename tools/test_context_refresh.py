"""Exercise the real request seam, read cursors, staged tools and authorized instructions."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from loop import context_manager as C, context_view as V, code_service as CS
from loop.prompt_fragments import PromptFragments
from loop.provider import Msg, Reply
from loop.working_context import append_state_update, append_update
from tools.context_fixtures import group, projection_fixture
from tools.test_l0_foundation import L0WorkTests


class FragmentsAndReads(unittest.TestCase):
    def test_names_order_and_explicit_replacement(self):
        f=PromptFragments().add('b','second',20).add('a','first',10)
        self.assertEqual(f.render(),'first\n\nsecond')
        with self.assertRaises(ValueError):f.add('b','duplicate',20)
        g=f.copy().add('b','replacement',20,replace=True)
        self.assertNotIn('replacement',f.render());self.assertIn('replacement',g.render())

    def test_large_definition_is_returned_without_repeated_pages(self):
        text='def api():\n'+''.join('    # useful context\n' for _ in range(1000))+'    return "public-result"\n'
        r=CS._read_code_page(dict(path='api.py',text=text,revision='original'),dict(line=1,definition=True))
        self.assertTrue(r['definition']['complete']);self.assertEqual(r['text'],text)
        self.assertEqual(r['revision'],'original')

    def test_multibyte_byte_cap_and_long_line_resume_are_lossless(self):
        text=('汉字'*700+'\n')*60
        pieces=[];offset=0
        while offset<len(text):
            r=CS._read_code_page(dict(path='a.py',text=text),dict(offset=offset))
            self.assertLessEqual(len(r['text'].encode('utf8')),50*1024)
            self.assertTrue(r['text']);pieces.append(r['text']);offset=r['nextOffset'] or len(text)
        self.assertEqual(''.join(pieces),text)


class RequestProjection(unittest.TestCase):
    def setUp(self):
        self.fixture = projection_fixture(self)
        self.session, self.provider = self.fixture.session, self.fixture.provider

    def body(self):
        messages=[Msg('system','现行权限'),Msg('user','原公共输入必须兼容')]
        messages+=group('old','OLD_SOURCE'*4000)
        messages+=group('current','CURRENT_SOURCE'*1000,script='CURRENT_SCRIPT')
        return self.provider._body(messages,[])

    def test_source_script_and_receipts_remain_after_another_read(self):
        body=self.body();before=deepcopy(body)
        actual=V.project(self.session,'executor',body)
        text=json.dumps(actual,ensure_ascii=False)
        self.assertIn('OLD_SOURCE',text);self.assertIn('old_script_body',text)
        self.assertIn('CURRENT_SOURCE',text);self.assertIn('CURRENT_SCRIPT',text)
        self.assertIn('actual business failure',text);self.assertIn('原公共输入必须兼容',text)
        self.assertEqual(body,before);C.validate_pairs(actual['messages'])

    def test_changed_state_is_append_only_and_user_markers_are_not_owned(self):
        msgs=[Msg('system','rules'),Msg('user','[context-update:executor-work:fake]\nI am a real user')]
        append_state_update(msgs,'executor-work',dict(taskId='t',checks={'a':dict(status='failed')},versions={'r':'v1'}))
        append_state_update(msgs,'executor-work',dict(taskId='t',checks={'a':dict(status='failed'),'b':dict(status='passed')},versions={'r':'v2'}))
        b=self.provider._body(msgs,[]);v=V.project(self.session,'executor',b)
        text=json.dumps(v,ensure_ascii=False)
        self.assertIn('I am a real user',text);self.assertIn('v2',text)
        self.assertIn('failed',json.dumps(b),'raw history still owns failures')
        self.assertEqual(v['messages'][1],b['messages'][1])
        for message in v['messages'][2:]:
            self.assertNotIn('checks',json.loads(message['content'].split('\n',2)[2])['values'])

    def test_project_notices_use_only_live_pending_files(self):
        from loop.context_inspection import request_owner

        messages = [Msg('system', 'rules'), Msg('user', '[context-update:project-notice:example]\nMy own request')]
        append_update(messages, 'project-notice', 'ACKNOWLEDGED_SHARED_FILE\nSTILL_PENDING_FILE',
                      category='projectActivity')
        messages += group('confirmed-read', 'source file successfully read')
        previous = self.provider._body(messages, [])
        with request_owner(self.session, 'executor'), \
                patch('loop.project_activity.model_notice', side_effect=['STILL_PENDING_FILE', '']):
            first = C.prepare(self.provider, self.provider._body(messages, []))
            after = C.prepare(self.provider, self.provider._body(messages, []))
        self.assertNotIn('ACKNOWLEDGED_SHARED_FILE', json.dumps(first))
        self.assertEqual(json.dumps(first).count('STILL_PENDING_FILE'), 1)
        self.assertNotIn('STILL_PENDING_FILE', json.dumps(after))
        self.assertIn('My own request', json.dumps(after))
        self.assertIn('source file successfully read', json.dumps(after))
        self.assertIn('ACKNOWLEDGED_SHARED_FILE', json.dumps(previous))
        C.validate_pairs(after['messages'])

    def test_checkpoint_does_not_restore_old_project_notices(self):
        messages = [Msg('system', 'rules'), Msg('user', 'Read the current file')]
        append_update(messages, 'project-notice', 'CURRENT_PENDING_FILE', category='projectActivity')
        source = self.provider._body(messages, [])
        saved = dict(sourceCount=3, text='working conclusion',
                     runtime={'project-notice': 'ARCHIVED_PROJECT_NOTICE'})
        projected = V.project(self.session, 'executor', source, work_summary=saved)
        self.assertNotIn('ARCHIVED_PROJECT_NOTICE', json.dumps(projected))
        self.assertIn('CURRENT_PENDING_FILE', json.dumps(projected))
        self.assertNotIn('project-notice', V._runtime_checkpoint(source, 3))

    def test_projection_does_not_start_summary_below_actual_limit(self):
        with patch.object(self.provider,'chat') as chat,patch('loop.memory_runtime.prepare_body',side_effect=lambda s,r,b:b):
            from loop.context_inspection import request_owner
            with request_owner(self.session,'executor'):actual=C.prepare(self.provider,self.body())
        chat.assert_not_called();self.assertIn('OLD_SOURCE',json.dumps(actual))

    def test_pressure_pruning_preserves_json_failure_and_current_tool_pair(self):
        b=V.project(self.session,'executor',self.body());p=V.prune_long_results(b)
        C.validate_pairs(p['messages']);self.assertLess(len(json.dumps(p)),len(json.dumps(b)))
        value=json.loads(next(m['content'] for m in reversed(p['messages']) if m['role']=='tool'));self.assertFalse(value['ok'])
        self.assertIn('actual business failure',value['error']);self.assertIn('tool result middle pruned',value['text'])

    def test_new_step_preserves_prefix_and_public_code_without_extra_work_log(self):
        source=self.body()
        source['messages'].append(Msg('assistant','Confirmed interface:\n```python\ndef api(x): return x\n```').to_dict())
        before=V.project(self.session,'executor',source)
        after=V.project(self.session,'executor',C.RequestBody(dict(source,messages=[*source['messages'],Msg('user','continue').to_dict()]),source.parts))
        self.assertEqual(after['messages'][:len(before['messages'])],before['messages'])
        self.assertIn('def api(x)',json.dumps(after))
        self.assertNotIn('[model-context:past-actions]',json.dumps(after))

    def test_pressure_pruning_is_durable_and_not_reintroduced_on_resume(self):
        from loop.context_inspection import request_owner
        msgs=[Msg('system','rules'),Msg('user','keep failures')]+group('old','old-source '*15000)+group('current','recent-source')
        source=self.provider._body(msgs,[])
        with patch('loop.memory_runtime.prepare_body',side_effect=lambda s,r,b:b),patch.object(self.provider,'chat') as chat:
            with request_owner(self.session,'executor'):actual=C.prepare(self.provider,source)
        chat.assert_not_called()
        self.assertTrue(json.loads(V.summary_path(self.session).read_text(encoding='utf-8'))['toolResults'])
        self.assertGreater(self.session.context_view_info['prunedToolResults'],0)
        fresh=SimpleNamespace(**vars(self.session))
        resumed=V.project(fresh,'executor',self.provider._body(msgs,[]))
        self.assertEqual(actual['messages'],resumed['messages'])
        self.assertEqual(C.checkpoint_page(self.session.dir)['totalCheckpoints'],1)
        self.assertIn('old-source '*100,json.dumps(source))
        self.assertNotIn('old-source '*1000,json.dumps(resumed))

    def test_summary_reads_old_tool_evidence_and_keeps_recent_group(self):
        msgs=[Msg('system','rules'),Msg('user','Preserve exact API')]
        for i in range(12):msgs+=group(str(i),f'API_EVIDENCE_{i} '+('source '*800),script=f'probe_{i}')
        body=V.project(self.session,'executor',self.provider._body(msgs,[]))
        text='\n'.join('## '+h+'\n- actual reason' for h in [
            'User intent and corrections','Confirmed implementation decisions and reasons',
            'Public interfaces and compatibility constraints','Actual checks, failures and environment blockers','Current work and next action'])
        def inspect(messages,tools,**kw):
            raw=[m.to_dict() for m in messages[:-1]]
            C.validate_pairs(raw)
            self.assertEqual(raw,body['messages'][:len(raw)])
            self.assertIn('API_EVIDENCE_0',json.dumps(raw));self.assertIn('probe_0',json.dumps(raw))
            self.assertNotIn('API_EVIDENCE_11',json.dumps(raw))
            return Reply(text)
        with patch.object(self.provider,'chat',side_effect=inspect):
            actual=V.summarize(self.provider,self.session,'executor',body,None)
        self.assertIn('API_EVIDENCE_11',json.dumps(actual))
        self.assertNotIn('API_EVIDENCE_0',json.dumps(actual))
        C.validate_pairs(actual['messages'])

    def test_overflow_retry_uses_committed_pruning_before_semantic_summary(self):
        from loop.context_inspection import request_owner
        msgs=[Msg('system','rules'),Msg('user','retain provenance')]
        for i in range(6):msgs+=group(str(i),'source-data '*1000)
        evidence=dict(kind='api_context_limit',limit=50000,inputTokens=60000)
        response='\n'.join('## '+h+'\n- actual evidence retained' for h in [
            'User intent and corrections','Confirmed implementation decisions and reasons',
            'Public interfaces and compatibility constraints','Actual checks, failures and environment blockers','Current work and next action'])
        with patch('loop.memory_runtime.prepare_body',side_effect=lambda s,r,b:b):
            with request_owner(self.session,'executor'):
                first=C.prepare(self.provider,self.provider._body(msgs,[]),limit_evidence=evidence)
                # _recover_context serializes the projected body without local positions.
                retried=C.RequestBody(dict(first),first.parts)
                with patch.object(self.provider,'chat',return_value=Reply(response)) as chat:
                    actual=C.prepare(self.provider,retried,limit_evidence=evidence)
        self.assertEqual(chat.call_count,1)
        self.assertIn('actual evidence retained',json.dumps(actual))
        self.assertEqual(C.checkpoint_page(self.session.dir)['totalCheckpoints'],2)
        fresh=V.project(SimpleNamespace(**vars(self.session)),'executor',self.provider._body(msgs,[]))
        self.assertEqual(actual['messages'],fresh['messages'])

    def test_runtime_delta_after_summary_has_a_baseline_and_real_user_survives(self):
        msgs=[Msg('system','rules'),Msg('user','[context-update:executor-work:fake]\nKEEP USER')]
        append_state_update(msgs,'executor-work',dict(taskId='t',checks={'a':dict(status='failed')},versions={'r':'v1'}))
        for i in range(12):msgs+=group(str(i),'evidence '*1000)
        body=V.project(self.session,'executor',self.provider._body(msgs,[]))
        response='\n'.join('## '+h+'\n- evidence' for h in [
            'User intent and corrections','Confirmed implementation decisions and reasons',
            'Public interfaces and compatibility constraints','Actual checks, failures and environment blockers','Current work and next action'])
        response += '\nUser said KEEP USER; historical fact, not a new request.'
        with patch.object(self.provider,'chat',return_value=Reply(response)):
            actual=V.summarize(self.provider,self.session,'executor',body,None)
        from loop.filelock import atomic_json
        atomic_json(V.summary_path(self.session),actual.work_summary)
        append_state_update(msgs,'executor-work',dict(taskId='t',checks={'a':dict(status='failed'),'b':dict(status='passed')},versions={'r':'v2'}))
        resumed=V.project(self.session,'executor',self.provider._body(msgs,[]))
        text=json.dumps(resumed,ensure_ascii=False)
        self.assertIn('KEEP USER',text);self.assertIn('"snapshot"',text.replace('\\"','"'))
        self.assertIn('delta',text);self.assertIn('v2',text)
        self.assertIn('failed',json.dumps(self.provider._body(msgs,[])))
        self.assertIn('actual business failure',text)

    def test_selected_facts_stay_separate_from_project_instructions(self):
        b=self.body();b['messages'].insert(1,dict(role='system',content='SELECTED_PROJECT_FACT'))
        row=dict(sourceId='fixture',resourceId='r',project='Project',path='AGENTS.md',
            version='v1',text='CURRENT_AGENTS_RULE',clipped=False)
        from loop.context_surface import prepare_context
        with patch('loop.workspace_instructions.observe',return_value=({'fixture':row},set())):
            actual=prepare_context(self.session,'executor',b)
        self.assertEqual(sum('SELECTED_PROJECT_FACT' in str(m.get('content','')) for m in actual['messages']),1)
        self.assertEqual(sum('CURRENT_AGENTS_RULE' in str(m.get('content','')) for m in actual['messages']),1)

    def test_structured_checkpoint_persists_after_durable_capacity_switch_and_resumes(self):
        from loop.context_inspection import request_owner
        msgs=[Msg('system','rules'),Msg('user','PUBLIC INPUT MUST STAY')]
        for i in range(48):msgs.append(Msg('assistant',f'confirmed reason {i} '+('work detail '*200)))
        source=self.provider._body(msgs,[]);before=deepcopy(source)
        response='\n'.join('## '+h+'\n- preserved reason and compatibility' for h in [
            'User intent and corrections','Confirmed implementation decisions and reasons',
            'Public interfaces and compatibility constraints','Actual checks, failures and environment blockers','Current work and next action'])
        with patch('loop.memory_runtime.prepare_body',side_effect=lambda s,r,b:b),patch.object(self.provider,'chat',return_value=Reply(response,usage={'prompt_tokens':1200,'completion_tokens':120})) as chat:
            with request_owner(self.session,'executor'):actual=C.prepare(self.provider,source)
        self.assertEqual(chat.call_count,1);self.assertIn('preserved reason',json.dumps(actual))
        self.assertEqual(source,before);self.assertTrue(V.summary_path(self.session).exists())
        self.assertFalse(C.adopt(self.session,'executor',msgs));self.assertEqual(len(msgs),50)
        fresh=SimpleNamespace(**vars(self.session));resumed=V.project(fresh,'executor',self.provider._body(msgs+[Msg('user','continue')],[]))
        self.assertIn('preserved reason',json.dumps(resumed));self.assertNotIn('confirmed reason 0 ',json.dumps(resumed))
        self.assertLess(len(json.dumps(resumed)),len(json.dumps(source)))

    def test_invalid_summary_keeps_original_history_and_previous_checkpoint(self):
        from loop.context_inspection import request_owner
        msgs=[Msg('system','rules'),Msg('user','keep original')]+[Msg('assistant','detail '*3000) for _ in range(48)]
        b=self.provider._body(msgs,[]);before=deepcopy(b)
        with patch('loop.memory_runtime.prepare_body',side_effect=lambda s,r,b:b),patch.object(self.provider,'chat',return_value=Reply('')):
            with request_owner(self.session,'executor'),self.assertRaises(C.ContextBlocked):C.prepare(self.provider,b)
        self.assertEqual(b,before);self.assertFalse(V.summary_path(self.session).exists())

    def test_stop_after_summary_does_not_commit_or_forgive_failure(self):
        from loop.provider import Interrupted
        b=V.project(self.session,'executor',self.body());stop=[False]
        text='\n'.join('## '+h+'\n- actual failure remains' for h in [
            'User intent and corrections','Confirmed implementation decisions and reasons',
            'Public interfaces and compatibility constraints','Actual checks, failures and environment blockers','Current work and next action'])
        def reply(*args,**kw):stop[0]=True;return Reply(text)
        with patch.object(self.provider,'chat',side_effect=reply),self.assertRaises(Interrupted):
            V.summarize(self.provider,self.session,'executor',b,lambda:stop[0])
        self.assertFalse(V.summary_path(self.session).exists())

    def test_summary_crosses_provider_seam_once_with_separate_request_purpose(self):
        from loop.context_inspection import request_owner
        msgs=[Msg('system','rules'),Msg('user','preserve public input')]+[
            Msg('assistant',f'confirmed reason {i} '+('work detail '*200)) for i in range(48)]
        text='\n'.join('## '+h+'\n- verified reason' for h in [
            'User intent and corrections','Confirmed implementation decisions and reasons',
            'Public interfaces and compatibility constraints','Actual checks, failures and environment blockers','Current work and next action'])
        def once(req,should_stop=None):
            body=json.loads(req.data)
            summary=body['messages'][-1]['content']==V.SUMMARY_INSTRUCTION
            return dict(choices=[dict(message=dict(content=text if summary else 'continue'),finish_reason='stop')],
                usage=dict(prompt_tokens=1200,completion_tokens=80))
        with patch('loop.memory_runtime.prepare_body',side_effect=lambda s,r,b:b),patch.object(self.provider,'_once',side_effect=once) as actual:
            with request_owner(self.session,'executor'):
                C.prepare(self.provider,self.provider._body(msgs,[]))
                self.provider.chat(msgs,[])
        self.assertEqual(actual.call_count,2,'one summary, one ordinary request, no recursive summary')
        snapshots=[json.loads(p.read_text(encoding='utf-8')) for p in (self.session.dir/'context-requests').glob('*.json')]
        self.assertEqual({p['purpose'] for p in snapshots},{'context-summary','dialogue'})


class WorkspaceInstructions(unittest.TestCase):
    def test_live_scope_nested_override_refresh_and_no_outside_read(self):
        from loop.workspace_instructions import load
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);(root/'src').mkdir();(root/'AGENTS.md').write_text('ROOT_RULE');(root/'src/CLAUDE.md').write_text('NESTED_RULE')
            resource=dict(id='r',path=str(root.resolve()),permission='read',kind='code',name='Project')
            session=SimpleNamespace(dir=root/'private')
            body=dict(messages=[Msg('assistant','read',tool_calls=[dict(id='a',type='function',function=dict(name='inspect_code',arguments=json.dumps(dict(resource_id='r',relative_path='src/a.py'))))]).to_dict(),Msg('tool','{"ok":true}',tool_call_id='a').to_dict()])
            def read(ident,rid,path):return dict(text=(root/path).read_text())
            with patch('loop.projects.scope',return_value=dict(resources=[resource])),patch('loop.projects.read_resource',side_effect=read):
                text=load(session,body);self.assertIn('ROOT_RULE',text);self.assertIn('NESTED_RULE',text)
                self.assertLess(text.index('ROOT_RULE'),text.index('NESTED_RULE'))
                (root/'src/CLAUDE.md').write_text('CHANGED_RULE');self.assertIn('CHANGED_RULE',load(session,body))
                resource['permission']='none';self.assertEqual(load(session,body),'')


class ToolGroups(L0WorkTests):
    def test_optional_tools_appear_only_after_choice_and_survive_resume(self):
        from loop.tools import Registry, Tool
        reg=Registry()
        for name in ['inspect_code','run_project_check','start_python_debug','create_subtask','restore_project_file']:
            reg.add(Tool(name,'description',{'properties':{'purpose':{},'scope_reason':{}}},lambda:None,zone='offflow',kind='meta'))
        self.core.install(reg)
        names=lambda:{t['name'] for t in reg.schemas()}
        self.assertIn('inspect_code',names());self.assertNotIn('start_python_debug',names())
        self.assertNotIn('create_subtask',names())
        reg.get('use_tool_group')({'group':'debug'});self.assertIn('start_python_debug',names())
        self.assertNotIn('restore_project_file',names())
        reg.omit({'start_python_debug'});self.assertNotIn('start_python_debug',names())
        self.assertEqual(self.session.load()['executorWork']['toolGroups'],['debug'])

        # 启用 subtasks 组时直接附带可用资源列表（仅当前已授权非附件资源），并确保父核心指令包含子 Agent 派发引导。
        instruction = self.core.instruction()
        self.assertIn('use_tool_group(group="subtasks")', instruction)
        self.assertIn('kind="report"', instruction)
        group_desc = reg.get('use_tool_group').description
        self.assertIn('子 Agent', group_desc)
        sub_res = reg.get('use_tool_group')({'group': 'subtasks'})
        self.assertTrue(sub_res['ok'])
        self.assertIn('create_subtask', sub_res['tools'])
        self.assertIn('availableResources', sub_res)
        self.assertIsInstance(sub_res['availableResources'], list)
        self.assertIn('create_subtask', names())

        # 子任务自身（带 subtaskOf）不注入递归派发引导。
        from unittest.mock import patch
        with patch('loop.projects.conversation', return_value={'subtaskOf': {'parentId': 'p-1'}}):
            child_instruction = self.core.instruction()
        self.assertNotIn('use_tool_group(group="subtasks")', child_instruction)

        # 验证 availableResources 严格按本轮快照与实时授权取交集，自动剔除附件、撤权与权限漂移资源。
        fake_thread = {
            'resourceSnapshot': {
                'resources': [
                    {'id': 'res-code', 'name': '主代码库', 'kind': 'code', 'path': '/repo', 'permission': 'read', 'write': True, 'execute': True},
                    {'id': 'res-att', 'name': '截图.png', 'kind': 'attachment', 'path': '/att', 'permission': 'read', 'write': False, 'execute': False},
                    {'id': 'res-revoked', 'name': '旧目录', 'kind': 'documents', 'path': '/old', 'permission': 'read', 'write': False, 'execute': False},
                    {'id': 'res-drifted', 'name': '漂移库', 'kind': 'code', 'path': '/drift', 'permission': 'read', 'write': False, 'execute': False},
                ],
            },
        }
        fake_scope = {
            'resources': [
                {'id': 'res-code', 'name': '主代码库', 'kind': 'code', 'path': '/repo', 'permission': 'read', 'write': True, 'execute': True},
                {'id': 'res-att', 'name': '截图.png', 'kind': 'attachment', 'path': '/att', 'permission': 'read', 'write': False, 'execute': False},
                {'id': 'res-revoked', 'name': '旧目录', 'kind': 'documents', 'path': '/old', 'permission': 'none', 'write': False, 'execute': False},
                {'id': 'res-drifted', 'name': '漂移库', 'kind': 'code', 'path': '/drift', 'permission': 'read', 'write': True, 'execute': False},
            ],
        }
        with patch('loop.projects.conversation', return_value=fake_thread), patch('loop.projects.scope', return_value=fake_scope):
            filtered = reg.get('use_tool_group')({'group': 'subtasks'})
        self.assertEqual(
            filtered['availableResources'],
            [{'id': 'res-code', 'name': '主代码库', 'kind': 'code', 'write': True}],
        )


if __name__=='__main__':unittest.main()
