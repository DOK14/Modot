"""Conversation record behavior through the conversation and file interfaces."""

import os
from pathlib import Path
import time
import unittest

from loop import conversation_record, projects
from loop.session import Session
from tools.test_conversations import ConversationFixture


class RecordTests(ConversationFixture, unittest.TestCase):
    def tearDown(self):
        # A GET can already report an on-disk conflict while the accepted sync
        # still owns the session lock. Let that writer finish before temp cleanup.
        with conversation_record._queue:
            writer = conversation_record._worker
        if writer is not None:
            writer.join(timeout=10)
            self.assertFalse(writer.is_alive(), 'conversation record writer did not finish')

    def conversation(self):
        status, thread = self.call('POST', body={'projectId': None, 'workFolder': True})
        self.assertEqual(status, 200)
        ident = thread['id']
        resource, = projects.scope(ident)['resources']
        return ident, Path(resource['path']), Session(path=self.sv._resolve_sid(ident))

    def record(self, ident, state):
        until = time.monotonic() + 8
        while time.monotonic() < until:
            status, body = self.call('GET', f'/{ident}/record')
            self.assertEqual(status, 200)
            if body['status'] == state:
                return body
            time.sleep(.02)
        self.fail(f'Expected {state}, received {body}')

    def test_one_visible_reply_and_two_identical_user_messages_are_saved(self):
        ident, folder, session = self.conversation()
        session.emit('user', text='相同的输入', run_id='first')
        session.emit('agent_message_chunk', text='公开', run_id='first', role='executor', turn=1)
        session.emit('agent_thought_chunk', text='PRIVATE_THOUGHT', run_id='first', role='executor', turn=1)
        session.emit('say', text='公开正文。', run_id='first', role='executor', turn=1)
        session.emit('user', text='相同的输入', run_id='second')
        session.emit('end', status='success', run_id='second')

        self.assertEqual(self.call('POST', f'/{ident}/record/sync')[0], 202)
        view = self.record(ident, 'saved')
        text = (folder / view['relativePath']).read_text(encoding='utf-8')
        self.assertEqual(view['historyRevision'], view['syncedRevision'])
        self.assertEqual(text.count('相同的输入'), 2)
        self.assertEqual(text.count('公开正文。'), 1)
        self.assertNotIn('PRIVATE_THOUGHT', text)
        self.assertLess(text.index('相同的输入'), text.index('公开正文。'))
        self.assertLess(text.index('公开正文。'), text.rindex('相同的输入'))

    def test_work_folder_collision_preserves_files_and_an_edited_record(self):
        ident, folder, session = self.conversation()
        first = folder / '会话记录.md'
        original = '同名用户文件\r\n'.encode('utf-8')
        first.write_bytes(original)
        session.emit('user', text='独立内容')
        self.call('POST', f'/{ident}/record/sync')
        view = self.record(ident, 'saved')
        self.assertEqual(view['relativePath'], '会话记录 (2).md')
        self.assertEqual(first.read_bytes(), original)
        generated = folder / view['relativePath']
        generated.write_bytes(b'HUMAN EDIT')
        session.emit('say', text='另一条消息')
        self.call('POST', f'/{ident}/record/sync')
        failed = self.record(ident, 'blocked')
        self.assertEqual(failed['errorCode'], 'record_conflict')
        self.assertIsNone(failed['relativePath'])
        self.assertEqual(generated.read_bytes(), b'HUMAN EDIT')
        self.assertEqual(first.read_bytes(), original)

    def test_multibyte_record_pages_are_exact_and_bound_to_a_revision(self):
        ident, folder, session = self.conversation()
        session.emit('user', text='短预览', recordText='可以核对的完整用户正文', truncated=True)
        session.emit('say', text='长正文' + '🧪汉字資料' * 11000)
        self.call('POST', f'/{ident}/record/sync')
        saved = self.record(ident, 'saved')
        route = f'/api/v2/conversations/threads/{ident}/record/text'

        def page(revision, offset):
            from loop import workbench as W
            return W.handle('GET', route, {'revision': [revision], 'after': [str(offset)]}, {}, self.sv)

        rev = saved['syncedRevision']
        self.assertEqual(page(rev, 3)[1]['code'], 'invalid_cursor')
        self.assertEqual(page('a' * 64, 0)[1]['code'], 'record_changed')
        pages = [page(rev, 0)[1]]
        self.assertTrue(pages[-1]['hasMore'])
        while pages[-1]['hasMore']:
            pages.append(page(rev, pages[-1]['nextOffset'])[1])
        text = ''.join(item['text'] for item in pages)
        self.assertIn('可以核对的完整用户正文', text)
        self.assertNotIn('短预览', text)
        self.assertFalse(saved['hasHistoricalTruncation'])
        self.assertEqual(text.encode('utf-8'), (folder / saved['relativePath']).read_bytes())

    def test_record_page_rejects_same_size_edit_with_restored_mtime(self):
        from loop import workbench as W

        ident, folder, session = self.conversation()
        session.emit('user', text='保留原始历史')
        session.emit('say', text='a' * (W.TEXT_PAGE_BYTES + 100))
        self.call('POST', f'/{ident}/record/sync')
        saved = self.record(ident, 'saved')
        path = folder / saved['relativePath']

        def page(offset):
            return W.handle('GET', f'/api/v2/conversations/threads/{ident}/record/text', {
                'revision': [saved['syncedRevision']], 'after': [str(offset)]}, {}, self.sv)

        status, first = page(0)
        self.assertEqual(status, 200, first)
        self.assertTrue(first['hasMore'])
        before = path.stat()
        with path.open('r+b') as stream:
            stream.seek(first['nextOffset'])
            stream.write(b'bbbb')
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))
        status, stale = page(first['nextOffset'])
        self.assertEqual((status, stale.get('code')), (409, 'record_changed'))
        self.assertEqual(self.call('GET', f'/{ident}/record')[1]['errorCode'], 'record_conflict')
        self.call('POST', f'/{ident}/record/sync')
        self.record(ident, 'blocked')
        self.assertEqual(path.read_bytes()[first['nextOffset']:first['nextOffset'] + 4], b'bbbb')
