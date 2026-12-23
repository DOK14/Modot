"""Real directory allocation, per-conversation scopes, and existing write protection."""
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from tools.test_conversations import ConversationFixture
from loop import code_service as C, projects, project_workroom as R, work_folders as F, workbench as W
from loop.tools import reset_call, set_call


class WorkFolderTests(ConversationFixture, unittest.TestCase):
    def chat(self, **body):
        return self.call('POST', body=dict(workFolder=True, **body))[1]

    def test_default_beside_system_data_and_lazy_creation(self):
        view = F.settings()
        self.assertEqual(Path(view['path']), self.root / 'workspaces')
        self.assertFalse(Path(view['path']).exists())
        thread = self.chat()
        scope = projects.scope(thread['id'])
        resource = scope['resources'][0]
        self.assertIsNone(scope['projectId'])
        self.assertEqual(Path(resource['path']).parent, self.root / 'workspaces' / 'conversations')
        self.assertTrue(resource['write'] and resource['execute'])
        self.assertEqual(list(Path(resource['path']).iterdir()), [])
        metadata = Path(W.workspace(projects.conversation(thread['id'])['workspaceId'])['path'])
        self.assertTrue(metadata.is_relative_to(W.home() / 'conversations'))
        self.assertNotEqual(metadata, Path(resource['path']))

    def test_project_name_collision_never_overwrites_and_conversations_share_root(self):
        first = projects.route('POST', ['projects'], dict(name='项目 example', createFolder=True))[1]
        resource = first['resources'][first['folderResourceId']]
        path = Path(resource['path'])
        self.assertEqual(path, self.root / 'workspaces' / 'projects' / first['name'])
        (path / 'user.txt').write_text('KEEP')
        second = projects.route('POST', ['projects'], dict(name=first['name'], createFolder=True))[1]
        self.assertNotEqual(first['id'], second['id'])
        self.assertTrue(second['name'].endswith('(2)'))
        self.assertEqual((path / 'user.txt').read_text(), 'KEEP')
        self.assertIn('permissionAt', resource)
        projected = {key: value for key, value in resource.items() if key != 'permissionAt'}
        for _ in range(2):
            thread = self.chat(projectId=first['id'])
            self.assertEqual(projects.scope(thread['id'])['resources'], [projected])
            self.assertNotIn('workResource', projects.conversation(thread['id']))
        self.assertFalse((self.root / 'workspaces' / 'conversations').exists())
        self.assertFalse((path / '.git').exists())

    def test_allocation_rejects_paths_and_concurrent_names_stay_unique(self):
        before = W.registry()
        for name in ('../escape', 'a/b', 'a\\b', 'C:root', 'CON.txt', 'NUL', '..', '', ' x', 'x.', 'x\x00'):
            with self.subTest(name=name), self.assertRaises(W.Problem):
                projects.route('POST', ['projects'], dict(name=name, createFolder=True))
        self.assertEqual(before, W.registry())
        self.assertFalse((self.root / 'workspaces').exists())
        with ThreadPoolExecutor(max_workers=5) as pool:
            paths = list(pool.map(lambda _: F.create('projects', 'parallel'), range(8)))
        self.assertEqual(len(set(paths)), 8)
        self.assertTrue(all(p.parent == self.root / 'workspaces' / 'projects' for p in paths))

    def test_root_change_only_affects_future_folders_and_is_persisted(self):
        thread = self.chat()
        previous = projects.scope(thread['id'])['resources'][0]
        file = Path(previous['path']) / 'preserved.txt'
        file.write_text('DO NOT MOVE')
        new = self.root / 'other-work'
        new.mkdir()
        F.configure(str(new))
        self.assertEqual(F.settings()['path'], str(new))
        self.assertEqual(json.loads((W.home() / 'work-folders.json').read_text())['path'], str(new))
        following = self.chat()
        self.assertTrue(Path(projects.scope(following['id'])['resources'][0]['path']).is_relative_to(new))
        self.assertEqual(projects.scope(thread['id'])['resources'], [previous])
        self.assertEqual(file.read_text(), 'DO NOT MOVE')

    def test_private_scope_shared_workroom_and_real_agent_edits_preserve_conflicts(self):
        first, second = self.chat(), self.chat()
        resource = projects.scope(first['id'])['resources'][0]
        other = projects.scope(second['id'])['resources'][0]
        self.assertNotEqual(resource['path'], other['path'])
        self.assertIsNone(projects.retained_code(second['id'], resource['id']))
        view = R.context(first['id'])
        opened = R.open_root(dict(conversationId=first['id'], resourceId=resource['id'], scopeRevision=view['scopeRevision']))
        self.assertIsNone(opened['projectId'])
        self.assertEqual(opened['path'], resource['path'])
        with self.assertRaises(W.Problem):
            R.open_root(dict(conversationId=second['id'], resourceId=resource['id'], scopeRevision=R.context(second['id'])['scopeRevision']))
        projects.snapshot(first['id'])
        execution_root = Path(W.workspace(projects.conversation(first['id'])['workspaceId'])['path'])
        file = Path(resource['path']) / 'sample.py'
        file.write_text('VALUE = 1\n')
        token = set_call(dict(sessionId=first['id'], runId='a'*32, actionId='b'*32, role='executor'))
        try:
            read = C.invoke(execution_root, 'inspect', resource['id'], relative_path='sample.py')
            result = C.invoke(execution_root, 'edit', resource['id'], relative_path='sample.py',
                              expected_revision=read['revision'], old_text='VALUE = 1', new_text='VALUE = 2')
            self.assertNotEqual(result.get('ok'), False, result)
            self.assertEqual(file.read_text(), 'VALUE = 2\n')
            file.write_text('VALUE = 9\n# HUMAN\n')
            stale = C.invoke(execution_root, 'edit', resource['id'], relative_path='sample.py',
                             expected_revision=read['revision'], old_text='VALUE = 1', new_text='VALUE = 3')
            self.assertFalse(stale['ok'], stale)
            self.assertIn('HUMAN', file.read_text())
            denied = C.invoke(execution_root, 'inspect', other['id'], relative_path='sample.py')
            self.assertFalse(denied['ok'], denied)
        finally:
            reset_call(token)

    def test_old_chat_explicit_creation_is_idempotent_and_restricted(self):
        thread = self.call('POST')[1]
        self.assertEqual(projects.scope(thread['id'])['resources'], [])
        first = F.ensure_conversation(thread['id'])
        self.assertEqual(first, F.ensure_conversation(thread['id']))
        self.assertEqual(len(list(Path(first['path']).parent.iterdir())), 1)
        for flag in ('readonlyEvidence', 'subtaskOf', 'archived'):
            other = self.call('POST')[1]
            W.change_registry(lambda data: data['threads'][other['id']].update({flag: True}))
            with self.assertRaises(W.Problem): F.ensure_conversation(other['id'])
        active = self.call('POST')[1]
        with patch.object(C.RuntimeView, '_resolve_sid', return_value=self.root / active['id']), \
             patch.object(W.RT, 'status', return_value={'active': True}):
            with self.assertRaises(W.Problem) as caught: F.ensure_conversation(active['id'])
        self.assertEqual(caught.exception.code, 'active_run')
        self.assertNotIn('workResource', projects.conversation(active['id']))

    def test_project_switch_retains_private_history_without_exposing_it_to_other_chats(self):
        thread = self.chat()
        private = projects.scope(thread['id'])['resources'][0]
        owner = projects.route('POST', ['projects'], dict(name='switching', createFolder=True))[1]
        projects.set_scope(thread['id'], dict(projectId=owner['id'], resourceIds=[owner['folderResourceId']]), self.sv)
        self.assertNotIn(private['id'], [r['id'] for r in projects.scope(thread['id'])['resources']])
        self.assertEqual(projects.retained_code(thread['id'], private['id']), private)
        projects.set_scope(thread['id'], dict(projectId=None, resourceIds=[]), self.sv)
        self.assertEqual(projects.scope(thread['id'])['resources'], [private])

    def test_invalid_config_and_missing_root_are_visible_and_recoverable(self):
        for value in ('[]', '{}', '{"path":"relative"}', '{broken'):
            (W.home() / 'work-folders.json').write_text(value)
            with self.assertRaises(W.Problem): F.settings()
        root = self.root / 'fixed'
        root.mkdir()
        F.configure(str(root))
        self.assertEqual(F.settings()['path'], str(root))
        with self.assertRaises(W.Problem): F.configure(str(root / 'missing'))
        self.assertEqual(F.settings()['path'], str(root))


if __name__ == '__main__': unittest.main(verbosity=2)
