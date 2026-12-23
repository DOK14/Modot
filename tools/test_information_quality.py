"""Information contracts exercised through scoped code tools and request assembly."""
import json
import unittest
from unittest.mock import patch

from loop import code_service as C, workbench as W
from tools.test_conversations import ConversationFixture
from tools import test_agent_code as code_fixture
from loop.tools import set_call, reset_call
from loop.executor_core import ExecutorCore
from loop import context_manager as CM
from loop import working_context as WC


class SearchInformationTests(ConversationFixture, unittest.TestCase):
    setup_code = code_fixture.AgentCodeTests.setup_code
    grant = code_fixture.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        self.code = self.setup_code()
        token = set_call(dict(sessionId=self.t['id'], runId='a'*32, actionId='b'*32, role='executor'))
        self.addCleanup(reset_call, token)

    def search(self, **args):
        return C.invoke(self.execution_root, 'search', self.r['id'], **args)

    def test_large_project_text_search_returns_the_actual_tail(self):
        path = self.code / 'Large.prefab'
        with path.open('wb') as stream:
            stream.write(b'# padding\n' * 240000)
            stream.write('material: 尾端引用\n'.encode())
        page = self.search(query='尾端引用', relative_path=path.name)
        self.assertTrue(page['ok'], page)
        self.assertFalse(page['truncated'], page)
        self.assertEqual([(m['line'], m['text']) for m in page['matches']],
                         [(240001, 'material: 尾端引用')])

    def test_large_read_continues_to_requested_line_and_never_returns_scanned_padding(self):
        from loop import project_text, projects
        name = "crossing.prefab"
        unit = "padding µ\n".encode()
        target = "正文跨块🙂\r\n"
        prefix = unit * (W.LIMIT // len(unit) + 1)
        # Put the UTF-8 character and its newline on different I/O blocks.
        extra = (W.TEXT_PAGE_BYTES - (len(prefix) + len("正文".encode()) + 1) % W.TEXT_PAGE_BYTES) % W.TEXT_PAGE_BYTES
        data = prefix + b"-" * (extra - 1) + b"\n" + target.encode() + b"untouched\n"
        (self.code / name).write_bytes(data)
        number = prefix.count(b"\n") + 2
        with patch.object(project_text, "SCAN_BYTES", 512 * 1024):
            page = projects.tool_read(self.execution_root, self.r["id"], path=name, line=number, line_count=1)
            receipt = []
            for _ in range(10):
                self.assertTrue(page["ok"], page)
                receipt.append(page)
                if not page["truncated"]:
                    break
                page = projects.tool_read(self.execution_root, self.r["id"], path=name, cursor=page["nextCursor"])
        self.assertGreater(len(receipt), 1)
        self.assertTrue(all(p["text"] == "" and p["readKind"] == "scan_progress" for p in receipt[:-1]), receipt)
        self.assertEqual((page["startLine"], page["endLine"], page["text"]), (number, number, target))
        self.assertTrue(page["hasMore"])
        self.assertIsNone(page["nextOffset"])
        after = projects.tool_read(self.execution_root, self.r["id"], path=name, cursor=page["nextCursor"])
        self.assertEqual(after["text"], "untouched\n")

    def test_large_search_resumes_inside_a_line_and_finds_split_unicode_once(self):
        from loop import project_text
        name = "wide.prefab"
        block = W.TEXT_PAGE_BYTES
        needle = "甲乙丙"
        lead = b"a" * (block - 4)
        content = (lead + needle.encode() + b"a"*block + needle.encode() +
                   b"\r\nbefore\n" + needle.encode() + b"\nafter\n" + b"a" * W.LIMIT)
        (self.code / name).write_bytes(content)
        params = dict(query=needle, relative_path=name, limit=1, context_lines=1)
        records = []
        with patch.object(project_text, "SCAN_BYTES", block):
            page = self.search(**params)
            for _ in range(50):
                self.assertTrue(page["ok"], page)
                records.extend(page["matches"])
                if not page["truncated"]:
                    break
                page = self.search(**params, cursor=page["nextCursor"])
        self.assertFalse(page["truncated"])
        self.assertEqual([m["line"] for m in records], [1, 3])
        self.assertIn(needle, records[0]["text"])
        self.assertEqual(records[1]["context"]["text"], "before\n甲乙丙\nafter")

    def test_unsearched_binary_is_explicit_and_whole_file_edit_stays_bounded(self):
        name = "binary.asset"
        (self.code / name).write_bytes(b"\0" + b"\xff" * W.LIMIT)
        page = self.search(query="absent", relative_path=name)
        self.assertEqual(page["pageCoverage"], "has_skips")
        self.assertEqual(page["skippedByReason"], {"binary": 1})
        self.assertFalse(page["matches"])
        inspect = C.invoke(self.execution_root, 'inspect', self.r['id'], relative_path=name, line=1, line_count=1)
        self.assertFalse(inspect["ok"])
        with self.assertRaises(W.Problem) as error:
            W.editable_bytes({"path": str(self.code)}, name)
        self.assertEqual(error.exception.code, "large_file")

    def test_stream_positions_check_version_current_authority_and_tool_scope(self):
        from loop import project_text, projects
        name = "tail.txt"
        payload = b"a\n" * (W.LIMIT // 2 + 1) + b"marker\n"
        (self.code / name).write_bytes(payload)
        params = dict(query="marker", relative_path=name)
        def read(**kw):
            return C.invoke(self.execution_root, 'inspect', self.r['id'], relative_path=name, **kw)
        with patch.object(project_text, "SCAN_BYTES", W.TEXT_PAGE_BYTES):
            search_cursor = self.search(**params)["nextCursor"]
            read_cursor = read(line=W.LIMIT // 2 + 2, line_count=1)["nextCursor"]
        self.assertEqual(read(cursor=search_cursor)["code"], "invalid_cursor")
        self.assertEqual(self.search(query="other", relative_path=name, cursor=search_cursor)["code"], "search_cursor_stale")
        (self.code / name).write_bytes(b"b" + payload[1:])
        self.assertEqual(self.search(**params, cursor=search_cursor)["code"], "search_cursor_stale")
        self.assertEqual(read(cursor=read_cursor)["code"], "revision_conflict")
        projects.set_scope(self.t['id'], {'projectId':self.p['id'], 'resourceIds':[]}, self.sv)
        for denied in (read(cursor=read_cursor), self.search(**params,cursor=search_cursor)):
            self.assertEqual(denied["code"], "resource_denied")
            self.assertFalse(set(denied) & {"matches", "text", "nextCursor"})

    def test_read_only_line_fragments_join_exactly_and_an_offset_still_counts_characters(self):
        from loop import projects
        name = "long-line.txt"
        first = "材🙂" * 1200 + "\r\n"
        (self.code / name).write_bytes(b"\xef\xbb\xbf" + (first + "next\n").encode() + b"-"*W.LIMIT)
        page = C.invoke(self.execution_root, 'inspect', self.r['id'], relative_path=name, line=1, line_count=1)
        self.assertEqual((page["endLine"], page["truncationReason"], len(page["text"])), (1, "line_fragment", 2000))
        tail = projects.tool_read(self.execution_root, self.r['id'], path=name, cursor=page["nextCursor"])
        self.assertEqual((tail["startLine"], tail["endLine"], tail["truncated"]), (1, 1, False))
        self.assertEqual(page["text"]+tail["text"], first)
        by_offset = projects.tool_read(self.execution_root, self.r['id'], path=name, offset=len(first)-4)
        self.assertTrue(by_offset["text"].startswith(first[-4:]+"next\n"))
        self.assertLessEqual(len(by_offset["text"].encode()), 50*1024)

    def test_later_search_pages_preserve_skipped_coverage(self):
        from loop import project_text
        folder = self.code / "mixture"
        folder.mkdir()
        (folder / "a.bin").write_bytes(b"\x00" * 11)
        (folder / "b.txt").write_bytes(b"-"*W.LIMIT + b"\nmark\n")
        params = dict(query="mark", relative_path="mixture")
        with patch.object(project_text, "SCAN_BYTES", 1024*1024):
            page = self.search(**params)
            self.assertTrue(page["truncated"])
            self.assertEqual(page["skippedFileCount"], 1)
            while page["truncated"]:
                page = self.search(**params, cursor=page["nextCursor"])
        self.assertEqual(page["matches"][0]["line"], 2)
        self.assertEqual((page["pageCoverage"], page["skippedFileCount"]), ("has_skips", 1))

    def test_permission_withdrawn_during_the_scan_suppresses_the_new_page(self):
        from loop import project_text, projects
        name = "long.txt"
        (self.code / name).write_bytes(b"private\n" + b"-"*W.LIMIT)
        original = project_text.read
        def withdraw(*args):
            result = original(*args)
            projects.set_scope(self.t['id'], {'projectId':self.p['id'], 'resourceIds':[]}, self.sv)
            return result
        with patch.object(project_text, "read", side_effect=withdraw):
            denied = projects.tool_read(self.execution_root, self.r['id'], path=name)
        self.assertEqual(denied["code"], "resource_denied", denied)
        self.assertNotIn("text", denied)

    def test_all_matching_lines_in_one_file_can_be_read_without_loss(self):
        (self.code/'many.py').write_text(''.join(f'needle_{n:02} = {n}\n' for n in range(30)), encoding='utf8')
        params=dict(query='needle_', relative_path='many.py', limit=7, context_lines=1)
        page=self.search(**params)
        found=[]
        for _ in range(10):
            self.assertTrue(page['ok'], page)
            found.extend(m['line'] for m in page['matches'])
            if not page['truncated']:
                break
            self.assertTrue(page.get('nextCursor'), 'truncated search must provide an exact continuation')
            page=self.search(**params, cursor=page['nextCursor'])
        else:
            self.fail('continuation never completed')
        self.assertEqual(found, list(range(1,31)))

    def test_continuation_across_files_preserves_each_matching_line(self):
        for name in ('a.txt','b.txt','c.txt'):
            (self.code/name).write_text('needle\nother\nneedle\n', encoding='utf8')
        params=dict(query='needle', limit=1)
        found=[];cursor=None
        for _ in range(12):
            page=self.search(**params, **({'cursor':cursor} if cursor else {}))
            self.assertTrue(page['ok'],page)
            found.extend((m['path'],m['line']) for m in page['matches'])
            if not page['truncated']:break
            cursor=page['nextCursor']
        self.assertEqual(found,[(name,line) for name in ('a.txt','b.txt','c.txt') for line in (1,3)])

    def test_cursor_cannot_silently_mix_changed_content_or_another_query(self):
        file=self.code/'many.py';file.write_text('needle\nneedle\nneedle\n',encoding='utf8')
        params=dict(query='needle',relative_path='many.py',limit=1)
        first=self.search(**params)
        other=self.search(query='other',relative_path='many.py',cursor=first['nextCursor'])
        self.assertEqual(other['code'],'search_cursor_mismatch')
        file.write_text('changed\nneedle\nneedle\n',encoding='utf8')
        stale=self.search(**params,cursor=first['nextCursor'])
        self.assertEqual(stale['code'],'search_cursor_stale')
        self.assertEqual(file.read_text(),'changed\nneedle\nneedle\n')

    def test_file_listing_changes_are_explicit_and_legacy_offset_still_addresses_files(self):
        (self.code/'aaa.txt').write_text('needle\nneedle\n',encoding='utf8')
        first=self.search(query='needle',limit=1)
        (self.code/'bbb.txt').write_text('needle\n',encoding='utf8')
        self.assertEqual(self.search(query='needle',cursor=first['nextCursor'])['code'],'search_cursor_stale')
        self.assertEqual(self.search(query='needle',offset=1)['matches'],[dict(path='bbb.txt',line=1,text='needle')])

    def test_empty_search_and_malformed_cursor_do_not_claim_unread_matches(self):
        self.assertFalse(self.search(query='absent')['truncated'])
        for cursor in ('not-json', '{}', 'A'*3000):
            self.assertEqual(self.search(query='needle',cursor=cursor)['code'],'invalid_cursor')

    def test_search_does_not_prepare_history_or_erase_user_changes(self):
        from loop import change_history
        file=self.code/'many.py';text='needle\n'*12;file.write_text(text,encoding='utf8')
        with patch.object(change_history,'prepare',side_effect=AssertionError('read cannot prepare history')):
            first=self.search(query='needle',relative_path='many.py',limit=2)
            next_page=self.search(query='needle',relative_path='many.py',cursor=first['nextCursor'])
        self.assertTrue(next_page['ok'],next_page)
        self.assertEqual(file.read_text(),text)

    def test_continuation_rechecks_live_scope_and_protected_files(self):
        from loop import projects, baseline
        file=self.code/'many.py';file.write_text('needle\n'*3,encoding='utf8')
        params=dict(query='needle',relative_path='many.py',limit=1)
        first=self.search(**params)
        with patch.object(baseline,'read_snapshot_guard',return_value=lambda path:path==file):
            protected=self.search(**params,cursor=first['nextCursor'])
        self.assertFalse(protected['ok'])
        self.assertNotIn('matches',protected)
        projects.set_scope(self.t['id'],{'projectId':self.p['id'],'resourceIds':[]},self.sv)
        denied=self.search(**params,cursor=first['nextCursor'])
        self.assertFalse(denied['ok'])
        self.assertNotIn('matches',denied)

    def test_long_line_output_budget_still_returns_every_match_on_continuation(self):
        (self.code/'wide.txt').write_text(''.join('needle '+str(n)+' '+('x'*900)+'\n' for n in range(30)),encoding='utf8')
        params=dict(query='needle',relative_path='wide.txt',context_lines=20,limit=30)
        found=[];cursor=None;reasons=[]
        for _ in range(40):
            page=self.search(**params,**({'cursor':cursor} if cursor else {}))
            self.assertTrue(page['ok'],page)
            self.assertLess(len(json.dumps(page,ensure_ascii=False)),18000)
            found.extend(match['line'] for match in page['matches'])
            if not page['truncated']:break
            reasons.append(page['truncationReason']);cursor=page['nextCursor']
        self.assertIn('output',reasons)
        self.assertEqual(found,list(range(1,31)))

    def test_time_budget_can_resume_inside_the_current_file(self):
        lines=['plain\n']*520
        for line in (255,256,257,519):lines[line-1]='needle\n'
        (self.code/'timed.txt').write_text(''.join(lines),encoding='utf8')
        params=dict(query='needle',relative_path='timed.txt',limit=30)
        with patch.object(C,'time') as clock:
            clock.monotonic.side_effect=[0,0,6]
            first=self.search(**params)
        self.assertEqual(first['truncationReason'],'time')
        second=self.search(**params,cursor=first['nextCursor'])
        self.assertFalse(second['truncated'])
        self.assertEqual([m['line'] for m in first['matches']+second['matches']],[255,256,257,519])

    def test_useful_surrounding_code_is_available_with_a_bounded_result(self):
        (self.code/'context.py').write_text(''.join(f'value_{n} = {n}\n' for n in range(40)),encoding='utf8')
        out=self.search(query='value_20 =',relative_path='context.py',context_lines=8)
        self.assertTrue(out['ok'],out)
        self.assertIn('value_12 =',out['matches'][0]['context']['text'])
        self.assertIn('value_28 =',out['matches'][0]['context']['text'])
        self.assertLess(len(json.dumps(out)),18000)

    def test_bounded_search_page_reaches_the_model_without_an_unavailable_spill_path(self):
        from loop import loop as L
        from loop.provider import MockProvider
        from loop.tools import default_registry
        (self.code/'large-search.txt').write_text(''.join(f'needle {n}: '+('x'*220)+'\n' for n in range(100)),encoding='utf8')
        provider=MockProvider([dict(tool='search_project_code',args=dict(resource_id=self.r['id'],
            relative_path='large-search.txt',query='needle',context_lines=8,limit=30)),dict(text='Read the bounded search page')])
        L.run('Read search context',provider,default_registry(self.execution_root),lambda _:dict(ok=True),
              session=self.session,max_turns=2,executor_only=True)
        page=next(json.loads(m['content']) for m in self.session.load()['msgs'] if m['role']=='tool')
        self.assertTrue(page.get('nextCursor'))
        self.assertNotIn('out_ref',page,'scoped agents need exact pages, not host-only paths')


class CurrentInformationTests(ConversationFixture, unittest.TestCase):
    setup_code = code_fixture.AgentCodeTests.setup_code
    grant = code_fixture.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        self.code=self.setup_code()
        token=set_call(dict(sessionId=self.t['id'],runId='a'*32,actionId='b'*32,role='executor'))
        self.addCleanup(reset_call,token)

    def core(self):
        self.session.task_input=dict(id='information-task',revision=1)
        return ExecutorCore(self.session,self.execution_root)

    def observe(self, core, action, status, revision, key, argv=None, **extras):
        args=dict(resource_id=self.r['id'],argv=argv or ['python','check.py'],purpose=extras.get('purpose','acceptance'))
        if 'script' in extras:args['script']=extras['script']
        core.observe([dict(i=0,name='run_project_check',action_id=action,args=args)],
            {0:(dict(ok=status=='passed',projectRevisionAfter=revision,checkKey=key,
                     environment=extras.get('environment'),verification=dict(status=status,revision=revision),
                     diagnostics=extras.get('diagnostics',{})),0)})

    def test_current_work_distinguishes_superseded_checks_from_a_different_failure(self):
        core=self.core()
        self.observe(core,'old-fail','failed','v1','same')
        self.observe(core,'new-pass','passed','v2','same')
        self.observe(core,'other-fail','failed','v2','other',['python','other.py'])
        messages=[];core.feedback(messages)
        view=core.current_view()
        self.assertEqual({c['actionId'] for c in view['checks']},{'new-pass','other-fail'})
        self.assertTrue(all(c['versionRelation']=='current' for c in view['checks']))
        self.assertEqual(view['issues'],{})
        self.assertTrue(any(c['actionId']=='other-fail' and c['status']=='failed' for c in view['checks']))
        self.assertEqual(len(core.read()['checks']),3,'full history remains available')

    def test_one_current_pass_cannot_hide_a_different_checks_missing_reverification(self):
        core=self.core()
        self.observe(core,'compat-old','passed','v1','compat',['python','compat.py'])
        core.observe([dict(i=0,name='edit_project_file',action_id='write',args=dict(resource_id=self.r['id']))],
                     {0:(dict(ok=True,fileChangeRevision='pending:write'),0)})
        self.observe(core,'target-new','passed','v2','target',['python','target.py'])
        pending=core.current_view()['pending']
        self.assertEqual(pending,[],'ordinary historical checks do not create new user obligations')
        self.assertTrue(any(c['actionId']=='compat-old' and c['versionRelation']=='historical' for c in core.current_view()['checks']))
        self.observe(core,'compat-new','passed','v2','compat',['python','compat.py'])
        self.assertFalse(core.current_view()['pending'])

    def test_different_probe_bodies_do_not_merge_even_with_the_same_command(self):
        core=self.core()
        self.observe(core,'assert-fail','failed','v',None,script='assert 1 == 2')
        self.observe(core,'print-pass','passed','v',None,script='print("probe only")')
        self.assertEqual(len(core.current_view()['checks']),2)
        self.assertEqual(core.current_view()['issues'],{})
        self.assertTrue(any(row['actionId']=='assert-fail' and row['status']=='failed' for row in core.current_view()['checks']))

    def test_first_failure_includes_the_assertion_and_a_real_log_position(self):
        log=self.root/'check-fixture.log'
        text='test_fee\n\n> assert total == 12\nE assert 11 == 12\nFAILED tests/test_fee.py::test_fee - AssertionError\n1 failed, 2 passed in 0.03s\n'
        log.write_bytes(text.encode())
        with patch.object(W,'record_path',return_value=log.with_suffix('.json')):
            result=C.check_diagnostics(dict(process=dict(id='check-fixture')))
        self.assertEqual(result['counts'],dict(failed=1,passed=2))
        self.assertIn('11 == 12',result['firstFailure']['text'])
        self.assertTrue(any('assert total == 12' in row['text'] for row in result['firstFailure']['context']))
        with log.open('rb') as stream:
            stream.seek(result['firstFailure']['after'])
            self.assertIn(b'11 == 12',stream.readline())

    def test_current_view_is_stable_and_keeps_other_conditions_open(self):
        core=self.core()
        self.observe(core,'env-a-fail','failed','v1',None,environment='a')
        self.observe(core,'env-b-pass','passed','v1',None,environment='b')
        self.observe(core,'probe-pass','passed','v1',None,purpose='exploration',environment='a')
        messages=[]
        with patch.object(W,'current_revision',side_effect=AssertionError('view cannot rescan repository')):
            core.feedback(messages);core.feedback(messages)
        self.assertEqual(len(messages),1)
        self.assertEqual(core.read()['issues'],{})
        self.assertTrue(any(c['status']=='failed' for c in core.current_view()['checks']))
        core.observe([dict(i=0,name='edit_project_file',action_id='write',args=dict(resource_id=self.r['id']))],
                     {0:(dict(ok=True,fileChangeRevision='pending:write'),0)})
        core.feedback(messages)
        view=core.current_view()
        self.assertTrue(all(c['versionRelation']=='historical' for c in view['checks']))
        self.assertFalse(view['pending'])
        self.assertTrue(any(c['status']=='failed' for c in view['checks']))

    def test_native_context_does_not_inject_the_duplicate_assistant_check_log(self):
        core=self.core();self.observe(core,'failed','failed','v','same')
        messages=[];core.feedback(messages)
        with patch('loop.project_activity.model_check_log') as log, patch('loop.project_activity.model_notice',return_value=''):
            WC.append_updates(self.session,'executor',messages)
        log.assert_not_called()
        self.assertNotIn('repairing',messages[-1].content)
        self.assertEqual(len(messages),1)
        with patch('loop.project_activity.model_check_log',return_value='reviewer-log') as log:
            WC.append_updates(self.session,'reviewer',[])
        log.assert_called_once()

    def test_work_view_does_not_disclose_resources_removed_from_scope(self):
        core=self.core();self.observe(core,'allowed','failed','v','visible')
        core.state['checks']['private']=dict(resourceId='ungranted',revision='secret',status='failed',
            actionId='private',argv=['private-command'],purpose='acceptance')
        core.state['versions']['ungranted']='secret'
        self.assertNotIn('private-command',json.dumps(core.current_view()))
        self.assertNotIn('ungranted',json.dumps(core.current_view()))

    def test_skipped_tests_and_plain_output_are_not_requirement_acceptance(self):
        for text, expected in [('Ran 3 tests in 0.1s\nOK (skipped=3)\n','all_skipped'),
                               ('print probe exits zero\n','not_reported'),('no tests ran in 0.1s\n','no_tests')]:
            log=self.root/'check-fixture.log';log.write_bytes(text.encode())
            with patch.object(W,'record_path',return_value=log.with_suffix('.json')):
                result=C.check_diagnostics(dict(process=dict(id='fixture')))
            self.assertEqual(result['testReport']['state'],expected)
            self.assertEqual(result['testReport']['requirementAcceptance'],'not_inferred')


class CompactionInformationTests(unittest.TestCase):
    def test_explicit_previous_task_continuation_preserves_the_interrupted_task_identity(self):
        from loop import task_input
        from loop.task_selection import TaskSelection
        previous=dict(taskId='original-task',revision=2,entries=[dict(kind='goal',text='Original user requirement')])
        checkpoint=dict(status='running',run_id='old-run',taskInput=dict(id='original-task',revision=2),
                        effectiveRequirements=previous)
        text='继续上一任务：完成强退前尚未完成的检查，保留用户备注。'
        self.assertEqual(task_input.classify(text,checkpoint),'select')
        binding,effective=TaskSelection(checkpoint).resolve('amend:1','new-run',text)
        self.assertEqual(binding['id'],'original-task')
        self.assertEqual(binding['revision'],3)
        self.assertEqual(effective['entries'],previous['entries']+[dict(kind='amend',text=text)])
        other='新任务：继续上一任务的文档格式'
        self.assertEqual(task_input.classify(other,checkpoint),'select')
        separate,material=TaskSelection(checkpoint).resolve('new','other-run',other)
        self.assertEqual(separate['id'],'other-run')
        self.assertEqual(material['entries'],[dict(kind='goal',text=other)])

    def test_compaction_keeps_the_public_fix_reason_when_groups_are_coalesced(self):
        body=dict(model='fixture',messages=[dict(role='system',content='No new permissions'),
            dict(role='user',content='Keep my existing files and compatibility behavior')])
        for n in range(6):
            body['messages'].extend([dict(role='assistant',
                content='已确认：兼容分支应保留原错误码；修复的是新参数的传递。' if n==3 else '',
                reasoning_content='PRIVATE_REASONING_DO_NOT_COPY',tool_calls=[dict(id=str(n),type='function',
                function=dict(name='inspect_code',arguments='{}'))]),
                dict(role='tool',tool_call_id=str(n),content=json.dumps(dict(ok=True,text='x'*2000)))])
        original=json.dumps(body,ensure_ascii=False)
        compact,_=CM.candidate(body,keep_tools=1,checkpoint_id='fixture-checkpoint')
        self.assertIn('兼容分支应保留原错误码',json.dumps(compact,ensure_ascii=False))
        self.assertNotIn('PRIVATE_REASONING_DO_NOT_COPY',json.dumps(compact['messages'][:-2]))
        self.assertEqual(body['messages'][:2],compact['messages'][:2])
        self.assertEqual(json.dumps(body,ensure_ascii=False),original)
        CM.validate_pairs(compact['messages'])

    def test_excerpts_survive_another_compaction_without_gaining_authority(self):
        body=dict(messages=[dict(role='system',content='No new permissions'),dict(role='user',content='Original goal')])
        for cycle in range(3):
            for n in range(5):
                ident=f'{cycle}-{n}'
                body['messages'].extend([dict(role='assistant',content='修复原因：保留兼容路径。' if cycle==0 and n==3 else '',
                    tool_calls=[dict(id=ident,type='function',function=dict(name='observe',arguments='{}'))]),
                    dict(role='tool',tool_call_id=ident,content='observed')])
            body,_=CM.candidate(body,keep_tools=1,checkpoint_id='checkpoint-'+str(cycle))
            self.assertIn('保留兼容路径',json.dumps(body,ensure_ascii=False))
            self.assertEqual([(m['role'],m['content']) for m in body['messages'] if m['role'] in ('system','user')],
                             [('system','No new permissions'),('user','Original goal')])
            CM.validate_pairs(body['messages'])

    def test_runtime_updates_fold_by_kind_but_user_written_markers_remain_user_text(self):
        from loop.provider import Msg
        from tools.test_context_checkpoints import CheckpointTests
        fixture=CheckpointTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        messages=[Msg('system','No new permissions'),Msg('user','Preserve existing behavior'),
                  Msg('user','[context-update:check-log:user]\nUSER_REQUIREMENT_MUST_STAY')]
        WC.append_update(messages,'check-log','OLD_LOG',category='projectActivity')
        for n in range(14):
            messages.extend([Msg('assistant','',tool_calls=[dict(id=str(n),type='function',
                function=dict(name='observe',arguments='{}'))]),
                Msg('tool','x'*9000,tool_call_id=str(n))])
        WC.append_update(messages,'check-log','LATEST_LOG',category='projectActivity')
        WC.append_update(messages,'working-summary','修复原因：保留兼容路径；未解决：独立环境。',prefix=WC.SUMMARY_MARKER)
        # Simulate real save/reload: empty runtime annotation spans are not stored.
        messages=[Msg.load(m.dump()) for m in messages]
        from loop.context_inspection import request_owner
        with request_owner(fixture.session,'executor'):
            actual=CM.prepare(fixture.provider,fixture.provider._body(messages,[]))
        self.assertTrue(CM.adopt(fixture.session,'executor',messages))
        text=json.dumps(actual['messages'],ensure_ascii=False)
        self.assertIn('LATEST_LOG',text);self.assertNotIn('OLD_LOG',text)
        self.assertIn('USER_REQUIREMENT_MUST_STAY',text)
        self.assertIn('修复原因：保留兼容路径',text)
        self.assertIn('未解决：独立环境',text)
        self.assertEqual([m.to_dict() for m in messages],actual['messages'])


class ArchivedRuntimeInformationTests(ConversationFixture,unittest.TestCase):
    def test_folded_local_runtime_data_can_be_read_as_evidence_but_user_instructions_cannot(self):
        from types import SimpleNamespace
        from loop import context_archive as A, projects
        from loop.context_inspection import request_owner
        from loop.provider import Msg, OpenAICompatProvider
        _,thread=self.call('POST');ident=thread['id'];directory=self.root/ident
        root=W.workspace(projects.conversation(ident)['workspaceId'])['path']
        session=SimpleNamespace(dir=directory,run_id='a'*32,request_context_limit=40000,emit=lambda *args,**kw:None)
        provider=OpenAICompatProvider(base_url='http://127.0.0.1:1/v1',api_key='local-only',model='fixture');provider.max_tokens=1024
        from tools.test_context_checkpoints import fixture_input_tokens
        provider.count_input_tokens=fixture_input_tokens
        messages=[Msg('system','Keep original permissions'),Msg('user','[context-update:check-log:user]\nActual user instruction')]
        WC.append_update(messages,'check-log','OLD_RUNTIME_EVIDENCE',category='projectActivity')
        messages.append(Msg('user','[executor-check-queue]:fixture\nOLD_QUEUE_EVIDENCE',
                            context_parts=(('runtimeUpdate','OLD_QUEUE_EVIDENCE'),)))
        for n in range(14):
            messages.extend([Msg('assistant','',tool_calls=[dict(id=str(n),type='function',function=dict(name='observe',arguments='{}'))]),
                             Msg('tool','x'*9000,tool_call_id=str(n))])
        WC.append_update(messages,'check-log','LATEST_RUNTIME_EVIDENCE',category='projectActivity')
        with request_owner(session,'executor'):
            CM.prepare(provider,provider._body(messages,[]))
        checkpoint=next((directory/'context-checkpoints').glob('cp-*.json'))
        token=set_call(dict(sessionId=ident,runId='new-run',role='executor'));self.addCleanup(reset_call,token)
        with patch('loop.code_service.RuntimeView._resolve_sid',side_effect=self.sv._resolve_sid):
            page=A.tool_read(root,checkpoint.stem[3:],2)
            self.assertTrue(page['historicalEvidence'])
            self.assertTrue(page['historicalRuntime'])
            self.assertIn('OLD_RUNTIME_EVIDENCE',page['text'])
            old_queue=A.tool_read(root,checkpoint.stem[3:],3)
            self.assertTrue(old_queue['historicalRuntime'])
            self.assertIn('OLD_QUEUE_EVIDENCE',old_queue['text'])
            with self.assertRaises(W.Problem):A.tool_read(root,checkpoint.stem[3:],1)
            with self.assertRaises(W.Problem):A.tool_read(root,checkpoint.stem[3:],0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
