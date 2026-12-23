"""Exercise the selected-task index on the actual Loop request, not only its renderer."""

import json
import unittest
from uuid import uuid4

from loop import permissions, projects, workbench as W
from loop.session import Session
from loop.task_selection import TaskSelection
from tools import test_code_read_receipts as fixtures


def handoffs(payload):
    return [m['content'] for m in payload['messages']
            if m['role'] == 'user' and str(m.get('content')).startswith('[model-context:task-handoff]')]


class TaskHandoffTests(unittest.TestCase):
    def setUp(self):
        c = self.case = fixtures.CodeReadReceiptTests()
        self.addCleanup(c.doCleanups)
        c.setUp()

    def reopen(self, *, change=None):
        c = self.case
        goal = dict(taskId='arithmetic', revision=1, entries=[dict(kind='goal', text='Check arithmetic.')])
        c.session.save(effectiveRequirements=goal)
        runtime = c.session.dir / 'runtime.json'
        W.atomic_json(runtime, dict(W.read(runtime), pid=0, state='completed'))
        if change:
            change()
        projects.prepare_turn(c.session.dir, 'Continue the check.')
        self.reads = projects.read_bindings(projects.history_read_resources(c.parent).values())
        c.session = Session(c.session.dir)
        saved = c.session.load()
        c.session.task_input = dict(id='current', revision=1, messageStart=0, readBindings=self.reads)
        c.session.task_selection = TaskSelection(saved, directory=c.session.dir, reads=self.reads)
        c.session.task_selection.text = 'Continue the check.'
        return saved

    def choose(self, selection, *, interrupt=False):
        c = self.case
        output = c.session.dir / 'evidence-output'
        c.session.task_input['readBindings'] = projects.read_bindings(projects.history_read_resources(c.parent).values())
        c.session.save(taskInput=c.session.task_input)
        c.replay(lambda n, _: c.page(line=2, line_count=2) if n == 1 else 'First pair checked.',
                 should_stop=lambda: interrupt and any(output.glob('*.json')),
                 expected_status='paused' if interrupt else 'success')
        page, = output.glob('*.json')
        self.ref = dict(actionId=page.stem, runId=c.session.run_id)
        self.reopen()
        return self.reply(selection)

    def reply(self, selection):
        def answer(n, _):
            if n == 1:
                return 'use_tool_group', dict(group='history', _modot_task=selection)
            if n == 2:
                return 'read_task_requirements', {}
            return 'Done.'
        return self.case.replay(answer)

    def changed_scope(self, answer, change=None):
        c = self.case
        opening = projects.read_bindings(projects.history_read_resources(c.parent).values())
        c.session.task_input['readBindings'] = opening
        c.session.save(taskInput=c.session.task_input)
        requests = c.replay(answer)
        c.session.save(executorWork=dict(taskId='arithmetic', issues={}, checks={}, versions={}, oldState=True))
        saved = self.reopen(change=change)
        self.assertEqual(saved['taskInput']['readBindings'], opening)
        self.assertFalse(projects.covers_reads(self.reads, opening))
        first, second, _ = self.reply('resume:1')
        self.assertFalse(handoffs(first))
        self.assertEqual(c.session.task_input['id'], 'arithmetic')
        self.assertEqual(c.session.task_input['readBindings'], self.reads)
        self.assertNotIn('oldState', c.session.load()['executorWork'])
        text, = handoffs(second)
        return text, [c.receipts(p)[-1] for p in requests[1:]]

    def test_changed_checkout_distinguishes_old_and_current_reads_of_same_path(self):
        c = self.case
        permissions.change_preset(dict(mode='full', expectedRevision=1, confirm=True), c.parent)
        c.file.write_bytes(b'original local contents\n')
        old = c.r['id']
        actions = [c.page(), ('use_tool_group', dict(group='workspace')),
                   ('manage_worktrees', dict(action='create', resource_id=old, name='B')),
                   ('inspect_code', dict(relative_path='calc.py')), 'Both copies checked.']
        text, (local, _, switch, other) = self.changed_scope(lambda n, _: actions[n - 1])
        self.assertIn('Both copies checked.', text)
        self.assertNotIn(old, text)
        self.assertNotIn(str(c.checkout), text)
        self.assertEqual(set(projects.history_read_resources(c.parent)), {switch['current']})
        lines = [line for line in text.splitlines() if line.startswith(('以下记录共用 ', '{'))]
        self.assertIn('历史检出', lines[0])
        self.assertIn(switch['current'], lines[2])
        self.assertNotIn(switch['current'], lines[0])
        for line, page in [(lines[1], local), (lines[3], other)]:
            row = json.loads(line)
            self.assertEqual(row['action_id'], page['_harnessEvidence']['actionId'])
            self.assertEqual(row['path'], 'calc.py')
            self.assertEqual(row['页首'], page['text'].splitlines()[0])
        self.assertNotEqual(local['text'], other['text'])

    def test_removed_attachment_drops_its_answer_but_keeps_authorised_code_read(self):
        c = self.case
        path = c.root / 'note.txt'
        path.write_bytes(b'private appendix')
        rid = uuid4().hex

        def attachment(**body):
            status, result = c.call('POST', f'/{c.parent}/attachments', body)
            self.assertEqual(status, 200, result)

        attachment(referencePath=str(path), importId=rid, staged=True)
        attachment(activate=rid)
        projects.prepare_turn(c.session.dir, '核对附件和代码', attachment_ids=[rid])
        actions = [c.page(), ('read_project_resource', dict(resource_id=rid)), 'Checked private appendix.']
        text, (code, note) = self.changed_scope(lambda n, _: actions[n - 1], lambda: attachment(remove=rid))
        self.assertIn('private appendix', note['text'])
        self.assertIn(code['_harnessEvidence']['actionId'], text)
        self.assertIn('# Project source fixture', text)
        self.assertNotIn('private appendix', text)
        self.assertNotIn(note['_harnessEvidence']['actionId'], text)

    def test_only_after_choice_and_not_persisted_as_user_input(self):
        first, second, third = self.choose('resume:1')
        self.assertFalse(handoffs(first))
        text, = handoffs(second)
        self.assertEqual(handoffs(third), [text])
        self.assertIn(self.ref['actionId'], text)
        self.assertIn('"evidence_revision":', text)
        self.assertIn('"文件版本":', text)
        self.assertIn(self.ref['runId'], text)
        self.assertIn('def convert_0(number):', text)
        self.assertIn('"页末":"    return number * 0 + 1"', text)
        self.assertIn('First pair checked.', text)
        self.assertIn('"整页送达":"已确认"', text)
        self.assertNotIn('task-handoff', json.dumps(self.case.session.load()['msgs']))

    def test_new_task_has_no_prior_receipts(self):
        self.assertFalse(any(handoffs(p) for p in self.choose('new')))

    def test_aside_has_no_prior_receipts(self):
        self.assertFalse(any(handoffs(p) for p in self.choose('aside')))

    def test_page_without_model_delivery_is_located_without_implying_it_was_reviewed(self):
        _, second, _ = self.choose('resume:1', interrupt=True)
        text, = handoffs(second)
        row, = [json.loads(line) for line in text.splitlines() if line.startswith('{')]
        self.assertEqual(row['action_id'], self.ref['actionId'])
        self.assertEqual(row['整页送达'], '未确认')
        self.assertEqual(row['回查范围'], dict(line=2, line_count=2))
        self.assertNotIn('页首', row)
        self.assertNotIn('页末', row)

    def test_scope_change_clears_cached_read_and_public_conclusion(self):
        _, second, _ = self.choose('resume:1')
        self.assertTrue(handoffs(second))
        c = self.case
        self.assertTrue(c.session.task_handoff.render(c.session, self.reads))
        self.assertEqual(c.grant(permission='none', write=False, execute=False, confirm=True)[0], 200)
        live = projects.read_bindings(projects.history_read_resources(c.parent).values())
        self.assertFalse(c.session.task_handoff.render(c.session, live))


if __name__ == '__main__':
    unittest.main()
