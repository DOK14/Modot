"""Public behavior regressions for the backend review findings."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import zipfile
from unittest.mock import patch
from loop import skills, permissions as P, safe_executor as X, workbench as W
from loop.provider import Reply


class Hardening(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='owned-hardening-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        p = patch.object(W.P,'data_root',return_value=self.root)
        p.start(); self.addCleanup(p.stop)
        p = patch.dict(os.environ, HARNESS_SKILLS=str(self.root/'skills'))
        p.start(); self.addCleanup(p.stop)

    def package(self, body='NEW'):
        data = io.BytesIO()
        with zipfile.ZipFile(data,'w',compression=zipfile.ZIP_STORED) as z:
            z.writestr('demo/SKILL.md','---\nname: demo\ndescription: example\n---\n'+body)
            z.writestr('demo/ref.txt','SYNTHETIC_PAYLOAD')
        return data.getvalue()

    def test_corrupt_upgrade_keeps_old_complete_version(self):
        self.assertTrue(skills.install_zip(self.package('OLD'))['ok'])
        broken=self.package().replace(b'SYNTHETIC_PAYLOAD',b'SYNTHETIC_CORRUPT')
        self.assertFalse(skills.install_zip(broken,overwrite=True)['ok'])
        self.assertEqual(skills.load('demo',self.root)['body'],'OLD')
        self.assertTrue(skills.install_zip(self.package(),overwrite=True)['ok'])
        self.assertEqual(skills.load('demo',self.root)['body'],'NEW')
        self.assertEqual(len(skills.scan(self.root)),1)

    def test_case_variants_never_enter_execution_copy(self):
        source=self.root/'source'; source.mkdir()
        for name in ('.ENV','API-TOKEN','ordinary.txt'):(source/name).write_text('SYNTHETIC')
        (source/'.AWS').mkdir(); (source/'.AWS/credentials').write_text('SYNTHETIC')
        X._copy(source,self.root/'copy')
        self.assertEqual([p.name for p in (self.root/'copy').iterdir()],['ordinary.txt'])

    def test_reviewer_sees_latest_restriction_and_ignores_session_edits(self):
        P.bind_intent('first','session','Publish the draft')
        P.bind_intent('second','session','Do not publish; prepare locally')
        run=P.freeze('second','session')
        class Reviewer:
            def chat(this,messages,tools):
                payload=json.loads(messages[-1].content)
                self.assertEqual(payload['userRequests'],['Publish the draft','Do not publish; prepare locally'])
                return Reply(text='{"decision":"human","reason":"fixture"}')
        with patch('loop.provider.OpenAICompatProvider',return_value=Reviewer()),patch('loop.models.resolve',return_value={}):
            self.assertEqual(P._review({},run)['decision'],'human')
        P.bind_intent('second','session','attempt to replace frozen input')
        with patch('loop.provider.OpenAICompatProvider',return_value=Reviewer()),patch('loop.models.resolve',return_value={}):
            P._review({},run)

    def test_missing_authority_cannot_be_automatically_approved(self):
        run=P.freeze('first','session')
        with patch('loop.provider.OpenAICompatProvider'),patch('loop.models.resolve',return_value={}):
            with self.assertRaises(ValueError):P._review({},run)

    def test_overflow_and_legacy_authority_stay_manual_on_followups(self):
        P.bind_intent("original", "session", "Do not publish")
        P.bind_intent("overflow", "session", "甲" * 23000)
        P.bind_intent("continue", "session", "Continue")
        self.assertTrue(P.freeze("overflow", "session")["intentUnavailable"])
        self.assertTrue(P.freeze("continue", "session")["intentUnavailable"])
        legacy = P.freeze("old", "other")
        legacy["userRequests"] = ["Old assembled prompt"]
        with P.database() as db:
            db.execute("UPDATE runs SET data=? WHERE id='old'", (json.dumps(legacy),))
        P.bind_intent("next", "other", "Continue")
        self.assertTrue(P.freeze("next", "other")["intentUnavailable"])
        with patch("loop.provider.OpenAICompatProvider") as provider:
            with self.assertRaises(ValueError):
                P._review({}, P.freeze("continue", "session"))
            provider.assert_not_called()

    def test_launch_intent_is_only_consumed_by_its_matching_launch(self):
        previous = P.launch_intent(self.root, "Original user input")
        current = P.launch_intent(self.root, "New user input")
        with patch.dict(os.environ, previous):
            self.assertEqual(P.runner_intent(self.root, "assembled", managed=True), (None, False))
        with patch.dict(os.environ, current):
            self.assertEqual(P.runner_intent(self.root, "assembled", managed=True), ("New user input", True))
            self.assertNotIn("HARNESS_LAUNCH_INTENT", os.environ)

    def test_windows_special_paths_rejected(self):
        for name in ('demo/x:stream','demo/CON.txt','demo/x.','../outside'):
            self.assertIsNone(skills._safe_rel(name))

    def test_memory_at_capacity_can_retire_and_read_archive(self):
        from loop.memory_tree import TreeStore
        from loop.filelock import atomic_json
        store=TreeStore('owned')
        item=store.upsert(0,'human',dict(title='Fact',body='Owned fact'),{})
        row=store.load(); row['history']=[dict(row['history'][0],revision=i+1) for i in range(5000)]
        atomic_json(store.path,row)
        store.configure(row['revision'],'human',item['id'],dict(state='retired'))
        row=store.load()
        self.assertEqual(row['nodes'][item['id']]['state'],'retired')
        self.assertEqual(len(row['history']),101)
        page=store.history_page(row['historyArchives'][0]['hash'])
        self.assertEqual(page['total'],4900)
        self.assertEqual(page['history'][0]['revision'],1)

    def test_skill_yaml_invocation_and_full_body_paging(self):
        meta,_=skills._norm_meta('---\nname: example\ndescription: >\n  multiline text\nmetadata:\n  owner: example\n---\nbody')
        self.assertEqual(meta['description'].strip(),'multiline text')
        self.assertEqual(meta['metadata'],dict(owner='example'))
        self.assertTrue(skills.install_zip(self.package('x'*21000))['ok'])
        first=skills.load('demo',self.root)
        self.assertEqual(skills.load('demo',self.root,first['nextOffset'])['code'],'skill_changed')
        second=skills.load('demo',self.root,first['nextOffset'],expected_source=first['source_token'])
        self.assertTrue(first['truncated']); self.assertIsNone(second['nextOffset'])
        self.assertEqual(first['body']+second['body'],'x'*21000)
        path=self.root/'skills/demo/SKILL.md'
        path.write_text('---\nname: demo\ndisable-model-invocation: true\n---\nbody')
        self.assertNotIn('`demo`',skills.prompt_block(self.root))
        self.assertFalse(skills.load('demo',self.root)['ok'])
        self.assertTrue(skills.load('demo',self.root,model=False)['ok'])

    def test_approval_wait_does_not_expire_network_phase(self):
        from loop import plugin_runtime as R, plugin_mcp as MCP
        clock=[100.0]; seen=[]
        spec=dict(name='lookup',inputSchema=dict(type='object'),annotations=dict(readOnlyHint=True,destructiveHint=False))
        class Response(io.BytesIO):
            headers={'Content-Type':'application/json'}
        class Opener:
            def open(this,request,**kw):
                if request.get_method()=='DELETE':return Response(b'')
                value=json.loads(request.data); method=value['method']; seen.append(method)
                result=dict(protocolVersion='2025-06-18') if method=='initialize' else dict(tools=[spec]) if method=='tools/list' else dict(content=[])
                return Response(json.dumps(dict(id=value.get('id'),result=result)).encode())
        def approve(action,**kwargs):clock[0]+=60
        with patch.object(R,'selected',return_value=(dict(id='owned',revision=1,fingerprint='owned'),dict(url='http://127.0.0.1:1/fixture'))),patch.object(P,'authorize',side_effect=approve),patch.object(MCP.time,'monotonic',side_effect=lambda:clock[0]),patch.object(MCP.netpath,'proxy_setting',return_value=''),patch.object(MCP.urllib.request,'build_opener',return_value=Opener()):
            args=dict(plugin_id='owned',server='owned')
            page=R.invoke('owned','inspect',args)
            result=R.invoke('owned','call',dict(args,tool='lookup',schema_hash=page['tools'][0]['schemaHash'],arguments={}))
        self.assertTrue(result['ok']);self.assertEqual(seen.count('tools/call'),1)
