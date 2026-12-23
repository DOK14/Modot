"""Project/worktree binding against actual registry and directories; no model calls."""
import json
import os
import stat
import time
from pathlib import Path
import unittest
from unittest.mock import patch
from tools.test_conversations import ConversationFixture
from loop import permissions, project_workroom as R, projects, workbench as W


class ProjectWorkroomTests(ConversationFixture, unittest.TestCase):
    def setup_project(self):
        code = self.root / 'project-code'
        code.mkdir()
        (code / 'api.py').write_text('USER_CONTENT = 1\n', encoding='utf8')
        _, owner = projects.route('POST', ['projects'], {'name': 'workroom-project'})
        _, resource = projects.route('POST', ['projects', owner['id'], 'resources'], {'path': str(code), 'kind': 'code'})
        projects.route('POST', ['projects', owner['id'], 'resources', resource['id'], 'permission'],
                       {'permission': 'read', 'confirm': True})
        _, thread = self.call('POST')
        projects.set_scope(thread['id'], {'projectId': owner['id'], 'resourceIds': [resource['id']]}, self.sv)
        return code, owner, resource, thread

    def open(self, thread, root=None, revision=None):
        view = R.context(thread['id'])
        return R.open_root(dict(conversationId=thread['id'], resourceId=root or view['roots'][0]['resourceId'],
                                scopeRevision=revision or view['scopeRevision']))

    def test_terminal_uses_conversation_permission_and_keeps_workroom_default(self):
        _, _, _, thread = self.setup_project()
        sid = thread['id']
        route = '/api/v2/workspaces/' + self.open(thread)['workspaceId'] + '/terminals'

        def mode(value, owner=None):
            permissions.change_preset(dict(mode=value, confirm=True,
                                          expectedRevision=permissions.profile(owner)['revision']), owner)

        def start(**selection):
            status, result = W.handle('POST', route, {}, dict(confirm=True, **selection), self.sv)
            if status == 200:
                self.addCleanup(close, result['id'])
            return status, result

        def wait_closed(ident):
            deadline = time.monotonic() + 10
            while ident in W._processes and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertNotIn(ident, W._processes)

        def close(ident):
            if ident in W._processes:
                W.stop_process(ident)
                wait_closed(ident)

        with patch.dict(os.environ, HARNESS_DATA=str(self.root)):
            mode('full', sid)
            self.assertEqual(start()[1].get('code'), 'sandbox_transport')
            status, term = start(conversationId=sid)
            self.assertEqual(status, 200, term)
            self.assertIsNone(permissions.call_session())
            mode('full')
            mode('ask', sid)
            wait_closed(term['id'])
            self.assertEqual(start(conversationId=sid)[1].get('code'), 'sandbox_transport')
            self.assertEqual(start()[0], 200)

    def test_side_terminal_no_longer_targets_detached_directory(self):
        _, owner, resource, thread = self.setup_project()
        route = '/api/v2/workspaces/' + self.open(thread)['workspaceId'] + '/terminals'
        projects.route('POST', ['projects', owner['id'], 'resources', resource['id'], 'permission'],
                       {'permission': 'none'})
        status, value = W.handle('POST', route, {}, dict(confirm=True, conversationId=thread['id']), self.sv)
        self.assertEqual((status, value.get('code')), (403, 'resource_denied'))

    def test_metadata_resolution_never_runs_git_copies_or_registers(self):
        _, owner, resource, thread = self.setup_project()
        before = W.registry()
        with patch.object(W, 'safe_git', side_effect=AssertionError('metadata must not run Git')), \
             patch.object(W, 'register', side_effect=AssertionError('GET must not register')):
            status, view = R.route('GET', [], {'conversationId': [thread['id']]}, {})
        self.assertEqual(status, 200)
        self.assertEqual(view['project']['id'], owner['id'])
        self.assertEqual([r['resourceId'] for r in view['roots']], [resource['id']])
        self.assertEqual(before, W.registry())

    def test_two_conversations_reuse_real_root_without_grant_or_source_changes(self):
        code, owner, resource, thread = self.setup_project()
        _, other = self.call('POST')
        projects.set_scope(other['id'], {'projectId': owner['id'], 'resourceIds': [resource['id']]}, self.sv)
        before = (code / 'api.py').read_bytes()
        with patch.object(W, 'safe_git', side_effect=AssertionError('open must not run Git')):
            first, second = self.open(thread), self.open(other)
        self.assertEqual(first['workspaceId'], second['workspaceId'])
        self.assertEqual(W.workspace(first['workspaceId'])['path'], str(code))
        self.assertEqual((code / 'api.py').read_bytes(), before)
        saved = projects.project(owner['id'])['resources'][resource['id']]
        self.assertFalse(saved.get('write', False))
        self.assertFalse(saved.get('execute', False))

    def test_scope_change_and_revocation_reject_old_open_before_registration(self):
        _, owner, resource, thread = self.setup_project()
        old = R.context(thread['id'])
        projects.route('POST', ['projects', owner['id'], 'resources', resource['id'], 'permission'], {'permission': 'none'})
        with patch.object(W, 'register', side_effect=AssertionError('revoked root was registered')):
            with self.assertRaises(W.Problem) as caught:
                self.open(thread, resource['id'], old['scopeRevision'])
        self.assertEqual(caught.exception.code, 'workroom_changed')
        self.assertEqual(R.context(thread['id'])['roots'], [])

    def test_active_worktree_is_the_root_and_switch_back_restores_original(self):
        code, owner, resource, thread = self.setup_project()
        checkout = self.root / 'checkout'
        checkout.mkdir()
        (checkout / 'tree-only.py').write_text('VALUE = 2\n')
        binding = dict(id='tree-resource', projectId=owner['id'], sourcePath=str(code), path=str(checkout), active=True, used=True)
        W.change_registry(lambda data: data['threads'][thread['id']].update(codeWorktrees={resource['id']: binding}))
        view = R.context(thread['id'])
        self.assertEqual(view['roots'][0]['path'], str(checkout))
        self.assertEqual(view['roots'][0]['checkout'], 'worktree')
        self.assertEqual(self.open(thread)['path'], str(checkout))
        W.change_registry(lambda data: data['threads'][thread['id']]['codeWorktrees'][resource['id']].update(active=False))
        self.assertEqual(self.open(thread)['path'], str(code))
        self.assertFalse((code / 'tree-only.py').exists())

    def test_unselected_and_readonly_review_roots_cannot_be_opened(self):
        _, owner, resource, thread = self.setup_project()
        extra = self.root / 'unselected'
        extra.mkdir()
        _, other = projects.route('POST', ['projects', owner['id'], 'resources'], {'path': str(extra), 'kind': 'code'})
        projects.route('POST', ['projects', owner['id'], 'resources', other['id'], 'permission'], {'permission': 'read', 'confirm': True})
        with self.assertRaises(W.Problem) as caught:
            self.open(thread, other['id'])
        self.assertEqual(caught.exception.code, 'resource_denied')
        W.change_registry(lambda data: data['threads'][thread['id']].update(readonlyEvidence=True))
        with self.assertRaises(W.Problem) as caught:
            self.open(thread, resource['id'])
        self.assertEqual(caught.exception.code, 'readonly_evidence')

    def test_no_project_invalid_scope_and_moved_directory_never_fall_back(self):
        self.assertEqual(R.context()['status'], 'no_project')
        with self.assertRaises(W.Problem): R.context(['bad'])
        code, owner, resource, thread = self.setup_project()
        with self.assertRaises(W.Problem): R.context(thread['id'], owner['id'])
        W.change_registry(lambda data: data['projects'][owner['id']]['resources'][resource['id']].update(path=str(self.root / 'missing')))
        with self.assertRaises(W.Problem) as caught: self.open(thread)
        self.assertEqual(caught.exception.code, 'resource_moved')
        self.assertEqual((code / 'api.py').read_text(), 'USER_CONTENT = 1\n')

    def test_linked_file_modes_require_a_real_file_in_the_current_scope(self):
        code, owner, resource, thread = self.setup_project()
        outside = self.root / 'outside.py'
        outside.write_text('OUTSIDE\n', encoding='utf8')
        video = code / 'footage.mp4'
        video.write_bytes(b'\x00\x00\x00\x18ftypmp42')
        large = code / 'large.txt'
        large.write_text('a' * (W.LIMIT + 1), encoding='utf8')
        readonly = code / 'read-only.md'
        readonly.write_text('Read only\n', encoding='utf8')
        readonly.chmod(stat.S_IREAD)
        self.addCleanup(readonly.chmod, stat.S_IREAD | stat.S_IWRITE)
        before = W.registry()

        def target(path):
            status, reply = R.route('GET', ['linked-file'], {'conversationId': [thread['id']], 'path': [str(path)]}, {})
            self.assertEqual(status, 200)
            self.assertEqual(reply['resourceId'], resource['id'])
            self.assertEqual(reply['scopeRevision'], R.context(thread['id'])['scopeRevision'])
            return reply

        editable = target(code / 'api.py')
        self.assertEqual(editable['mode'], 'edit')
        self.assertEqual(editable['path'], 'api.py')
        self.assertEqual(editable['revision'], target('./api.py')['revision'])
        self.assertEqual(target(large)['mode'], 'readonly')
        self.assertEqual(target(readonly)['mode'], 'readonly')
        self.assertEqual((target(video)['mode'], target(video)['mimeType']), ('binary', 'video/mp4'))
        for path in (outside, '../outside.py', '.git/HEAD', 'missing.md', 'api.py:stream'):
            with self.subTest(path=path):
                with self.assertRaises(W.Problem):
                    target(path)
        self.assertEqual(W.registry(), before)
        projects.route('POST', ['projects', owner['id'], 'resources', resource['id'], 'permission'], {'permission': 'none'})
        with self.assertRaises(W.Problem):
            target(code / 'api.py')

    def test_reply_image_resolves_the_requested_root_and_rechecks_before_preview(self):
        from PIL import Image
        code, owner, resource, thread = self.setup_project()
        other = self.root / 'other'
        other.mkdir()
        for folder, width in ((code, 8), (other, 13)):
            Image.new("RGB", (width, 4), "blue").save(folder / 'cover.png')
        _, second = projects.route('POST', ['projects', owner['id'], 'resources'], {'path': str(other), 'kind': 'code'})
        endpoint = ['projects', owner['id'], 'resources', second['id'], 'permission']
        projects.route('POST', endpoint, {'permission': 'read', 'confirm': True})
        projects.set_scope(thread['id'], {'projectId': owner['id'], 'resourceIds': [resource['id'], second['id']]}, self.sv)
        query = {'conversationId': [thread['id']], 'path': ['cover.png'], 'resourceId': [second['id']]}
        _, file = R.route('GET', ['linked-file'], query, {})
        self.assertEqual(file['mode'], 'binary')
        self.assertEqual(Path(file['absolutePath']), other / 'cover.png')
        query.update(scopeRevision=[file['scopeRevision']], absolutePath=[file['absolutePath']])
        _, preview = R.route('GET', ['linked-file', 'image'], query, {})
        self.assertEqual((preview['kind'], preview['width'], preview['height']), ('image', 13, 4))
        self.assertTrue(preview['png'].startswith('iVBOR'))
        projects.route('POST', endpoint, {'permission': 'none'})
        with self.assertRaises(W.Problem):
            R.route('GET', ['linked-file', 'image'], query, {})

    def test_linked_file_content_keeps_its_checkout_and_rechecks_scope(self):
        code, owner, resource, thread = self.setup_project()
        other = self.root / 'another-code'
        other.mkdir()
        (other / 'api.py').write_text('OTHER_CHECKOUT\n', encoding='utf8')
        _, second = projects.route('POST', ['projects', owner['id'], 'resources'], {'path': str(other), 'kind': 'code'})
        projects.route('POST', ['projects', owner['id'], 'resources', second['id'], 'permission'],
                       {'permission': 'read', 'confirm': True})
        projects.set_scope(thread['id'], {'projectId': owner['id'], 'resourceIds': [resource['id'], second['id']]}, self.sv)
        with self.assertRaises(W.Problem) as ambiguous:
            R.linked_file(thread['id'], 'api.py')
        self.assertEqual(ambiguous.exception.code, 'ambiguous_file_link')
        chosen = R.linked_file(thread['id'], str(code / 'api.py'))
        self.assertFalse(chosen['defaultOpen'])
        self.assertEqual(Path(chosen['absolutePath']), code / 'api.py')
        bound = [thread['id'], chosen['path'], chosen['resourceId'], chosen['scopeRevision']]
        self.assertEqual(R.linked_file(*bound)['absolutePath'], chosen['absolutePath'])
        self.assertEqual(R.linked_file_content(*bound, chosen['absolutePath'])['text'], (code / 'api.py').read_bytes().decode('utf8'))
        with self.assertRaises(W.Problem) as moved:
            R.linked_file_content(*bound, str(other / 'api.py'))
        self.assertEqual(moved.exception.code, 'workroom_changed')
        projects.set_scope(thread['id'], {'projectId': owner['id'], 'resourceIds': [second['id']]}, self.sv)
        with self.assertRaises(W.Problem) as revoked:
            R.linked_file_content(*bound, chosen['absolutePath'])
        self.assertEqual(revoked.exception.code, 'workroom_changed')

    def test_cross_directory_local_markdown_open_in_full_and_auto_blocks_baseline(self):
        from loop import permissions as P
        outside_dir = self.root / 'readme-bilingual-worktree'
        outside_dir.mkdir()
        readme = outside_dir / 'README.md'
        readme.write_text('# Modot Bilingual README\n\nHello from outside.\n', encoding='utf8')
        # 普通无项目会话，在 full 档下可直接通过绝对路径在新标签页打开任意非底线本机 .md 文件。
        status, thread = self.call('POST', body=dict(permissionMode='full', confirmFullAccess=True))
        self.assertEqual(status, 200, thread)
        target = R.linked_file(thread['id'], str(readme))
        self.assertEqual(target['resourceId'], 'local')
        self.assertEqual(target['scopeRevision'], 'local')
        self.assertEqual(Path(target['absolutePath']), readme.resolve())
        content = R.linked_file_content(thread['id'], target['path'], target['resourceId'], target['scopeRevision'], target['absolutePath'])
        self.assertIn('# Modot Bilingual README', content['text'])
        # auto 档同样允许非底线只读打开。
        cur = P.profile(thread['id'])
        P.change_preset(dict(mode='auto', expectedRevision=cur['revision']), thread['id'])
        target_auto = R.linked_file(thread['id'], str(readme))
        self.assertEqual(target_auto['resourceId'], 'local')
        # ask 档未经批准，被动 GET 拒绝项目外路径；硬底线（如 .ssh/id_rsa）即使在 full 档也绝不放行。
        cur = P.profile(thread['id'])
        P.change_preset(dict(mode='ask', expectedRevision=cur['revision']), thread['id'])
        with self.assertRaises(W.Problem):
            R.linked_file(thread['id'], str(readme))
        cur = P.profile(thread['id'])
        P.change_preset(dict(mode='full', expectedRevision=cur['revision'], confirm=True), thread['id'])
        ssh_key = Path.home() / '.ssh' / 'id_rsa'
        with self.assertRaises(W.Problem):
            R.linked_file(thread['id'], str(ssh_key))

    def test_large_external_markdown_pages_and_manual_ask_link_authorization(self):
        outside_dir = self.root / 'large-external-docs'
        outside_dir.mkdir()
        big_md = outside_dir / 'BIG.md'
        sibling = outside_dir / 'sibling.md'
        body = '# Large External Markdown\n\n' + ('Line content for pagination check.\n' * 70000)
        self.assertGreater(len(body.encode('utf8')), W.LIMIT)
        big_md.write_text(body, encoding='utf8')
        sibling.write_text('# Sibling Doc\n', encoding='utf8')

        # 1. full 档打开 >2 MiB 外部 Markdown：linked_file 返回有效 revision，linked_file_content 自动分页并可续读。
        status, full_chat = self.call('POST', body=dict(permissionMode='full', confirmFullAccess=True))
        self.assertEqual(status, 200, full_chat)
        meta = R.linked_file(full_chat['id'], str(big_md))
        self.assertEqual(meta['mode'], 'readonly')
        self.assertTrue(meta['revision'])
        page1 = R.linked_file_content(full_chat['id'], meta['path'], meta['resourceId'], meta['scopeRevision'], meta['absolutePath'])
        self.assertTrue(page1['hasMore'])
        self.assertIn('# Large External Markdown', page1['text'])
        self.assertGreater(page1['sizeBytes'], W.LIMIT)
        page2 = R.linked_file_content(
            full_chat['id'], meta['path'], meta['resourceId'], meta['scopeRevision'], meta['absolutePath'],
            after=page1['nextOffset'], revision=page1['revision'],
        )
        self.assertIn('hasMore', page2)
        self.assertGreater(page2['nextOffset'], page1['nextOffset'])
        self.assertTrue(page2['text'])

        # 2. ask 档被动 GET 返回 404 local_file_approval_required；手动授权 once 只放该文件，session 放该目录且隔离其他会话。
        status, ask_chat = self.call('POST', body=dict(permissionMode='ask'))
        self.assertEqual(status, 200, ask_chat)
        status, other_ask = self.call('POST', body=dict(permissionMode='ask'))
        self.assertEqual(status, 200, other_ask)
        with self.assertRaises(W.Problem) as need_confirm:
            R.linked_file(ask_chat['id'], str(big_md))
        self.assertEqual((need_confirm.exception.status, need_confirm.exception.code), (404, 'local_file_approval_required'))

        status, once_meta = R.route('POST', ['linked-file', 'authorize'], {}, {
            'conversationId': ask_chat['id'], 'path': str(big_md), 'scope': 'once',
        })
        self.assertEqual(status, 200)
        self.assertTrue(once_meta['scopeRevision'].startswith('local:'))
        once_page = R.linked_file_content(
            ask_chat['id'], once_meta['path'], once_meta['resourceId'], once_meta['scopeRevision'], once_meta['absolutePath'],
        )
        self.assertTrue(once_page['hasMore'])
        self.assertIn('# Large External Markdown', once_page['text'])
        # once 句柄不能跨文件读取同目录其他文件，也不能免审直接 GET。
        with self.assertRaises(W.Problem):
            R.linked_file(ask_chat['id'], str(sibling), 'local', once_meta['scopeRevision'])
        with self.assertRaises(W.Problem):
            R.linked_file(ask_chat['id'], str(sibling))

        status, sess_meta = R.route('POST', ['linked-file', 'authorize'], {}, {
            'conversationId': ask_chat['id'], 'path': str(big_md), 'scope': 'session',
        })
        self.assertEqual(status, 200)
        self.assertEqual(sess_meta['scopeRevision'], 'local')
        self.assertEqual(R.linked_file(ask_chat['id'], str(sibling))['resourceId'], 'local')
        # 其他 ask 会话仍不可绕过。
        with self.assertRaises(W.Problem):
            R.linked_file(other_ask['id'], str(sibling))
        # 硬底线文件即使走手动授权端点也必须无条件拒绝 403。
        ssh_key = Path.home() / '.ssh' / 'id_rsa'
        with self.assertRaises(W.Problem) as baseline_blocked:
            R.route('POST', ['linked-file', 'authorize'], {}, {
                'conversationId': ask_chat['id'], 'path': str(ssh_key), 'scope': 'once',
            })
        self.assertEqual(baseline_blocked.exception.status, 403)

    def test_owned_conversation_attachment_image_can_be_located_and_previewed(self):
        """回归：本会话上传的图片附件可通过绝对路径或裸文件名在 Modot 内定位与预览，跨会话与非附件数据仍拒绝。"""
        import base64
        _, chat = W.handle('POST', '/api/v2/conversations/threads', {}, {'title': 'att-owner'}, self.sv)
        _, other = W.handle('POST', '/api/v2/conversations/threads', {}, {'title': 'att-other'}, self.sv)
        # 1x1 valid PNG
        png_bytes = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO7Z1e8AAAAASUVORK5CYII='
        )
        att_id = 'a2594c81-485d-4cf8-b2e9-95a307895450'
        att_dir = W.home().resolve() / 'attachments' / chat['id'] / att_id
        att_dir.mkdir(parents=True, exist_ok=True)
        img_file = att_dir / 'image.png'
        img_file.write_bytes(png_bytes)
        W.change_registry(lambda data: data['threads'][chat['id']].setdefault('attachments', {}).__setitem__(att_id, {
            'id': att_id,
            'name': 'image.png',
            'file': 'image.png',
            'kind': 'attachment',
            'permission': 'read',
            'status': 'ready',
            'mime': 'image/png',
            'uploadedAt': 1000.0,
            'path': str(att_dir),
        }))

        # 1. 绝对路径定位与预览（含 _check_link_scope 二次复核）
        status, meta = R.route('GET', ['linked-file'], {'conversationId': [chat['id']], 'path': [str(img_file)]}, {})
        self.assertEqual(status, 200)
        self.assertEqual(meta['resourceId'], 'local')
        self.assertEqual(meta['mode'], 'binary')
        self.assertEqual(meta['mimeType'], 'image/png')
        self.assertTrue(meta['defaultOpen'])
        img_status, img_preview = R.route('GET', ['linked-file', 'image'], {
            'conversationId': [chat['id']],
            'path': [meta['path']],
            'resourceId': [meta['resourceId']],
            'scopeRevision': [meta['scopeRevision']],
            'absolutePath': [meta['absolutePath']],
        }, {})
        self.assertEqual(img_status, 200)
        self.assertEqual(img_preview.get('format'), 'PNG')

        # 2. 裸文件名 image.png 也可定位到当前会话已上传附件
        bare_status, bare_meta = R.route('GET', ['linked-file'], {'conversationId': [chat['id']], 'path': ['image.png']}, {})
        self.assertEqual(bare_status, 200)
        self.assertEqual(Path(bare_meta['absolutePath']).resolve(), img_file.resolve())

        # 3. 跨会话访问同一附件仍必须严格 403 拒绝
        with self.assertRaises(W.Problem) as cross_err:
            R.route('GET', ['linked-file'], {'conversationId': [other['id']], 'path': [str(img_file)]}, {})
        self.assertEqual(cross_err.exception.status, 403)
        self.assertEqual(cross_err.exception.code, 'resource_denied')

        # 4. 非附件的 Modot 内部数据文件（registry.json）仍必须严格受底线保护拒绝
        reg_file = W.home().resolve() / 'registry.json'
        with self.assertRaises(W.Problem) as reg_err:
            R.route('GET', ['linked-file'], {'conversationId': [chat['id']], 'path': [str(reg_file)]}, {})
        self.assertEqual(reg_err.exception.status, 403)

    def test_external_bare_filename_from_conversation_events_and_directory_open(self):
        ext_dir = self.root / 'Downloads' / 'EndfieldKatsu (v0.5)'
        sub_dir = ext_dir / 'extracted'
        sub_dir.mkdir(parents=True)
        rar_file = ext_dir / 'part1.rar'
        rar_file.write_bytes(b'Rar!\x1a\x07\x01\x00' + b'\x00' * 16)
        zip_file = ext_dir / 'EndfieldKatsu-0.5.0-zh-en-win-x64.zip'
        zip_file.write_bytes(b'PK\x03\x04\x14\x00\x00\x00' + b'\x00' * 16)
        sha_file = ext_dir / 'EndfieldKatsu-0.5.0-zh-en-win-x64.zip.sha256'
        sha_file.write_text('9a38fc38b6dc8ddeb43dff02360413308508d6ddc73ee4467547d58594c17f71\n', encoding='utf8')
        exe_file = ext_dir / 'tool.exe'
        exe_file.write_bytes(b'MZ\x90\x00\x03\x00\x00\x00' + b'\x00' * 16)

        _, full_chat = self.call('POST', body=dict(permissionMode='full', confirmFullAccess=True))
        _, unrelated_chat = self.call('POST', body=dict(permissionMode='full', confirmFullAccess=True))

        run_dir = W.P.data_root() / 'runs' / full_chat['id']
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / 'events.jsonl').write_text(
            json.dumps({'act': 'user', 'text': f'帮我看看 "{rar_file}" 啥情况？'}, ensure_ascii=False) + '\n',
            encoding='utf8',
        )

        # 1. 裸文件名解析外部 .zip / .sha256 / .exe，且压缩包允许默认打开、可执行文件禁止默认打开。
        zip_meta = R.linked_file(full_chat['id'], 'EndfieldKatsu-0.5.0-zh-en-win-x64.zip')
        self.assertEqual(zip_meta['resourceId'], 'local')
        self.assertEqual(zip_meta['mode'], 'binary')
        self.assertTrue(zip_meta['defaultOpen'])
        self.assertEqual(Path(zip_meta['absolutePath']).resolve(), zip_file.resolve())
        rechecked = R.linked_file(full_chat['id'], zip_meta['path'], zip_meta['resourceId'], zip_meta['scopeRevision'])
        self.assertEqual(rechecked['absolutePath'], zip_meta['absolutePath'])

        sha_meta = R.linked_file(full_chat['id'], 'EndfieldKatsu-0.5.0-zh-en-win-x64.zip.sha256')
        self.assertEqual(sha_meta['mode'], 'readonly')
        self.assertTrue(sha_meta['defaultOpen'])
        sha_text = R.linked_file_content(
            full_chat['id'], sha_meta['path'], sha_meta['resourceId'], sha_meta['scopeRevision'], sha_meta['absolutePath'],
        )['text']
        self.assertIn('9a38fc38b6dc8ddeb43dff02360413308508d6ddc73ee4467547d58594c17f71', sha_text)

        exe_meta = R.linked_file(full_chat['id'], 'tool.exe')
        self.assertEqual(exe_meta['mode'], 'binary')
        self.assertFalse(exe_meta['defaultOpen'])

        # 2. 外部目录（绝对路径与本会话关联目录的相对子目录）返回 mode='directory'，拒绝按文件内容读取。
        dir_meta = R.linked_file(full_chat['id'], str(ext_dir))
        self.assertEqual((dir_meta['mode'], dir_meta['mimeType'], dir_meta['defaultOpen']), ('directory', 'inode/directory', True))
        self.assertEqual(Path(dir_meta['absolutePath']).resolve(), ext_dir.resolve())
        sub_meta = R.linked_file(full_chat['id'], 'extracted')
        self.assertEqual(sub_meta['mode'], 'directory')
        self.assertEqual(Path(sub_meta['absolutePath']).resolve(), sub_dir.resolve())
        with self.assertRaises(W.Problem) as dir_read_err:
            R.linked_file_content(
                full_chat['id'], dir_meta['path'], dir_meta['resourceId'], dir_meta['scopeRevision'], dir_meta['absolutePath'],
            )
        self.assertEqual(dir_read_err.exception.status, 400)

        # 3. 未引用该目录的其他会话绝不能通过裸文件名解析到外部文件。
        with self.assertRaises(W.Problem):
            R.linked_file(unrelated_chat['id'], 'EndfieldKatsu-0.5.0-zh-en-win-x64.zip')

    def test_external_bare_filename_in_ask_mode_and_attachment_source_siblings(self):
        ext_dir = self.root / 'ask-external-pack'
        ext_dir.mkdir()
        rar_file = ext_dir / 'part1.rar'
        rar_file.write_bytes(b'Rar!\x1a\x07\x01\x00' + b'\x00' * 16)
        zip_file = ext_dir / 'output.zip'
        zip_file.write_bytes(b'PK\x03\x04\x14\x00\x00\x00' + b'\x00' * 16)

        _, ask_chat = self.call('POST', body=dict(permissionMode='ask'))
        _, other_ask = self.call('POST', body=dict(permissionMode='ask'))
        _, full_chat = self.call('POST', body=dict(permissionMode='full', confirmFullAccess=True))

        # 通过本地引用附件（attachment_references）记录外部原始目录，验证同目录新产物可用裸文件名定位。
        att_id = 'b2594c81-485d-4cf8-b2e9-95a307895451'
        for cid in (ask_chat['id'], full_chat['id']):
            W.change_registry(lambda data, target_cid=cid: data['threads'][target_cid].setdefault('attachments', {}).__setitem__(att_id, {
                'id': att_id,
                'name': 'part1.rar',
                'file': 'part1.rar',
                'kind': 'attachment',
                'storage': 'local_reference',
                'permission': 'read',
                'status': 'ready',
                'mime': 'application/octet-stream',
                'uploadedAt': 2000.0,
                'path': str(ext_dir),
            }))

        # full 档可直接通过裸文件名定位附件原目录中新生成的 output.zip。
        full_zip = R.linked_file(full_chat['id'], 'output.zip')
        self.assertEqual(Path(full_zip['absolutePath']).resolve(), zip_file.resolve())
        self.assertTrue(full_zip['defaultOpen'])

        # ask 档被动 GET 返回 404 local_file_approval_required；手点授权支持直接传裸文件名并签发 once / session 句柄。
        with self.assertRaises(W.Problem) as need_confirm:
            R.linked_file(ask_chat['id'], 'output.zip')
        self.assertEqual((need_confirm.exception.status, need_confirm.exception.code), (404, 'local_file_approval_required'))

        status, once_meta = R.route('POST', ['linked-file', 'authorize'], {}, {
            'conversationId': ask_chat['id'], 'path': 'output.zip', 'scope': 'once',
        })
        self.assertEqual(status, 200)
        self.assertTrue(once_meta['scopeRevision'].startswith('local:'))
        self.assertEqual(Path(once_meta['absolutePath']).resolve(), zip_file.resolve())
        # once 句柄仅对 output.zip 有效，可用于 linked-file-actions 复核，不能越权读取同目录其他文件。
        self.assertEqual(
            R.linked_file(ask_chat['id'], once_meta['path'], 'local', once_meta['scopeRevision'])['absolutePath'],
            once_meta['absolutePath'],
        )
        with self.assertRaises(W.Problem):
            R.linked_file(ask_chat['id'], str(rar_file), 'local', once_meta['scopeRevision'])

        # 授权外部目录 session 后，该会话可直接访问目录内文件；其他 ask 会话仍被隔离。
        status, dir_sess = R.route('POST', ['linked-file', 'authorize'], {}, {
            'conversationId': ask_chat['id'], 'path': str(ext_dir), 'scope': 'session',
        })
        self.assertEqual(status, 200)
        self.assertEqual(dir_sess['mode'], 'directory')
        self.assertEqual(Path(R.linked_file(ask_chat['id'], 'output.zip')['absolutePath']).resolve(), zip_file.resolve())
        with self.assertRaises(W.Problem):
            R.linked_file(other_ask['id'], str(zip_file))

        # 内部 attachments 存储目录中的未登记伴生文件绝不可暴露。
        internal_dir = W.home().resolve() / 'attachments' / full_chat['id'] / 'c2594c81-485d-4cf8-b2e9-95a307895452'
        internal_dir.mkdir(parents=True, exist_ok=True)
        (internal_dir / 'secret-sibling.txt').write_text('internal only\n', encoding='utf8')
        with self.assertRaises(W.Problem):
            R.linked_file(full_chat['id'], 'secret-sibling.txt')


if __name__ == '__main__': unittest.main(verbosity=2)
