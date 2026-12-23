"""Folder project entry reuses the existing scope and workroom contracts."""
import unittest
from unittest.mock import patch
from uuid import uuid4
from tools.test_conversations import ConversationFixture
from loop import code_service, permissions, projects, project_workroom, workbench as W
from loop.tools import reset_call, set_call


class FolderProjectTests(ConversationFixture, unittest.TestCase):
    def folder(self):
        root = self.root / '项目 folder'
        root.mkdir()
        (root / 'sample.py').write_text('USER_CONTENT = 1\n', encoding='utf8')
        return root

    def create(self, root):
        return projects.route('POST', ['projects'], {'path': str(root), 'confirm': True})[1]

    def test_folder_name_scope_and_shared_workroom_without_copy_or_git(self):
        root = self.folder()
        with patch.object(W, 'safe_git', side_effect=AssertionError('no Git needed')):
            owner = self.create(root)
            self.assertEqual(owner['name'], root.name)
            resource = owner['resources'][owner['folderResourceId']]
            self.assertEqual(resource['permission'], 'read')
            self.assertFalse(resource.get('write'))
            self.assertFalse(resource.get('execute'))
            opened = []
            for _ in range(2):
                _, thread = self.call('POST', body={'projectId': owner['id']})
                scope = projects.scope(thread['id'])
                self.assertEqual([r['id'] for r in scope['resources']], [resource['id']])
                view = project_workroom.context(thread['id'])
                opened.append(project_workroom.open_root(dict(conversationId=thread['id'],
                    resourceId=resource['id'], scopeRevision=view['scopeRevision'])))
            self.assertEqual(opened[0]['workspaceId'], opened[1]['workspaceId'])
            self.assertEqual(opened[0]['path'], str(root))
        self.assertEqual(sorted(p.name for p in root.iterdir()), ['sample.py'])
        self.assertEqual((root / 'sample.py').read_text(), 'USER_CONTENT = 1\n')

    def test_repeated_folder_choice_reuses_project_and_preserves_other_resources(self):
        root = self.folder()
        first = self.create(root)
        rid = first['folderResourceId']
        stored = first['resources'][rid].copy()
        projects.route('POST', ['projects', first['id'], 'resources', rid, 'permission'],
                       {'permission': 'read', 'write': True, 'confirm': True})
        _, extra = projects.route('POST', ['projects', first['id'], 'resources'],
                                 {'path': str(self.root), 'kind': 'documents'})
        second = self.create(root / '.')
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(second['folderResourceId'], rid)
        self.assertEqual(second['resources'][rid], stored)
        self.assertEqual(second['resources'][extra['id']], extra)
        status, thread = self.call('POST', body={'projectId': second['id'], 'permissionMode': 'ask'})
        self.assertEqual(status, 200, thread)
        scope = projects.scope(thread['id'])
        self.assertEqual([r['id'] for r in scope['resources']], [rid])
        self.assertEqual(scope['checkoutAccess'], {'resourceId': rid})

    def test_invalid_and_unconfirmed_choices_leave_registry_unchanged(self):
        root = self.folder()
        before = W.registry()
        for body in ({'path': str(root)}, {'path': str(root / 'missing'), 'confirm': True},
                     {'path': str(root / 'sample.py'), 'confirm': True}, {'path': '', 'confirm': True}):
            with self.assertRaises(W.Problem):
                projects.route('POST', ['projects'], body)
            self.assertEqual(W.registry(), before)

    def test_legacy_root_revocation_does_not_override_the_chat_permission_preset(self):
        owner = self.create(self.folder())
        rid = owner['folderResourceId']
        stored = owner['resources'][rid].copy()
        status, legacy = projects.route('POST', ['projects', owner['id'], 'resources', rid, 'permission'],
                                        {'permission': 'none'})
        self.assertEqual(status, 200, legacy)
        self.assertEqual(legacy['permission'], 'read')

        for mode in ('ask', 'auto', 'full'):
            with self.subTest(mode=mode):
                status, thread = self.call('POST', body=dict(
                    projectId=owner['id'], permissionMode=mode, confirmFullAccess=mode == 'full'))
                self.assertEqual(status, 200, thread)
                ident = thread['id']
                self.assertEqual(permissions.profile(ident)['mode'], mode)
                scope = projects.scope(ident)
                primary, = scope['resources']
                self.assertEqual((primary['id'], primary['permission']), (rid, 'read'))
                self.assertEqual(scope['checkoutAccess'], {'resourceId': rid})

                projects.snapshot(ident)
                run = uuid4().hex
                permissions.freeze(run, ident)
                root = W.workspace(projects.conversation(ident)['workspaceId'])['path']
                token = set_call(dict(sessionId=ident, runId=run, actionId=uuid4().hex,
                                      nativeExecutor=True, role='executor'))
                try:
                    for capability in (None, 'write', 'execute'):
                        _, resource, _, _ = code_service.context_resource(root, rid, capability)
                        self.assertEqual(resource['path'], stored['path'])
                finally:
                    reset_call(token)
        self.assertEqual(projects.project(owner['id'])['resources'][rid], stored)

    def test_name_only_projects_keep_explicit_scope(self):
        _, owner = projects.route('POST', ['projects'], {'name': 'existing project'})
        _, thread = self.call('POST', body={'projectId': owner['id']})
        self.assertEqual(projects.scope(thread['id'])['resources'], [])


if __name__ == '__main__': unittest.main(verbosity=2)
