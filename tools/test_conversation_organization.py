"""Sidebar organization cannot change execution authority or replay messages."""
import copy
import unittest
from tools.test_conversations import ConversationFixture
from loop import workbench as W


class OrganizationTests(ConversationFixture,unittest.TestCase):
    def test_rename_pin_are_versioned_without_changing_private_binding_or_budget(self):
        _,thread=self.call('POST',body=dict(title='Original'))
        original=copy.deepcopy(W.registry()['threads'][thread['id']])
        status,value=self.call('POST','/'+thread['id']+'/organization',dict(title='Renamed',pinned=True,expectedRevision=1))
        self.assertEqual(status,200);self.assertEqual(value['organizationRevision'],2)
        current=W.registry()['threads'][thread['id']]
        for key in set(original)-{'title','pinned','organizationRevision'}:self.assertEqual(current[key],original[key])
        status,_=self.call('POST','/'+thread['id']+'/organization',dict(title='Stale overwrite',expectedRevision=1))
        self.assertEqual(status,409);self.assertEqual(W.registry()['threads'][thread['id']]['title'],'Renamed')
        status,_=self.call('POST','/'+thread['id']+'/organization',dict(write=True,expectedRevision=2))
        self.assertEqual(status,400)
    def test_archive_preserves_history_blocks_send_and_can_restore(self):
        _,thread=self.call('POST');directory=self.sv._resolve_sid(thread['id']);(directory/'events.jsonl').write_text('{"seq":1,"act":"say","text":"retained"}\n',encoding='utf8')
        original=(directory/'events.jsonl').read_bytes()
        self.assertEqual(self.call('POST','/'+thread['id']+'/archive',dict(archived=True))[0],200)
        status,body=self.call('POST','/'+thread['id']+'/send',dict(text='Must not execute'))
        self.assertEqual(status,409);self.assertEqual(body['code'],'archived_conversation')
        self.assertEqual((directory/'events.jsonl').read_bytes(),original)
        self.assertEqual(self.call('POST','/'+thread['id']+'/archive',dict(archived=False))[0],200)
        self.assertFalse(W.registry()['threads'][thread['id']]['archived'])


if __name__=='__main__':unittest.main()
