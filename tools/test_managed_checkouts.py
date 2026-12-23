"""用实际 Git 仓库核对同一会话的检出、分叉和切换。"""
import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from bin import server
from loop import (action_review, code_service, current_receipts, managed_checkouts, permissions,
                  project_task_view, projects, workbench as W)
from loop.filelock import FileLock
from loop.tools import current_call, reset_call, set_call
from tools.test_conversations import ConversationFixture


class CheckoutTests(ConversationFixture, TestCase):
    def setUp(self):
        super().setUp()
        data = self.root / 'data'
        data.mkdir()
        data_patch = patch.object(W.P, 'data_root', return_value=data)
        data_patch.start()
        self.addCleanup(data_patch.stop)
        resolver = patch('loop.code_service.RuntimeView._resolve_sid', side_effect=self.sv._resolve_sid)
        resolver.start()
        self.addCleanup(resolver.stop)
        self.repo = self.root / 'project'
        self.repo.mkdir()
        self.ws = dict(path=str(self.repo))
        W.git(self.ws, ['init', '-b', 'dev'])
        (self.repo / 'base.txt').write_bytes(b'base')
        W.git(self.ws, ['add', '.'])
        W.git(self.ws, ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'base'])
        self.project = projects.route('POST', ['projects'], dict(path=str(self.repo), confirm=True))[1]
        self.origin = self.project['folderResourceId']
        self.chat = self.call('POST', body=dict(projectId=self.project['id'], worktreeMode='auto'))[1]['id']

    def choose(self, operation, **kwargs):
        code, result = self.call('POST', '/' + self.chat + '/worktree-session',
                                 dict(operation=operation, resourceId=self.origin, **kwargs))
        self.assertEqual(code, 200, result)
        return result

    def folder(self, ident):
        return Path(projects.scope(ident)['resources'][0]['path'])

    @contextmanager
    def executor(self, ident):
        run = uuid4().hex
        projects.snapshot(ident)
        permissions.freeze(run, ident)
        token = set_call(dict(sessionId=ident, runId=run, actionId=uuid4().hex,
                              nativeExecutor=True, role='executor'))
        try:
            yield W.workspace(projects.conversation(ident)['workspaceId'])['path']
        finally:
            reset_call(token)

    def test_automatic_first_write_and_model_selected_worktree_survive_new_runs(self):
        with self.executor(self.chat) as root:
            self.assertEqual(projects.tool_read(root, self.origin, 'base.txt')['text'], 'base')
            self.assertEqual(len(managed_checkouts.manage(root, 'list')['items']), 1)
            write = code_service.invoke(root, 'write', self.origin, create=True, relative_path='job.txt', text='A')
            self.assertTrue(write['ok'], write)
            first = self.folder(self.chat)
            self.assertNotEqual(first, self.repo)
            self.assertEqual(write['checkout']['path'], str(first))
            self.assertEqual(projects.tool_read(root, self.origin, 'job.txt')['text'], 'A')
            # 用户原话中的项目编号不变，首次写入的回执要按新工作树核对。
            tool = dict(name='write_project_file', arguments=json.dumps(dict(resource_id=self.origin)))
            body = dict(messages=[dict(role='assistant', tool_calls=[dict(id='one', function=tool)]),
                                  dict(role='tool', tool_call_id='one', content=json.dumps(
                                      dict(write, _harnessEvidence=dict(actionId='one', runId='run'))))])
            model = current_receipts.for_request(SimpleNamespace(dir=self.root / self.chat, run_id='run'), body)
            self.assertTrue(json.loads(model['messages'][-1]['content'])['ok'])
        with self.executor(self.chat) as root:
            current = managed_checkouts.manage(root, 'list')
            write = code_service.invoke(root, 'write', current['current'], create=True, relative_path='second.txt', text='2')
            self.assertTrue(write['ok'], write)
            self.assertEqual(self.folder(self.chat), first)
            self.assertEqual((first / 'second.txt').read_bytes(), b'2')
            self.assertEqual(len(current['items']), 2)
            second = managed_checkouts.manage(root, 'create', name='独立开发')
            self.assertNotEqual(second['current'], current['current'])
            path = self.folder(self.chat)
            write = code_service.invoke(root, 'write', second['current'], create=True, relative_path='job.txt', text='B')
            self.assertTrue(write['ok'], write)
            managed_checkouts.manage(root, 'select', checkout_id=current['current'])
            self.assertEqual(code_service.invoke(root, 'inspect', current['current'], relative_path='job.txt')['text'], 'A')
            self.assertEqual((path / 'job.txt').read_bytes(), b'B')
            self.assertFalse((self.repo / 'job.txt').exists())
        self.assertEqual(self.folder(self.chat), first)

    def test_request_follows_checkout_without_mutating_original_message_or_attachments(self):
        from loop import image_evidence
        from loop.provider import Msg

        with self.executor(self.chat) as root:
            raw = '请查看 ' + self.origin + '，保留原话'
            directory = self.root / self.chat
            text = projects.prepare_turn(directory, raw)
            _, parts = projects.display_input(directory, text, with_parts=True)
            question = Msg('user', text, context_parts=parts)
            receipt = Msg('tool', self.origin, tool_call_id='previous')
            image = image_evidence.model_message(dict(name='image.png', data_url='data:image/png;base64,QQ=='),
                                                 'picture', 'run')
            messages = image_evidence.for_submission([question, receipt], question, [image])
            before = messages[0].dump()
            for name in ('九折', '八折'):
                new = managed_checkouts.manage(root, 'create', name=name)
                snapshot = projects.scope(self.chat)['lastRun']
                origins = {id(messages[0]): question}
                projected = projects.project_checkout(messages, snapshot, origins)
                current = projected[0]
                self.assertIs(origins[id(current)], question)
                self.assertEqual(messages[0].dump(), before)
                self.assertIs(projected[1], receipt)
                self.assertEqual(current.content[1:], messages[0].content[1:])
                self.assertIn(('currentSend', ''), current.context_parts)
                prompt = current.content[0]['text']
                self.assertTrue(prompt.startswith(raw))
                listing = json.loads(prompt.split(projects.RESOURCE_NOTICE)[1])
                self.assertEqual([item['id'] for item in listing], [new['current']])
                self.assertEqual(listing[0]['path'], str(self.folder(self.chat)))
            managed_checkouts.manage(root, 'select', checkout_id=self.origin)
            snapshot = projects.scope(self.chat)['lastRun']
            self.assertIs(projects.project_checkout(messages, snapshot, {}), messages)

    def test_explicit_local_mode_stays_local(self):
        self.choose('select', checkoutId=self.origin)
        with self.executor(self.chat) as root:
            result = code_service.invoke(root, 'write', self.origin, create=True, relative_path='local.txt', text='local')
            self.assertTrue(result['ok'], result)
            self.assertEqual((self.repo / 'local.txt').read_bytes(), b'local')
            self.assertEqual(len(managed_checkouts.manage(root, 'list')['items']), 1)

    def test_switch_inside_a_run_publishes_each_sandbox_draft_to_its_own_checkout(self):
        chat = self.call('POST', body=dict(projectId=self.project['id'], sandboxDraft=True,
                                           permissionMode='auto'))[1]['id']
        with self.executor(chat) as root:
            run = current_call()['runId']
            first = code_service.invoke(root, 'write', self.origin, create=True, relative_path='job.txt', text='A')
            self.assertTrue(first.get('staged'), first)
            base = self.folder(chat)
            target = managed_checkouts.manage(root, 'create', name='另一个任务')
            second = code_service.invoke(root, 'write', target['current'], create=True, relative_path='job.txt', text='B')
            self.assertTrue(second.get('staged'), second)
            separate = self.folder(chat)
            self.assertFalse((base / 'job.txt').exists())
            self.assertFalse((separate / 'job.txt').exists())
            receipt = project_task_view.settle(chat, run, 'success')
            self.assertEqual([row['state'] for row in receipt], ['published', 'published'], receipt)
            self.assertTrue((base / 'job.txt').is_file(), receipt)
            self.assertEqual((base / 'job.txt').read_bytes(), b'A')
            self.assertEqual((separate / 'job.txt').read_bytes(), b'B')
            self.assertFalse((self.repo / 'job.txt').exists())

    def stage_secondary_pair(self, root, extra):
        targets = {}
        for label in ('first', 'second'):
            item = managed_checkouts.manage(root, 'create', name=label, resource_id=extra)
            rid = item['current']
            result = code_service.invoke(root, 'write', rid, relative_path='same.txt', text=label, create=True)
            self.assertTrue(result.get('staged'), result)
            path = Path(result['checkout']['path']) / 'same.txt'
            self.assertFalse(path.exists())
            targets[rid] = (path, label)
        self.assertEqual(len(targets), 2)
        return targets

    def test_secondary_drafts_publish_to_each_tree_even_without_primary(self):
        self.chat = self.local_draft()
        extra = self.attach_other_repository()
        self.authorize_extra(extra)
        status, response = self.call('POST', '/' + self.chat + '/scope',
                                     dict(projectId=self.project['id'], resourceIds=[extra]))
        self.assertEqual(status, 200, response)
        with self.executor(self.chat) as root:
            targets = self.stage_secondary_pair(root, extra)
            outcome = project_task_view.settle(self.chat, current_call()['runId'], 'success')
            self.assertEqual({r['resourceId']: r['state'] for r in outcome},
                             {rid: 'published' for rid in targets}, outcome)
        for path, text in targets.values():
            self.assertEqual(path.read_text(), text)
        self.assertFalse((self.root / 'other' / 'same.txt').exists())
        self.assertFalse((self.repo / 'same.txt').exists())

    def test_secondary_drafts_still_need_current_write_permission_after_switch(self):
        self.chat = self.local_draft()
        extra = self.attach_other_repository()
        self.authorize_extra(extra)
        with self.executor(self.chat) as root:
            targets = self.stage_secondary_pair(root, extra)
            url = '/api/v2/projects/' + self.project['id'] + '/resources/' + extra + '/permission'
            status, result = W.handle('POST', url, {}, dict(
                permission='read', write=False, execute=False, confirm=True), self.sv)
            self.assertEqual(status, 200, result)
            outcome = project_task_view.settle(self.chat, current_call()['runId'], 'success')
            self.assertEqual({r['resourceId']: (r['state'], r['code']) for r in outcome},
                             {rid: ('withheld', 'resource_denied') for rid in targets}, outcome)
        for path, _ in targets.values():
            self.assertFalse(path.exists())

    def local_draft(self):
        status, row = self.call('POST', body=dict(projectId=self.project['id'], worktreeMode='local',
                                                  sandboxDraft=True, permissionMode='auto'))
        self.assertEqual(status, 200, row)
        return row['id']

    def stage(self, root, name, text, revision=None):
        version = dict(create=True) if revision is None else dict(expected_revision=revision)
        result = code_service.invoke(root, 'write', self.origin, relative_path=name, text=text, **version)
        self.assertTrue(result.get('staged'), result)

    def test_peer_reading_does_not_block_check_and_undo_in_my_draft(self):
        projects.snapshot(self.chat)
        W.RT.register(self.root / self.chat, os.getpid())
        b = self.local_draft()
        with self.executor(b) as root:
            revision = W.file_read(self.ws, 'base.txt')['revision']
            write = code_service.invoke(root, 'write', self.origin, relative_path='base.txt',
                                        text='trial', expected_revision=revision)
            self.assertTrue(write.get('staged'), write)
            result = code_service.invoke(root, 'check', self.origin, capture_changes=False, timeout=15,
                                         argv=['python', '-c', "from pathlib import Path; print(Path('base.txt').read_text())"])
            self.assertTrue(result['ok'], result)
            operations = self.call('GET', '/' + b + '/code-operations')[1]['operations']
            check = next(op for op in operations if op['id'] == result['operationId'])
            self.assertEqual(check['result']['text'].strip(), 'trial')
            undo = code_service.invoke(root, 'restore', self.origin, source_operation_id=write['operationId'])
            self.assertTrue(undo['ok'], undo)
            self.assertEqual(projects.tool_read(root, self.origin, 'base.txt')['text'], 'base')
            self.assertEqual((self.repo / 'base.txt').read_bytes(), b'base')

    def test_editor_save_during_peer_run_still_rejects_stale_file(self):
        projects.snapshot(self.chat)
        W.RT.register(self.root / self.chat, os.getpid())
        route = '/api/v2/workspaces/' + W.register(str(self.repo))['id'] + '/file'
        version = W.file_read(self.ws, 'base.txt')['revision']
        body = dict(path='base.txt', expectedRevision=version, text='my edit')
        status, result = W.handle('POST', route, {}, body, self.sv)
        self.assertEqual(status, 200, result)
        status, result = W.handle('POST', route, {}, dict(body, text='stale'), self.sv)
        self.assertEqual(status, 409, result)
        self.assertNotEqual(result.get('code'), 'writer_busy')
        self.assertEqual((self.repo / 'base.txt').read_bytes(), b'my edit')

    def test_different_files_publish_while_both_chats_are_active_in_one_checkout(self):
        runs = {}
        for ident in (self.local_draft(), self.local_draft()):
            W.RT.register(self.root / ident, os.getpid())
            with self.executor(ident) as root:
                self.stage(root, ident + '.txt', ident)
                runs[ident] = current_call()['runId']
        for ident, run_id in runs.items():
            receipt, = project_task_view.settle(ident, run_id, 'success')
            self.assertEqual(receipt['state'], 'published', receipt)
            self.assertEqual((self.repo / (ident + '.txt')).read_text(), ident)

    def test_manual_draft_can_publish_and_roll_back_while_peer_is_thinking(self):
        projects.snapshot(self.chat)
        W.RT.register(self.root / self.chat, os.getpid())
        b = self.local_draft()
        with self.executor(b) as root:
            self.stage(root, 'mine.txt', 'B')
            row, = project_task_view.settle(b, current_call()['runId'], 'paused')
        base = '/' + b + '/project-work/'
        for kind, action in [('drafts', 'writeback'), ('rollbacks', 'rollback')]:
            status, result = self.call('POST', base + kind + '/' + row['draftId'], dict(action=action, confirm=True))
            self.assertEqual(status, 200, result)
            self.assertEqual((self.repo / 'mine.txt').exists(), action == 'writeback')

    def test_conflicting_file_withholds_entire_draft_even_when_peer_stays_active(self):
        a, b = self.local_draft(), self.local_draft()
        version = W.file_read(self.ws, 'base.txt')['revision']
        with self.executor(a) as root:
            self.stage(root, 'mine.txt', 'only A')
            self.stage(root, 'base.txt', 'A', version)
            run_a = current_call()['runId']
        W.RT.register(self.root / b, os.getpid())
        with self.executor(b) as root:
            self.stage(root, 'base.txt', 'B', version)
            first, = project_task_view.settle(b, current_call()['runId'], 'success')
            self.assertEqual(first['state'], 'published', first)
        row, = project_task_view.settle(a, run_a, 'success')
        self.assertEqual((row['state'], row['code']), ('withheld', 'revision_conflict'), row)
        status, result = self.call('POST', '/' + a + '/project-work/drafts/' + row['draftId'],
                                   dict(action='writeback', confirm=True))
        self.assertEqual((status, result['code']), (409, 'revision_conflict'), result)
        self.assertFalse((self.repo / 'mine.txt').exists())
        self.assertEqual((self.repo / 'base.txt').read_bytes(), b'B')

    def test_another_checkout_write_does_not_block_sending_or_reading(self):
        with (FileLock(W.writer_lock_path(self.repo)),
              patch.object(self.sv, '_continue', server._continue),
              patch.object(server, '_active_proc', return_value=None),
              patch.object(server, '_continue_unlocked', return_value=(200, dict(started=True)))):
            status, result = self.call('POST', '/' + self.chat + '/send', dict(text='看看项目当前情况'))
            self.assertEqual(status, 200, result)
            with self.executor(self.chat) as root:
                self.assertEqual(projects.tool_read(root, self.origin, 'base.txt')['text'], 'base')

    def test_two_chats_explicitly_sharing_the_original_recheck_file_version(self):
        self.choose('select', checkoutId=self.origin)
        b = self.call('POST', body=dict(projectId=self.project['id'], worktreeMode='local'))[1]['id']
        revision = W.file_read(self.ws, 'base.txt')['revision']
        for owner, text in [(self.chat, 'first'), (b, 'second')]:
            with self.executor(owner) as root:
                result = code_service.invoke(root, 'write', self.origin, relative_path='base.txt',
                                             text=text, expected_revision=revision)
                self.assertEqual(result['ok'], owner == self.chat, result)
        self.assertEqual((self.repo / 'base.txt').read_bytes(), b'first')
        with self.executor(b) as root:
            updated = W.file_read(self.ws, 'base.txt')['revision']
            result = code_service.invoke(root, 'write', self.origin, relative_path='base.txt',
                                         text='second', expected_revision=updated)
            self.assertTrue(result['ok'], result)
            self.assertEqual((self.repo / 'base.txt').read_bytes(), b'second')

    def test_first_automatic_edit_inherits_disk_revision_and_untracked_files(self):
        W.git(self.ws, ['config', 'core.autocrlf', 'true'])
        (self.repo / '.gitignore').write_bytes(b'ignored/\n')
        (self.repo / 'ignored').mkdir()
        (self.repo / 'ignored' / 'secret').write_bytes(b'not part of the project')
        (self.repo / 'new.txt').write_bytes(b'new file')
        original = self.repo / 'base.txt'
        original.write_bytes(b'staged')
        W.git(self.ws, ['add', 'base.txt'])
        original.write_bytes(b'working copy\nsecond line\n')
        with self.executor(self.chat) as root:
            read = projects.tool_read(root, self.origin, 'base.txt')
            self.assertEqual(read['text'], 'working copy\nsecond line\n')
            self.assertEqual(self.folder(self.chat), self.repo)
            result = code_service.invoke(root, 'write', self.origin, relative_path='base.txt',
                                         expected_revision=W.digest(original.read_bytes()), text='edited')
            self.assertTrue(result['ok'], result)
        target = self.folder(self.chat)
        self.assertNotEqual(target, self.repo)
        self.assertEqual((target / 'base.txt').read_bytes(), b'edited')
        self.assertEqual((target / 'new.txt').read_bytes(), b'new file')
        self.assertFalse((target / 'ignored').exists())
        self.assertEqual(original.read_bytes(), b'working copy\nsecond line\n')
        self.assertEqual(W.git(self.ws, ['show', ':base.txt']).stdout, b'staged')

    def test_automatic_edit_keeps_lf_revision_when_git_would_check_out_crlf(self):
        W.git(self.ws, ['config', 'core.autocrlf', 'true'])
        original = self.repo / 'base.txt'
        original.write_bytes(b'original\n')
        W.git(self.ws, ['add', 'base.txt'])
        W.git(self.ws, ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '-m', 'line endings'])
        self.assertEqual(W.git(self.ws, ['status', '--porcelain']).stdout, b'')
        with self.executor(self.chat) as root:
            previous = W.file_read(self.ws, 'base.txt')['revision']
            result = code_service.invoke(root, 'write', self.origin, relative_path='base.txt',
                                         expected_revision=previous, text='edited')
            self.assertTrue(result['ok'], result)
        self.assertEqual((self.folder(self.chat) / 'base.txt').read_bytes(), b'edited')
        self.assertEqual(original.read_bytes(), b'original\n')

    def test_automatic_edit_still_rejects_a_real_change_after_the_read(self):
        with self.executor(self.chat) as root:
            previous = W.file_read(self.ws, 'base.txt')['revision']
            (self.repo / 'base.txt').write_bytes(b'another edit')
            result = code_service.invoke(root, 'write', self.origin, relative_path='base.txt',
                                         expected_revision=previous, text='stale')
            self.assertEqual(result.get('code'), 'revision_conflict', result)
        for folder in (self.repo, self.folder(self.chat)):
            self.assertEqual((folder / 'base.txt').read_bytes(), b'another edit')

    def test_create_from_current_uses_selected_tree_head_and_its_own_changes(self):
        (self.repo / 'base.txt').write_bytes(b'original pending')
        self.choose('create', name='开发')
        selected = self.folder(self.chat)
        self.assertEqual((selected / 'base.txt').read_bytes(), b'base')
        branch = dict(path=str(selected))
        (selected / 'feature.txt').write_bytes(b'feature')
        W.git(branch, ['add', '.'])
        W.git(branch, ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                       'commit', '-m', 'feature'])
        (selected / 'base.txt').unlink()
        (selected / 'demo.txt').write_bytes(b'local')
        self.choose('create', name='试验', source='current')
        derived = self.folder(self.chat)
        self.assertNotEqual(derived, selected)
        self.assertEqual(W.git_head(dict(path=str(derived)))['head'], W.git_head(branch)['head'])
        self.assertEqual((derived / 'feature.txt').read_bytes(), b'feature')
        self.assertFalse((derived / 'base.txt').exists())
        self.assertEqual((derived / 'demo.txt').read_bytes(), b'local')
        self.choose('create', name='独立任务', source='committed')
        self.assertEqual((self.folder(self.chat) / 'base.txt').read_bytes(), b'base')
        self.assertFalse((self.folder(self.chat) / 'feature.txt').exists())
        self.assertEqual((self.repo / 'base.txt').read_bytes(), b'original pending')

    def test_current_content_allows_files_and_directories_to_exchange_places(self):
        leaf = self.repo / '文档' / 'old' / 'notes.txt'
        leaf.parent.mkdir(parents=True)
        leaf.write_bytes(b'old')
        W.git(self.ws, ['add', '.'])
        W.git(self.ws, ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '-m', 'folder'])
        leaf.unlink()
        leaf.parent.rmdir()
        leaf.parent.parent.rmdir()
        (self.repo / '文档').write_bytes(b'now a file')
        (self.repo / 'base.txt').unlink()
        (self.repo / 'base.txt').mkdir()
        (self.repo / 'base.txt' / 'nested').write_bytes(b'now a directory')
        self.choose('create', name='新布局', source='current')
        for root in (self.repo, self.folder(self.chat)):
            self.assertEqual((root / '文档').read_bytes(), b'now a file')
            self.assertEqual((root / 'base.txt' / 'nested').read_bytes(), b'now a directory')

    def test_model_chooses_current_disk_version_of_one_attached_repository(self):
        extra = self.attach_other_repository()
        self.authorize_extra(extra)
        self.location(extra, 'create', name='附加仓开发')
        selected = next(r for r in projects.scope(self.chat)['resources'] if r.get('worktreeOf') == extra)
        Path(selected['path'], 'file.bin').write_bytes(b'\0attached')
        with self.executor(self.chat) as root:
            copy = managed_checkouts.manage(root, 'create', name='演示', resource_id=extra, source='current')
            folder = next(r['path'] for r in copy['items'] if r['id'] == copy['current'])
            self.assertNotEqual(folder, selected['path'])
            self.assertEqual(Path(folder, 'file.bin').read_bytes(), b'\0attached')
            self.assertEqual(self.location(self.origin), ('auto', self.origin))

    def test_fork_uses_current_worktree_with_pending_changes_and_profile(self):
        self.choose('create', name='开发')
        parent = self.folder(self.chat)
        W.git({'path': str(parent)}, ['rm', 'base.txt'])
        (parent / 'staged.txt').write_bytes(b'work')
        W.git({'path': str(parent)}, ['add', 'staged.txt'])
        (parent / 'staged.txt').write_bytes(b'later')
        (parent / 'new.txt').write_bytes(b'new file')
        (parent / '.gitignore').write_text('ignored.tmp\n')
        (parent / 'ignored.tmp').write_bytes(b'local')
        mode = permissions.profile(self.chat)
        self.call('POST', '/' + self.chat + '/permissions', dict(mode='auto', sandboxDraft=True,
                  expectedRevision=mode['revision'], confirm=True))
        code, child = self.call('POST', '/' + self.chat + '/fork')
        self.assertEqual(code, 200, child)
        fork = self.folder(child['id'])
        self.assertNotIn(fork, (parent, self.repo))
        self.assertFalse((fork / 'base.txt').exists())
        self.assertFalse((fork / 'ignored.tmp').exists())
        self.assertEqual((fork / 'staged.txt').read_bytes(), b'later')
        self.assertEqual((fork / 'new.txt').read_bytes(), b'new file')
        (fork / 'new.txt').write_bytes(b'child')
        self.assertEqual((parent / 'new.txt').read_bytes(), b'new file')
        self.assertEqual(permissions.profile(child['id'])['mode'], 'auto')
        self.assertTrue(permissions.profile(child['id'])['sandboxDraft'])

    def test_fork_copies_both_selected_checkouts_at_disk_state_without_sandbox_drafts(self):
        extra = self.attach_other_repository()
        self.authorize_extra(extra)
        self.choose('create', name='主仓起点')
        self.location(extra, 'create', name='附加仓起点')
        mode = permissions.profile(self.chat)
        self.call('POST', '/' + self.chat + '/permissions', dict(
            mode='auto', sandboxDraft=True, expectedRevision=mode['revision'], confirm=True))
        sources = {row['worktreeOf']: row for row in projects.scope(self.chat)['resources']}
        other = sources[extra]
        Path(other['path'], 'only-here.txt').write_bytes(b'branch HEAD')
        W.git(other, ['add', 'only-here.txt'])
        W.git(other, ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'change'])
        with self.executor(self.chat) as root:
            run = current_call()['runId']
            for rid, row in sources.items():
                Path(row['path'], 'marker.txt').write_text(rid)
                result = code_service.invoke(root, 'write', row['id'], create=True,
                                             relative_path='private.txt', text='draft')
                self.assertTrue(result.get('staged'), result)
            status, child = self.call('POST', '/' + self.chat + '/fork')
            outcomes = project_task_view.settle(self.chat, run, 'success')
            self.assertEqual([outcome['state'] for outcome in outcomes], ['published', 'published'])
        self.assertEqual(status, 200, child)
        copies = {row['worktreeOf']: row for row in projects.scope(child['id'])['resources']}
        self.assertEqual(set(copies), {self.origin, extra})
        self.assertEqual(Path(copies[extra]['path'], 'only-here.txt').read_bytes(), b'branch HEAD')
        with self.executor(child['id']) as root:
            for rid, row in copies.items():
                source = Path(sources[rid]['path'])
                copy = Path(row['path'])
                self.assertNotEqual(copy, source)
                self.assertEqual(projects.tool_read(root, row['id'], 'marker.txt')['text'], rid)
                self.assertEqual((source / 'private.txt').read_text(), 'draft')
                self.assertFalse((copy / 'private.txt').exists())
                (copy / 'marker.txt').write_text('child')
                self.assertEqual((source / 'marker.txt').read_text(), rid)
        for original in (self.repo, self.root / 'other'):
            self.assertFalse((original / 'marker.txt').exists())

    def test_fork_respects_secondary_only_and_empty_selections_and_read_only_access(self):
        extra = self.attach_other_repository()
        repo = self.root / 'other'
        (repo / 'pending.txt').write_bytes(b'work')
        for ids in ([extra], []):
            projects.set_scope(self.chat, dict(projectId=self.project['id'], resourceIds=ids), self.sv)
            status, child = self.call('POST', '/' + self.chat + '/fork')
            self.assertEqual(status, 200, child)
            selected = projects.scope(child['id'])
            self.assertEqual([r.get('worktreeOf') or r['id'] for r in selected['resources']], ids)
            self.assertNotIn('checkoutAccess', selected)
            if ids:
                row, = selected['resources']
                self.assertNotEqual(Path(row['path']), repo)
                with self.executor(child['id']) as root:
                    self.assertEqual(projects.tool_read(root, row['id'], 'pending.txt')['text'], 'work')
                    denied = code_service.invoke(root, 'write', row['id'], create=True,
                                                 relative_path='denied.txt', text='no')
                    self.assertEqual(denied['code'], 'resource_denied', denied)

    def test_fork_rolls_back_prior_checkout_when_next_repository_rejects_branch(self):
        self.attach_other_repository()
        other = dict(path=str(self.root / 'other'))
        # 已有 agent 分支时，Git 无法创建同名目录下的 agent/chat-...。
        W.git(other, ['branch', 'agent'])
        parent = self.choose('create', name='仍需保留')['current']
        (self.folder(self.chat) / 'marker.txt').write_text('keep')

        def state():
            return ([(W.git(repo, ['worktree', 'list', '--porcelain']).stdout,
                      W.git(repo, ['branch', '--list']).stdout) for repo in (self.ws, other)],
                    set(managed_checkouts.checkout_root().iterdir()),
                    {key for key, w in W.registry()['workspaces'].items() if w['kind'] == 'worktree'},
                    set(W.registry()['threads']))

        before = state()
        status, result = self.call('POST', '/' + self.chat + '/fork')
        self.assertEqual((status, result.get('code')), (409, 'git_error'), result)
        self.assertEqual(state(), before)
        self.assertEqual(self.location(self.origin), ('manual', parent))
        self.assertEqual((self.folder(self.chat) / 'marker.txt').read_text(), 'keep')

    def test_many_dirty_checkouts_switch_without_merging(self):
        self.assertEqual(self.folder(self.chat), self.repo)
        (self.repo / 'local.txt').write_bytes(b'only local')
        first = self.choose('create', name='前端')['current']
        frontend = self.folder(self.chat)
        self.assertFalse((frontend / 'local.txt').exists())
        (frontend / 'base.txt').write_bytes(b'frontend')
        second = self.choose('create', name='后台')['current']
        backend = self.folder(self.chat)
        self.assertNotEqual(frontend, backend)
        (backend / 'base.txt').write_bytes(b'backend')
        choices = self.choose('select', checkoutId=first)
        self.assertEqual({row['id'] for row in choices['items']}, {self.origin, first, second})
        self.assertEqual(action_review.allowed_resources(self.chat)[second]['path'], str(backend))
        self.assertEqual((self.folder(self.chat) / 'base.txt').read_bytes(), b'frontend')
        self.choose('select', checkoutId=self.origin)
        self.assertEqual(self.folder(self.chat), self.repo)
        self.assertEqual((self.repo / 'base.txt').read_bytes(), b'base')
        self.choose('select', checkoutId=second)
        self.assertEqual((self.folder(self.chat) / 'base.txt').read_bytes(), b'backend')
        self.assertEqual(projects.scope(self.chat)['resources'][0]['name'], '后台')
        other = self.call('POST', body=dict(projectId=self.project['id']))[1]['id']
        self.assertEqual(self.call('POST', '/' + other + '/worktree-session',
                                   dict(operation='select', resourceId=self.origin, checkoutId=first))[0], 404)

    def attach_other_repository(self):
        other = self.root / 'other'
        other.mkdir()
        ws = dict(path=str(other))
        W.git(ws, ['init', '-b', 'dev'])
        W.git(ws, ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                   'commit', '--allow-empty', '-m', 'base'])
        status, linked = W.handle('POST', '/api/v2/workroom/attach-repository', {}, dict(
            conversationId=self.chat, confirm=True, path=str(other),
            scopeRevision=projects.scope(self.chat)['revision']), self.sv)
        self.assertEqual(status, 200, linked)
        return linked['resourceId']

    def location(self, origin, operation=None, **kwargs):
        url = '/api/v2/conversations/threads/' + self.chat + '/worktree-session'
        if operation:
            status, selected = W.handle('POST', url, {}, dict(
                resourceId=origin, operation=operation, **kwargs), self.sv)
        else:
            status, selected = W.handle('GET', url, dict(
                resource=[origin], view=['choices']), {}, self.sv)
        self.assertEqual(status, 200, selected)
        return selected['mode'], selected['current']

    def test_secondary_tree_before_first_write_preserves_primary_auto(self):
        extra = self.attach_other_repository()
        parked = self.location(extra, 'create', name='附加仓任务')
        self.assertEqual(parked[0], 'manual')
        self.assertEqual(self.location(self.origin), ('auto', self.origin))
        with self.executor(self.chat) as root:
            write = code_service.invoke(root, 'write', self.origin, create=True, relative_path='job.txt', text='A')
            self.assertTrue(write['ok'], write)
        self.assertFalse((self.repo / 'job.txt').exists())
        self.assertEqual(Path(write['checkout']['path'], 'job.txt').read_bytes(), b'A')
        self.assertEqual(self.location(extra), parked)

    def test_primary_write_before_secondary_switch_keeps_both_choices(self):
        extra = self.attach_other_repository()
        with self.executor(self.chat) as root:
            write = code_service.invoke(root, 'write', self.origin, create=True, relative_path='job.txt', text='A')
            self.assertTrue(write['ok'], write)
        auto = self.location(self.origin)
        self.assertEqual(auto, ('auto', write['checkout']['resourceId']))
        self.location(extra, 'create', name='附加仓任务')
        self.assertEqual(self.location(self.origin), auto)
        self.location(extra, 'select', checkoutId=extra)
        self.assertEqual(self.location(self.origin), auto)
        self.choose('select', checkoutId=self.origin)
        self.location(extra, 'auto')
        self.assertEqual(self.location(self.origin), ('local', self.origin))
        with self.executor(self.chat) as root:
            write = code_service.invoke(root, 'write', self.origin, create=True, relative_path='local.txt', text='B')
            self.assertTrue(write['ok'], write)
        self.assertEqual((self.repo / 'local.txt').read_bytes(), b'B')
        self.assertEqual(self.location(extra), ('auto', extra))

    def authorize_extra(self, extra):
        url = '/api/v2/projects/' + self.project['id'] + '/resources/' + extra + '/permission'
        status, result = W.handle('POST', url, {}, dict(
            permission='read', write=True, execute=True, confirm=True), self.sv)
        self.assertEqual(status, 200, result)

    def test_secondary_auto_waits_for_a_permitted_write(self):
        extra = self.attach_other_repository()
        self.location(extra, 'auto')
        with self.executor(self.chat) as root:
            result = code_service.invoke(root, 'write', extra, create=True, relative_path='deny.txt', text='x')
            self.assertEqual(result['code'], 'resource_denied', result)
        self.assertEqual(self.location(extra), ('auto', extra))
        self.assertFalse((self.root / 'other' / 'deny.txt').exists())

    def test_dual_auto_checkout_projects_each_root_and_keeps_aliases_for_one_run(self):
        from loop.provider import Msg

        extra = self.attach_other_repository()
        self.authorize_extra(extra)
        self.location(extra, 'auto')
        with self.executor(self.chat) as root:
            directory = self.root / self.chat
            text = projects.prepare_turn(directory, '两个仓同名文件')
            _, parts = projects.display_input(directory, text, with_parts=True)
            question = Msg('user', text, context_parts=parts)
            checkouts = {}
            for origin, content in ((extra, 'secondary'), (self.origin, 'primary')):
                result = code_service.invoke(root, 'write', origin, create=True, relative_path='same.txt', text=content)
                self.assertTrue(result['ok'], result)
                checkouts[origin] = result['checkout']
                self.assertEqual(self.location(origin), ('auto', result['checkout']['resourceId']))
                self.assertEqual(Path(result['checkout']['path'], 'same.txt').read_text(), content)
                snapshot = projects.scope(self.chat)['lastRun']
                projected, = projects.project_checkout([question], snapshot, {})
                listing = json.loads(projected.content.split(projects.RESOURCE_NOTICE)[1])
                self.assertEqual([r['id'] for r in listing], [r['id'] for r in snapshot['resources']])
            self.assertEqual(projects.tool_read(root, extra, 'same.txt')['text'], 'secondary')
            self.assertEqual(projects.tool_read(root, self.origin, 'same.txt')['text'], 'primary')
        self.assertFalse((self.repo / 'same.txt').exists())
        self.assertFalse((self.root / 'other' / 'same.txt').exists())
        with self.executor(self.chat) as root:
            self.assertEqual(projects.active_code_id(projects.conversation(self.chat), extra), extra)
            self.assertEqual(projects.tool_read(root, checkouts[extra]['resourceId'], 'same.txt')['text'], 'secondary')

    def test_secondary_command_checkout_reclaims_without_changing_primary_local_mode(self):
        from loop import checkout_reclaim, project_shell

        extra = self.attach_other_repository()
        self.authorize_extra(extra)
        self.choose('select', checkoutId=self.origin)
        self.location(extra, 'auto')
        with self.executor(self.chat) as root:
            _, resource, ws, _, _ = project_shell._resolve_shell_target(root, extra, None)
            self.assertNotEqual(resource['id'], extra)
            self.assertEqual(self.location(self.origin), ('local', self.origin))
        path = Path(ws['path'])
        (path / 'done.txt').write_bytes(b'done')
        W.git(ws, ['add', 'done.txt'])
        W.git(ws, ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'done'])
        W.git(dict(path=str(self.root / 'other')), ['merge', '--ff-only', W.git_head(ws)['head']])
        self.assertEqual(checkout_reclaim.sweep(self.sv), [resource['id']])
        self.assertFalse(path.exists())
        self.assertEqual(self.location(extra), ('auto', extra))
        self.assertEqual(self.location(self.origin), ('local', self.origin))

    def test_model_targets_secondary_checkout_and_projects_repeated_switches(self):
        from loop.provider import Msg

        extra = self.attach_other_repository()
        self.authorize_extra(extra)
        first = self.location(extra, 'create', name='附加仓第一件事')[1]
        with self.executor(self.chat) as root:
            directory = self.root / self.chat
            text = projects.prepare_turn(directory, '在附加仓做第二件事')
            _, parts = projects.display_input(directory, text, with_parts=True)
            question = Msg('user', text, context_parts=parts)

            def check_locations(main, secondary):
                snapshot = projects.scope(self.chat)['lastRun']
                projected, = projects.project_checkout([question], snapshot, {})
                listing = json.loads(projected.content.split(projects.RESOURCE_NOTICE)[1])
                self.assertEqual({r['id'] for r in listing}, {main, secondary})
                self.assertEqual(listing, snapshot['resources'])
                self.assertEqual(question.content, text)

            listed = managed_checkouts.manage(root, 'list')
            self.assertEqual(listed['current'], self.origin)
            by_id = {r['resourceId']: r for r in listed['repositories']}
            self.assertTrue(by_id[self.origin]['primary'])
            self.assertFalse(by_id[extra]['primary'])
            self.assertEqual(by_id[extra]['current'], first)
            self.assertNotIn('path', by_id[extra])
            second = managed_checkouts.manage(root, 'create', resource_id=first, name='附加仓第二件事')
            self.assertEqual(second['resourceId'], extra)
            self.assertEqual(second['items'][0]['id'], extra)
            check_locations(self.origin, second['current'])
            saved = code_service.invoke(root, 'write', second['current'], create=True, relative_path='job.txt', text='B')
            self.assertTrue(saved['ok'], saved)
            main = managed_checkouts.manage(root, 'create', name='主仓任务')['current']
            check_locations(main, second['current'])
            managed_checkouts.manage(root, 'select', resource_id=extra, checkout_id=extra)
            check_locations(main, extra)
            managed_checkouts.manage(root, 'select', resource_id=extra, checkout_id=first)
            check_locations(main, first)
            self.assertEqual(projects.active_code_id(projects.conversation(self.chat), extra), extra)
            managed_checkouts.manage(root, 'auto', resource_id=extra)
            check_locations(main, extra)
            automatic = code_service.invoke(root, 'write', extra, create=True, relative_path='job.txt', text='C')
            self.assertTrue(automatic['ok'], automatic)
            check_locations(main, automatic['checkout']['resourceId'])
            self.assertEqual(projects.tool_read(root, extra, 'job.txt')['text'], 'C')
            managed_checkouts.manage(root, 'select', resource_id=extra, checkout_id=second['current'])
            self.assertEqual(projects.tool_read(root, second['current'], 'job.txt')['text'], 'B')
            self.assertEqual(projects.active_code_id(projects.conversation(self.chat), extra), extra)
            self.assertEqual(self.location(self.origin), ('manual', main))
        self.assertFalse((self.repo / 'job.txt').exists())
        self.assertFalse((self.root / 'other' / 'job.txt').exists())

    def test_model_checkout_does_not_redirect_other_or_unauthorized_repositories(self):
        extra = self.attach_other_repository()
        with self.executor(self.chat) as root:
            self.assertEqual(managed_checkouts.manage(root, 'list', resource_id=extra)['current'], extra)
            with self.assertRaises(W.Problem) as denied:
                managed_checkouts.manage(root, 'create', resource_id=extra, name='不应创建')
            self.assertEqual(denied.exception.code, 'resource_denied')
            with self.assertRaises(W.Problem):
                managed_checkouts.manage(root, 'auto', resource_id='unknown')
            with self.assertRaises(W.Problem):
                managed_checkouts.manage(root, 'select', checkout_id=extra)
            self.assertEqual(self.location(extra), ('local', extra))
            self.assertEqual(self.location(self.origin), ('auto', self.origin))

    def test_model_switches_explicit_repository_even_without_a_selected_primary(self):
        from loop.provider import Msg

        extra = self.attach_other_repository()
        self.authorize_extra(extra)
        projects.set_scope(self.chat, dict(projectId=self.project['id'], resourceIds=[extra]), self.sv)
        with self.executor(self.chat) as root:
            directory = self.root / self.chat
            text = projects.prepare_turn(directory, '仅换附加仓')
            _, parts = projects.display_input(directory, text, with_parts=True)
            question = Msg('user', text, context_parts=parts)
            selected = managed_checkouts.manage(root, 'create', resource_id=extra, name='新任务')
            snapshot = projects.scope(self.chat)['lastRun']
            self.assertNotIn('checkoutAccess', snapshot)
            projected, = projects.project_checkout([question], snapshot, {})
            listing = json.loads(projected.content.split(projects.RESOURCE_NOTICE)[1])
            self.assertEqual([row['id'] for row in listing], [selected['current']])
            self.assertEqual(listing[0]['path'], next(i['path'] for i in selected['items'] if i['id'] == selected['current']))
            with self.assertRaises(W.Problem):
                managed_checkouts.manage(root, 'create', name='不能默认改到附加仓')
