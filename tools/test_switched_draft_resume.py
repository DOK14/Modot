"""Resume a stopped L0 task whose sandbox draft is on a parked checkout."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from loop import permissions, project_task_view, projects, workbench as W
from loop.session import Session
from loop.task_selection import TaskSelection
from tools import test_code_read_receipts as fixtures


class SwitchedDraftResumeTests(unittest.TestCase):
    def setUp(self):
        c = self.case = fixtures.CodeReadReceiptTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        self.enterContext(patch.dict(os.environ, HARNESS_L0_COMPLETION_REVIEW='0'))
        permissions.change_preset(dict(mode='full', sandboxDraft=True, expectedRevision=1, confirm=True), c.parent)
        self.origin = c.r['id']
        self.file = c.checkout / 'note.txt'
        c.session.task_input['readBindings'] = projects.read_bindings(projects.history_read_resources(c.parent).values())
        c.session.save(taskInput=c.session.task_input, effectiveRequirements=dict(
            taskId='arithmetic', revision=1, entries=[dict(kind='goal', text='Prepare a note.')]))
        actions = [('use_tool_group', dict(group='workspace')),
                   ('write_project_file', dict(resource_id=self.origin, relative_path=self.file.name,
                                               create=True, text='draft')),
                   ('manage_worktrees', dict(action='create', resource_id=self.origin, name='B'))]
        c.replay(lambda n, _: actions[n - 1], expected_status='paused',
                 should_stop=lambda: len(list((c.session.dir / 'evidence-output').glob('*.json'))) >= len(actions))
        runtime = c.session.dir / 'runtime.json'
        W.atomic_json(runtime, dict(W.read(runtime), pid=0, state='completed'))
        c.session = Session(c.session.dir)
        saved = c.session.load()
        row, = saved['projectWriteback']
        self.assertEqual((row['resourceId'], row['state']), (self.origin, 'retained'))
        self.draft = row['draftId']
        self.assertFalse(self.file.exists())

    def follow(self, tool='inspect_code', *, choice='resume:1', select=True, together=False, expected='success'):
        c = self.case
        question = 'Check another note.' if choice == 'new' else 'Continue the note.'
        projects.prepare_turn(c.session.dir, question)
        live = projects.history_read_resources(c.parent)
        self.assertNotIn(self.origin, live)
        other, = live.values()
        bindings = projects.read_bindings(live.values())
        c.session.task_input = dict(id='current', revision=1, messageStart=0, readBindings=bindings)
        c.session.task_selection = TaskSelection(c.session.load(), directory=c.session.dir, reads=bindings)
        c.session.task_selection.text = question
        actions = [('use_tool_group', dict(group='workspace', _modot_task=choice))]
        if select:
            actions.append(('manage_worktrees', dict(action='select', resource_id=self.origin, checkout_id=self.origin)))
        target = self.origin if select else other['id']
        path_key = 'relative_path' if tool == 'inspect_code' else 'path'
        read_args = {'resource_id': target, path_key: self.file.name}
        if together:
            # The fixture normally emits one call per reply. Let the provider
            # submit the read immediately after the switch in the same reply.
            chat = c.provider.chat

            def batch(*args, **kwargs):
                reply = chat(*args, **kwargs)
                if reply.tool_calls and reply.tool_calls[0]['name'] == 'manage_worktrees':
                    reply.tool_calls.append(dict(id='read-draft', name=tool, args=read_args))
                return reply

            self.enterContext(patch.object(c.provider, 'chat', side_effect=batch))
        else:
            actions.append((tool, read_args))
        read_index = len(actions)
        if select and choice == 'resume:1':
            actions.append(('edit_project_file', dict(resource_id=target, relative_path=self.file.name,
                           old_text='draft', new_text='final', expected_revision=W.digest(b'draft'))))
        requests = c.replay(lambda n, _: actions[n-1] if n <= len(actions) else 'Checked.', expected_status=expected)
        self.assertFalse((Path(other['path']) / self.file.name).exists())
        if together:
            starts = [e['tool'] for e in c.session.events() if e['act'] == 'action' and e['state'] == 'running'
                      and e['run_id'] == c.session.run_id and e['turn'] == read_index]
            self.assertEqual(starts, ['manage_worktrees', tool])
        return c.receipts(requests[read_index])[-1], Session(c.session.dir).load()

    def check_switch_back(self, tool, *, together=False):
        read, saved = self.follow(tool, together=together)
        self.assertEqual(read.get('text'), 'draft', read)
        self.assertEqual(saved['status'], 'success')
        self.assertEqual(saved['taskInput']['id'], 'arithmetic')
        row, = saved['projectWriteback']
        self.assertEqual((row['resourceId'], row['state']), (self.origin, 'published'))
        self.assertEqual(self.file.read_text(), 'final')
        self.assertNotIn('未写回', saved['final'])
        events = [e['results'] for e in self.case.session.events()
                  if e['act'] == 'project_writeback' and e['run_id'] == saved['run_id']]
        self.assertEqual(events, [[row]])

    def test_switch_back_inspects_draft_then_publishes_once(self):
        self.check_switch_back('inspect_code')

    def test_switch_back_reads_project_resource_then_publishes_once(self):
        self.check_switch_back('read_project_resource')

    def test_same_batch_switch_then_inspect_reads_resumed_draft(self):
        self.check_switch_back('inspect_code', together=True)

    def test_same_batch_switch_then_resource_read_sees_resumed_draft(self):
        self.check_switch_back('read_project_resource', together=True)

    def test_staying_on_other_tree_keeps_original_draft(self):
        read, saved = self.follow(select=False, expected='error')
        self.assertFalse(read['ok'])
        row, = saved['projectWriteback']
        self.assertEqual((row['draftId'], row['state']), (self.draft, 'retained'))
        self.assertFalse(self.file.exists())

    def test_new_task_on_original_tree_does_not_take_the_old_draft(self):
        read, saved = self.follow(choice='new')
        self.assertFalse(read['ok'])
        self.assertNotEqual(saved['taskInput']['id'], 'arithmetic')
        self.assertFalse(self.file.exists())
        draft, = project_task_view.recorded(self.case.parent)
        self.assertEqual((draft.marker.stem, draft.record['phase']), (self.draft, 'open'))
