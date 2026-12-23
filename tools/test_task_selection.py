"""Main-model task binding on the first real response, independent of tool use."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from loop.executor_core import ExecutorCore
from loop.provider import Msg, Reply
from loop.task_selection import HeaderStream, TaskSelection


def paused():
    return dict(run_id='last', status='paused',
                taskInput=dict(id='code', revision=3, readBindings={'repo': 'one'}),
                effectiveRequirements=dict(taskId='code', revision=3,
                                           entries=[dict(kind='goal', text='fix math')]),
                executorWork=dict(taskId='code', checks={'sum': 'failed'}))


class TaskSelectionTests(unittest.TestCase):
    def test_old_task_recovers_only_the_annotated_goal_and_keeps_receipts(self):
        from loop import task_input
        from loop.projects import RESOURCE_NOTICE

        quoted = '请核对原目录和这段示例' + RESOURCE_NOTICE + '[{"id":"user-example"}]'
        runtime = RESOURCE_NOTICE + '[{"id":"old-root"}]'
        prepared = quoted + '\n宿主说明' + runtime + '\n'
        question = Msg('user', '[goal]\n' + prepared, context_parts=[
            ('task', quoted), ('system', '\n宿主说明'), ('resources', runtime)])
        receipt = Msg('tool', '{"resourceId":"old-root"}', tool_call_id='history')
        state = paused()
        old = state['effectiveRequirements']
        old['entries'][0]['text'] = prepared
        old['entries'].append(dict(kind='amend', text='保留 old-root 这个名称'))
        state.update(msgs=[question.dump(), receipt.dump()], task=task_input.effective_text(old))
        before = deepcopy(state['msgs'])
        parked = deepcopy(old)
        parked['taskId'] = 'other'
        state['dialogueTasks'] = dict(tasks={'other': dict(id='other', effectiveRequirements=parked)})

        task_input.restore_user_goals(state)
        for material in (old, parked):
            self.assertEqual(material['entries'][0]['text'], quoted)
            self.assertEqual(material['entries'][1]['text'], '保留 old-root 这个名称')
            self.assertEqual(material['contentHash'], task_input.requirements_hash(material))
        self.assertEqual(state['msgs'], before)
        self.assertEqual(state['task'], task_input.effective_text(old))
        selected = TaskSelection(state)
        _, goal = selected.resolve('resume:1', 'again', '接着做')
        self.assertEqual(goal['entries'], old['entries'])
        self.assertNotIn(runtime, task_input.effective_text(goal))

    def test_user_pasted_catalogue_is_not_a_host_annotation(self):
        from loop import task_input
        from loop.projects import RESOURCE_NOTICE

        goal = '请解释' + RESOURCE_NOTICE + '[{"id":"old-root"}]'
        state = paused()
        state['effectiveRequirements']['entries'][0]['text'] = goal
        state['msgs'] = [Msg('user', goal, context_parts=[('task', goal)]).dump()]
        before = deepcopy(state)
        task_input.restore_user_goals(state)
        self.assertEqual(before, state)

    def test_stream_split_at_every_character_preserves_indentation_and_hides_header(self):
        for answer in ('    pass\n', '[[action:7]]\n    pass', '答复中提到 [[task:new]]'):
            out = []
            stream = HeaderStream(lambda k, s: out.append(s))
            for char in '[[task:aside]]\r\n' + answer:
                stream.add('text', char)
            stream.flush()
            self.assertEqual(''.join(out), answer)

    def test_repeated_route_after_history_lookup_is_not_part_of_the_answer(self):
        for text, expected in (
            ('[[task:resume:2]]\n银河露营', '银河露营'),
            ('合计 1776 元。\n\n[[task:resume:2]]\n[[task:complete]]', '合计 1776 元。\n\n'),
            ('说明\n[[task:new]] 是一种写法。\n    [[task:aside]]', None),
            ('前言\n````text\n[[task:new]]\n```\n[[task:resume:1]]\n````\n正文', None),
            ('~~~\r\n[[task:aside]]\r\n~~~\r\n[[task:amend:2]]\r\n    x', '~~~\r\n[[task:aside]]\r\n~~~\r\n    x'),
            ('答复中的 `[[task:new]]` 和 [[action:7]]', None),
        ):
            expected = text if expected is None else expected
            with self.subTest(text=text):
                out = []
                stream = HeaderStream(lambda k, s: out.append(s))
                for char in text:
                    stream.add('text', char)
                stream.flush()
                self.assertEqual(''.join(out), expected)
                self.assertEqual(HeaderStream.body(text), expected)

    def test_repeated_header_cannot_rebind_tool_selection(self):
        pick = TaskSelection(paused())
        reply = Reply('[[task:resume:1]]\n正文\n[[task:new]]')
        self.assertEqual(pick.take_choice(reply), 'resume:1')
        self.assertEqual(reply.text, '正文\n')
        self.assertEqual(pick.take_choice(Reply('\r\n[[task:resume:1]]\n正文')), 'resume:1')

    def test_stream_retry_discards_only_the_interrupted_fragment(self):
        out = []
        stream = HeaderStream(lambda k, s: out.append((k, s)))
        stream.add('text', '[[tas')
        stream.add('interrupted', '')
        stream.add('text', '[[task:resume:1]]')
        stream.add('text', '\n正文')
        stream.flush()
        self.assertEqual(out, [('interrupted', ''), ('text', '正文')])

    def test_tool_choice_never_changes_registered_signature_or_actual_tool_input(self):
        pick = TaskSelection(paused())
        schemas = [dict(name='read', parameters=dict(type='object', properties={'path': {'type': 'string'}},
                                                      required=['path']))]
        original = deepcopy(schemas)
        wire, = pick.tool_schemas(schemas)
        self.assertEqual(wire['parameters']['required'], ['_modot_task', 'path'])
        self.assertEqual(schemas, original)
        for control in ('aside', 'new', 'resume:1'):
            reply = Reply(tool_calls=[dict(name='read', args=dict(path=p, _modot_task=control))
                                      for p in ('first', 'second')])
            self.assertEqual(pick.take_choice(reply), control)
            self.assertEqual([c['args'] for c in reply.tool_calls], [{'path': 'first'}, {'path': 'second'}])
            self.assertEqual(pick.take_choice(Reply('[[task:' + control + ']]\nOK')), control)

    def test_foreign_parameter_is_not_transport_metadata(self):
        pick = TaskSelection(paused())
        schemas = [dict(name='third_party', parameters=dict(type='object', properties={'_modot_task': {}}))]
        self.assertEqual(pick.tool_schemas(schemas), schemas)
        reply = Reply(tool_calls=[dict(name='third_party', args={'_modot_task': 'new'})])
        self.assertEqual(pick.take_choice(reply), '')
        self.assertEqual(reply.tool_calls[0]['args'], {'_modot_task': 'new'})

    def test_no_selection_or_unknown_number_never_guesses_from_user_words_or_tools(self):
        for calls in ([], [dict(name='read', args={})]):
            for output in ('正文', '[[task:resume:9]]\n正文'):
                pick = TaskSelection(paused())
                reply = Reply(output, tool_calls=calls)
                binding, _ = pick.resolve(pick.take_choice(reply), 'other', '继续，写第二章')
                self.assertEqual(reply.text, '正文')
                self.assertEqual((binding['id'], binding['selection']), ('other', 'unresolved'))
                self.assertEqual(pick.directory['active'], 'code')

    def test_prompt_only_projects_this_submission_not_saved_messages(self):
        pick = TaskSelection(paused())
        original = [Msg('system', 'sys'), Msg('user', 'prior'), Msg('user', '继续')]
        pick.submission = original[-1]
        origins = {}
        sent = pick.project(original, origins)
        self.assertEqual([m.content for m in original], ['sys', 'prior', '继续'])
        self.assertIs(origins[id(sent[-1])], original[-1])
        self.assertIn('fix math', sent[0].content)
        self.assertIn('[[task:resume:1]]', sent[-1].content)
        self.assertEqual(sent[1].content, 'prior')

    @patch('loop.delivery_review.bind_pending_requirements')
    def test_actual_executor_reads_selected_work_before_its_first_tool(self, bind):
        pick = TaskSelection(paused(), reads={'repo': 'one'})
        pick.text = '回到前面的计算问题'
        pick.tool_schemas([dict(name='read_task_requirements', parameters={'type': 'object'})])
        reply = Reply(tool_calls=[dict(name='read_task_requirements', args={'_modot_task': 'resume:1'})])
        session = SimpleNamespace(dir=Path('chat'), run_id='now', task_input=dict(id='now', messageStart=8),
                                  save=Mock(), emit=Mock(), task_selection=pick)
        core = ExecutorCore.__new__(ExecutorCore)
        core.session = session
        pick.accept(session, reply, core)
        self.assertEqual(core.requirements()['text'], '[goal]\nfix math')
        self.assertEqual(core.state['checks'], {'sum': 'failed'})
        self.assertEqual((core.task['id'], core.task['messageStart']), ('code', 8))
        self.assertEqual(session.save.call_args.kwargs['dialogueTasks']['active'], 'code')
        self.assertEqual(reply.tool_calls[0]['args'], {})
        bind.assert_called_once_with('chat', 'code')

    def test_related_question_does_not_change_goal_then_amend_survives_aside_and_switch(self):
        checkpoint = paused()
        choices = [('resume:1', '为什么单列运费？'), ('amend:1', '改成 320 册'),
                   ('aside', '你还在吗？'), ('new', '给咖啡店取名'), ('resume:2', '调整后每册多少？')]
        for n, (choice, text) in enumerate(choices):
            pick = TaskSelection(checkpoint)
            run = 'reply-' + str(n)
            binding, material = pick.resolve(choice, run, text)
            if choice == 'aside':
                self.assertEqual(pick.directory['active'], 'code')
            elif choice == 'new':
                self.assertEqual(pick.directory['active'], run)
            else:
                self.assertEqual(binding['id'], 'code')
                self.assertEqual(binding['revision'], 3 if n == 0 else 4)
                self.assertEqual([e['text'] for e in material['entries']],
                                 ['fix math'] if n == 0 else ['fix math', '改成 320 册'])
            checkpoint = dict(run_id=run, status='success', taskInput=binding,
                              effectiveRequirements=material, dialogueTasks=pick.directory)

    def test_handoff_recovers_original_span_and_keeps_later_requirement_change(self):
        checkpoint = paused()
        checkpoint['taskInput'].update(messageStart=1, suspendedOperation='wait')
        checkpoint['msgs'] = ['older', 'open original tab', 'wait for user']
        saved = TaskSelection(checkpoint).directory
        binding = dict(id='code', revision=4, messageStart=3, readBindings={'repo': 'one'})
        latest = dict(checkpoint['effectiveRequirements'], revision=4)
        newer = dict(checkpoint, run_id='later', taskInput=binding, effectiveRequirements=latest,
                     msgs=checkpoint['msgs'] + ['follow-up'], dialogueTasks=saved)
        for scope in ('one', 'changed'):
            selector = TaskSelection(newer, reads={'repo': scope})
            restored, messages = selector.resume_handoff(newer, 'wait')
            self.assertEqual(messages, checkpoint['msgs'][1:] if scope == 'one' else [])
            self.assertEqual(restored['taskInput']['messageStart'], 4)
            self.assertEqual(restored['taskInput']['revision'], 4)
            self.assertEqual(restored['effectiveRequirements'], latest)
            self.assertEqual(bool(restored['executorWork']), scope == 'one')
            self.assertNotIn('wait', selector.directory['handoffs'])

    def test_interrupted_progress_and_wait_question_are_scoped_to_their_original_run(self):
        checkpoint = dict(paused(), waitQuestion='private question',
                          interruptedWrites=[dict(actionId='saved-action', path='done.txt')])
        pick = TaskSelection(checkpoint, reads={'repo': 'one'})
        pick.interrupted(dict(runId='unrelated', said_tail=['other answer']))
        self.assertNotIn('other answer', pick.instructions())
        pick.interrupted(dict(runId='last', said_tail=['working note'], tools_tail=['read(ok)']))
        self.assertIn('working note', pick.instructions())
        self.assertIn('saved-action', pick.instructions())
        reopened = dict(run_id='ping', taskInput={'selection': 'aside'}, dialogueTasks=pick.directory)
        limited = TaskSelection(reopened, reads={'repo': 'different'})
        note = limited.instructions()
        self.assertIn('fix math', note)
        for fragment in ('working note', 'read(ok)', 'private question', 'saved-action', 'done.txt'):
            self.assertNotIn(fragment, note)


if __name__ == '__main__':
    unittest.main()
