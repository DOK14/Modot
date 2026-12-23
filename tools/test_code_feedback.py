import unittest
import uuid
from tools.test_conversations import ConversationFixture
from tools import test_agent_code as A
from loop import change_history as H,change_ranges as R,code_feedback as F,corrections as C,workbench as W
from loop.session import Session


class CodeFeedbackTests(ConversationFixture,unittest.TestCase):
    setup_code=A.AgentCodeTests.setup_code
    grant=A.AgentCodeTests.grant
    def fixture(self):
        path=self.setup_code();W.safe_git(self.ws,['switch','-c','agent/code-feedback'])
        cid=uuid.uuid4().hex
        H.prepare(self.t['id'],self.r,self.ws,dict(id=cid,operation='write',source=dict(actionId=cid,runId='run'),target=dict(relative_path='calc.py')))
        (path/'calc.py').write_text('def add(a,b):\n    return a+b\n')
        row=H.finish(self.t['id'],cid,self.ws)
        return path,dict(kind='code',sourceKind='operation',id=cid,revision=row['revision'],fileIndex=0,side='after',line=2)

    def test_old_selection_stays_old_after_other_writes_and_delivers_versioned_evidence(self):
        path,target=self.fixture();ident=self.t['id']
        code,accepted=self.call('POST','/'+ident+'/corrections',dict(id=uuid.uuid4().hex,target=target,text='Explain this historical line before editing'))
        self.assertEqual(code,200)
        (path/'calc.py').write_text('new current file\n')
        messages=[];self.assertEqual(C.deliver(Session(self.root/ident),messages,'run2',1),1)
        self.assertIn('return a+b',messages[0].content)
        self.assertIn(target['revision'],messages[0].content)
        self.assertNotIn('new current file',messages[0].content)
        self.assertEqual((path/'calc.py').read_text(),'new current file\n')
        bound=accepted['target'];self.assertEqual(bound['hash'],H.authorized_record(ident,target['id'])['files'][0]['after']['hash'])
        range=R.materialize(ident,self.r['id'],'task')
        ref=dict(target,sourceKind='range',id=range['id'],revision=range['revision'])
        self.assertIn('return a+b',F.page(ident,ref)['text'])
        from loop.tools import set_call,reset_call
        token=set_call(dict(sessionId=ident,runId='current',role='executor'))
        try:
            discovered=F.tool_read(self.execution_root,dict(sourceKind='operation',id=target['id']))
            self.assertEqual(discovered['record']['revision'],target['revision'])
            self.assertEqual(discovered['record']['files'][0]['path'],'calc.py')
        finally:reset_call(token)

    def test_wrong_revision_line_cross_conversation_and_revocation_are_rejected(self):
        _,target=self.fixture();ident=self.t['id']
        for patch in (dict(revision='wrong'),dict(line=200),dict(side='staged'),dict(hash='wrong')):
            with self.assertRaises(W.Problem):F.bind(ident,dict(target,**patch))
        _,other=self.call('POST')
        with self.assertRaises(W.Problem):F.bind(other['id'],dict(target,conversationId=ident))
        self.grant(permission='none',confirm=True)
        with self.assertRaises(W.Problem):F.bind(ident,target)


if __name__=='__main__':unittest.main()
