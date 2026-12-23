"""成品列表从已有写入回执恢复，实际预览仍使用会话当前选中的检出目录。"""

from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

from loop import change_history as history, code_service, project_download, project_task_view
from loop import project_workroom, projects, workbench as W
from loop.tools import current_call
from tools import test_checkout_permissions, test_managed_checkouts
from tools.test_conversations import ConversationFixture


class ProjectWorkFiles(ConversationFixture, unittest.TestCase):
    owner = test_checkout_permissions.CheckoutPermissions.owner

    def chat(self, **options):
        status, thread = self.call('POST', body=options)
        self.assertEqual(status, 200, thread)
        return thread['id']

    def files(self, chat, offset=None, expected=200):
        path = f'/api/v2/conversations/threads/{chat}/project-work/files'
        query = {} if offset is None else {'offset': [str(offset)]}
        status, result = W.handle('GET', path, query, {}, self.sv)
        self.assertEqual(status, expected, result)
        return result

    def write(self, chat, rid, name, text, previous=None):
        with self.owner(chat) as root:
            args = dict(create=True) if previous is None else dict(expected_revision=W.digest(previous.encode()))
            result = code_service.invoke(root, 'write', rid, relative_path=name, text=text, **args)
            self.assertTrue(result['ok'], result)
            return current_call()['runId']

    def test_ordinary_chat_reopens_existing_writes_and_updates_in_place(self):
        chat = self.chat(workFolder=True, sandboxDraft=False)
        projects.snapshot(chat)
        resource, = projects.scope(chat)['resources']
        root = Path(resource['path'])
        (root / 'user.txt').write_text('not an output')
        self.write(chat, None, '报告.md', 'first')
        run = self.write(chat, None, 'page.html', '<p>second</p>')
        result = self.files(chat)
        self.assertFalse(result['hasMore'])
        self.assertEqual([r['path'] for r in result['files']], ['page.html', '报告.md'])
        latest = result['files'][0]
        self.assertEqual((latest['resourceId'], latest['resourceName'], latest['runId']),
                         (resource['id'], resource['name'], run))
        self.assertGreater(latest['updated'], 0)
        detail = history.detail(chat, latest['changeId'])
        self.assertEqual(detail['files'][latest['fileIndex']]['path'], latest['path'])
        new_run = self.write(chat, None, '报告.md', 'revised', previous='first')
        first, second = self.files(chat)['files']
        self.assertEqual((first['path'], first['runId'], second), ('报告.md', new_run, latest))
        opened = project_workroom.linked_file(chat, first['path'], first['resourceId'])
        self.assertEqual(Path(opened['absolutePath']), root / '报告.md')
        (root / '报告.md').unlink()
        self.assertEqual(self.files(chat)['files'], [latest])
        self.assertEqual(self.files(self.chat(workFolder=True))['files'], [])

    def test_two_resources_same_name_another_chat_and_revocation(self):
        _, project = projects.route('POST', ['projects'], dict(name='project'))
        ids = []
        for name in ('one', 'two'):
            folder = self.root / name
            folder.mkdir()
            route = ['projects', project['id'], 'resources']
            _, item = projects.route('POST', route, dict(path=str(folder), kind='code'))
            projects.route('POST', [*route, item['id'], 'permission'],
                           dict(permission='read', write=True, confirm=True))
            ids.append(item['id'])
        chat, other = self.chat(sandboxDraft=False), self.chat()
        for ident in (chat, other):
            projects.set_scope(ident, dict(projectId=project['id'], resourceIds=ids), self.sv)
            projects.snapshot(ident)
        for rid in ids:
            self.write(chat, rid, 'report.md', rid)
        self.assertEqual([r['resourceId'] for r in self.files(chat)['files']], ids[::-1])
        self.assertEqual(self.files(other)['files'], [])
        projects.route('POST', [*route, ids[1], 'permission'], dict(permission='none'))
        self.assertEqual([r['resourceId'] for r in self.files(chat)['files']], ids[:1])

    def test_draft_is_only_a_file_after_writeback_and_rollback_removes_it(self):
        _, project = projects.route('POST', ['projects'], dict(name='draft', createFolder=True))
        chat = self.chat(projectId=project['id'], sandboxDraft=True)
        projects.snapshot(chat)
        run = self.write(chat, project['folderResourceId'], 'new.txt', 'held')
        project_task_view.settle(chat, run, 'paused')
        panel = f'/{chat}/project-work'
        draft, = self.call('GET', panel)[1]['drafts']
        self.assertEqual(self.files(chat)['files'], [])
        status, saved = self.call('POST', panel + '/drafts/' + draft['id'], dict(action='writeback', confirm=True))
        self.assertEqual(status, 200, saved)
        row, = self.files(chat)['files']
        self.assertEqual((row['path'], row['runId']), ('new.txt', run))
        status, result = self.call('POST', panel + '/rollbacks/' + saved['rollbackId'],
                                   dict(action='rollback', confirm=True))
        self.assertEqual(status, 200, result)
        self.assertEqual(self.files(chat)['files'], [])

    def test_same_path_in_two_checkouts_follows_current_selection(self):
        case = test_managed_checkouts.CheckoutTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        rows = []
        for name in ('first', 'second'):
            rid = case.choose('create', name=name)['current']
            self.assertEqual(self.files(case.chat)['files'], [])
            with case.executor(case.chat) as root:
                result = code_service.invoke(root, 'write', rid, relative_path='report.txt', text=name, create=True)
                self.assertTrue(result['ok'], result)
            row, = self.files(case.chat)['files']
            self.assertEqual((row['resourceId'], row['path']), (rid, 'report.txt'))
            rows.append(row)
        case.choose('select', checkoutId=case.origin)
        self.assertEqual(self.files(case.chat)['files'], [])
        case.choose('select', checkoutId=rows[0]['resourceId'])
        self.assertEqual(self.files(case.chat)['files'], rows[:1])
        self.assertEqual((case.folder(case.chat) / 'report.txt').read_text(), 'first')

    def test_first_open_while_writing_waits_for_the_sealed_receipt(self):
        chat = self.chat(workFolder=True)
        projects.snapshot(chat)
        resource, = projects.scope(chat)['resources']
        root = Path(resource['path'])
        ws = W.register(str(root))
        operation = dict(id=uuid4().hex, operation='write', target=dict(relative_path='first.txt'),
                         source=dict(runId=uuid4().hex))
        cid = history.prepare(chat, resource, ws, operation, targets_only=True)
        self.write(chat, resource['id'], 'second.txt', 'ready')
        (root / 'first.txt').write_bytes(b'delayed')
        self.assertEqual([f['path'] for f in self.files(chat)['files']], ['second.txt'])
        history.finish(chat, cid, ws, verified=[dict(path='first.txt', before=None, after=W.digest(b'delayed'))])
        self.assertEqual([f['path'] for f in self.files(chat)['files']], ['first.txt', 'second.txt'])

    def test_large_published_file_is_listed_without_claiming_an_archived_copy(self):
        _, project = projects.route('POST', ['projects'], dict(name='download', createFolder=True))
        chat = self.chat(projectId=project['id'], permissionMode='full', confirmFullAccess=True)
        projects.snapshot(chat)
        resource, = projects.scope(chat)['resources']
        root = Path(resource['path'])
        payload = b'Z' * (W.LIMIT + 1)
        with self.owner(chat) as executor:
            run = current_call()['runId']
            self.addCleanup(project_task_view.settle, chat, run, 'paused')
            with patch.object(project_download, 'download_chunks', return_value=(part for part in [payload])):
                result = project_download.run(executor, resource['id'], 'https://files.example.org/a.pdf', 'a.pdf')
            self.assertTrue(result['staged'])
            self.assertEqual(self.files(chat)['files'], [])
            saved, = project_task_view.settle(chat, run, 'success')
        self.assertEqual(saved['state'], 'published')
        self.assertEqual((root / 'a.pdf').read_bytes(), payload)
        file, = self.files(chat)['files']
        self.assertEqual((file['path'], file['runId']), ('a.pdf', run))
        item, = history.detail(chat, saved['changeId'])['files']
        self.assertEqual(item['after']['kind'], 'large')
        self.assertEqual(item['attribution'], 'observed_during_action')
        ws = W.register(str(root))
        operation = dict(id=uuid4().hex, operation='check', source=dict(runId=uuid4().hex), fileOnly=True)
        cid = history.prepare(chat, resource, ws, operation)
        (root / 'unrelated.pdf').write_bytes(payload)
        history.finish(chat, cid, ws)
        self.assertEqual(self.files(chat)['files'], [file])

    def test_page_boundaries_observed_only_changes_and_deletion(self):
        chat = self.chat(workFolder=True)
        projects.snapshot(chat)
        resource, = projects.scope(chat)['resources']
        root = Path(resource['path'])
        ws = W.register(str(root))
        names = [f'part-{index:03}.txt' for index in range(102)]
        operation = dict(id=uuid4().hex, operation='write', target=dict(relative_paths=names),
                         source=dict(runId=uuid4().hex))
        cid = history.prepare(chat, resource, ws, operation, targets_only=True)
        for name in names:
            (root / name).write_bytes(b'output')
        history.finish(chat, cid, ws, verified=[dict(path=name, before=None, after=W.digest(b'output'))
                                                for name in names[:-1]])
        first = self.files(chat)
        self.assertTrue(first['hasMore'])
        self.assertEqual(len(first['files']), 100)
        last = self.files(chat, 100)
        self.assertFalse(last['hasMore'])
        self.assertEqual(sorted(r['path'] for r in first['files'] + last['files']), names[:-1])
        self.assertEqual(self.files(chat, -1, expected=400)['code'], 'invalid_cursor')
        target = root / names[0]
        cid = history.prepare(chat, resource, ws, dict(operation, id=uuid4().hex,
                              target=dict(relative_path=names[0])), targets_only=True)
        target.unlink()
        history.finish(chat, cid, ws, verified=[dict(path=names[0], before=W.digest(b'output'), after=None)])
        target.write_text('subsequent external file')
        result = self.files(chat)
        self.assertFalse(result['hasMore'])
        self.assertEqual(sorted(r['path'] for r in result['files']), names[1:-1])
