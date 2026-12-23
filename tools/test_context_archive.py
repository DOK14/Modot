import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from tools.test_conversations import ConversationFixture
from loop import context_manager as C, context_archive as A, projects, workbench as W
from loop.context_inspection import request_owner
from loop.tools import set_call,reset_call
from tools.test_context_checkpoints import fixture_input_tokens


class ArchiveTests(ConversationFixture,unittest.TestCase):
    def fixture(self, *, work_folder=False):
        _,thread=self.call('POST',body={'workFolder':work_folder})
        ident=thread['id'];directory=self.root/ident
        root=W.workspace(projects.conversation(ident)['workspaceId'])['path']
        original=dict(model='fixture',max_tokens=1024,messages=[dict(role='user',content='task')])
        for i in range(14):
            original['messages'].extend([dict(role='assistant',content='public statement',reasoning_content='private-reasoning-marker',
                tool_calls=[dict(id='c'+str(i),function=dict(name='read_project_resource',arguments=json.dumps(dict(path='argument-marker'+str(i))))) ]),
                dict(role='tool',tool_call_id='c'+str(i),content=json.dumps(dict(text='x'*6000,_harnessEvidence=dict(actionId=str(i),runId='old'))))])
        session=SimpleNamespace(dir=directory,run_id='a'*32,request_context_limit=40000,emit=lambda *a,**kw:None)
        if work_folder:
            session.context_scope=projects.snapshot(ident)
        with request_owner(session,'executor'):
            C.prepare(SimpleNamespace(base_url='fixture',model='fixture',count_input_tokens=fixture_input_tokens),original)
        archive=next((directory/'context-checkpoints').glob('cp-*.json'))
        token=set_call(dict(sessionId=ident,runId='current',role='executor'))
        self.addCleanup(reset_call,token)
        patcher=patch('loop.code_service.RuntimeView._resolve_sid',side_effect=self.sv._resolve_sid)
        patcher.start();self.addCleanup(patcher.stop)
        return root,archive

    def test_public_messages_keep_exact_call_arguments_without_provider_reasoning(self):
        root,path=self.fixture()
        page=A.tool_read(root,path.stem[3:],1)
        self.assertIn('argument-marker0',page['text'])
        self.assertNotIn('private-reasoning',page['text'])
        self.assertTrue(page['historicalEvidence'])
        with self.assertRaises(W.Problem):A.tool_read(root,path.stem[3:],0)
        with self.assertRaises(W.Problem):A.tool_read(root,path.stem[3:],2,offset=4000)

    def test_role_or_scope_metadata_tampering_never_grants_read(self):
        root,path=self.fixture()
        row=json.loads(path.read_text(encoding='utf8'))
        row['resourceScope']={'resources':[],'tampered':True}
        path.write_text(json.dumps(row),encoding='utf8')
        with self.assertRaises(W.Problem) as caught:A.tool_read(root,path.stem[3:],1)
        self.assertEqual(caught.exception.code,'history_changed')

    def test_ordinary_folder_and_revocation_on_the_next_archive_page(self):
        root,path=self.fixture(work_folder=True)
        from loop.tools import current_call
        ident=current_call()['sessionId']
        first=A.tool_read(root,path.stem[3:],2)
        self.assertTrue(first['hasMore'])
        W.change_registry(lambda data:data['threads'][ident].update(resourceIds=[]))
        with self.assertRaises(W.Problem) as denied:
            A.tool_read(root,path.stem[3:],2,first['nextOffset'],first['messageVersion'])
        self.assertEqual(denied.exception.code,'resource_denied')

    def test_rearchiving_after_revocation_does_not_publish_an_old_call_or_its_receipt(self):
        root,path=self.fixture(work_folder=True)
        from loop.tools import current_call
        ident=current_call()['sessionId']
        row=json.loads(path.read_text(encoding='utf8'))
        previous=row['id']
        rid=row['resourceScope']['resources'][0]['id']
        W.change_registry(lambda data:data['threads'][ident].update(resourceIds=[]))
        row['id']='d'*32
        row['resourceScope']=projects.snapshot(ident)
        messages=row['original']['messages']
        messages[1]['tool_calls'][0]['function']['arguments']=json.dumps({'resource_id':rid,'path':'sample.py'})
        messages[3]['tool_calls'][0]['function']=dict(name='read_context_history',
            arguments=json.dumps(dict(checkpoint_id=previous,message_index=1)))
        row['sourceVersion']=C.fingerprint(row['original'])
        row['recordVersion']=C.fingerprint({k:v for k,v in row.items() if k!='recordVersion'})
        (path.parent/('cp-'+row['id']+'.json')).write_text(json.dumps(row),encoding='utf8')
        for index in (1,2,4):
            with self.subTest(index=index):
                with self.assertRaises(W.Problem) as denied:
                    A.tool_read(root,row['id'],index)
                self.assertEqual(denied.exception.code,'resource_denied')

    def test_large_tool_message_exposes_factual_field_index_and_field_bound_pages(self):
        root,path=self.fixture()
        row=json.loads(path.read_text(encoding='utf8'))
        row['original']['messages'][2]['content']=json.dumps(dict(padding='x'*10000,fact=dict(key='original',value=73)))
        row['sourceVersion']=C.fingerprint(row['original']);row['recordVersion']=C.fingerprint({k:v for k,v in row.items() if k!='recordVersion'})
        path.write_text(json.dumps(row),encoding='utf8')
        page=A.tool_read(root,path.stem[3:],2)
        self.assertTrue(page['hasMore']);self.assertFalse(page['complete']);self.assertTrue(page['sourceComplete'])
        self.assertEqual(page['observedFields']['fact']['value'],73)
        field=A.tool_read(root,path.stem[3:],2,content_field='fact')
        self.assertTrue(field['complete']);self.assertEqual(json.loads(field['text']),dict(key='original',value=73))
        with self.assertRaises(W.Problem):A.tool_read(root,path.stem[3:],2,offset=4000,message_version=field['messageVersion'],content_field='padding')

    def test_discovery_locates_own_checkpoint_and_filters_credentials_in_encoded_arguments(self):
        from loop.conversation_history import search
        root, path = self.fixture()
        row = json.loads(path.read_text(encoding='utf8'))
        function = row['original']['messages'][1]['tool_calls'][0]['function']
        function['arguments'] = json.dumps(dict(path='example', api_key='fixture-secret-needle'))
        row['sourceVersion'] = C.fingerprint(row['original'])
        row['recordVersion'] = C.fingerprint({k:v for k,v in row.items() if k!='recordVersion'})
        path.write_text(json.dumps(row), encoding='utf8')
        event = dict(seq=1, act='context_compaction', state='completed', role='executor',
                     run_id=row['runId'], checkpointId=row['id'])
        (path.parent.parent/'events.jsonl').write_text(json.dumps(event)+'\n', encoding='utf8')
        item, = search(root, kind='checkpoint')['items']
        self.assertEqual(item['access'], 'available')
        read = A.tool_read(root, **item['read']['arguments'])
        self.assertNotIn('fixture-secret-needle', read['text'])
        self.assertNotIn('private-reasoning-marker', read['text'])
        self.assertIn('example', read['text'])


if __name__=='__main__':unittest.main()
