"""Exercise per-turn Grok effort through the normal L0 tool and model path."""
import json
import os
import unittest
from unittest.mock import patch

from loop import context_manager, models, projects, workbench
from loop.adaptive_reasoning import NextEffort
from loop.context_inspection import request_owner
from loop.executor_core import ExecutorCore
from loop.loop import run
from loop.provider import Msg, OpenAICompatProvider, Reply
from loop.session import Session
from loop.tools import default_registry
from tools.test_conversations import ConversationFixture


class AdaptiveReasoningTests(ConversationFixture, unittest.TestCase):
    def provider(self, effort):
        profile = dict(model='grok-4.7', base_url='https://api.x.ai/v1', api_key='fixture',
                       reasoningEffort=effort, adaptiveReasoning=True,
                       capabilities=dict(reasoningEfforts=['low', 'high']))
        with patch.object(models, 'resolve', return_value=profile), patch.dict(os.environ,
                HARNESS_API_KEY='', HARNESS_MODEL='', HARNESS_REASONING='', HARNESS_BASE_URL=''):
            return OpenAICompatProvider()

    def test_two_decisions_no_classifier_request_or_extra_tool_arguments(self):
        _, thread = self.call("POST", body={"workFolder": True})
        ident = thread['id']
        directory = self.root / ident
        workspace = workbench.workspace(projects.conversation(ident)['workspaceId'])['path']
        session = Session(directory)
        session.run_id = workbench.RT.register(directory, os.getpid())["run_id"]
        session.task_input = dict(id='test', revision=1, kind='new')
        session.context_scope = projects.snapshot(ident)
        provider = self.provider('adaptive')
        context_manager.bind_capacity(session, provider, 131072)
        core = ExecutorCore(session, workspace)
        registry = default_registry(workspace)
        core.install(registry)
        wire = []

        def respond(request, should_stop=None):
            body = json.loads(request.data)
            wire.append(body)
            self.assertNotIn('modot_next_effort', json.dumps(body.get('input', body.get('messages'))))
            if len(wire) == 3:
                return dict(
                    id='resp_3',
                    status='completed',
                    output=[dict(type='message', role='assistant', content=[dict(type='output_text', text='Done.')])],
                )
            schema = next(
                (t['parameters'] if 'parameters' in t else t['function']['parameters'])
                for t in body['tools']
                if (t.get('name') or (t.get('function') or {}).get('name')) == 'use_tool_group'
            )
            self.assertEqual(schema['properties']['modot_next_effort']['enum'], ['low', 'high'])
            group, level = [('history', 'low'), ('verification', 'high')][len(wire)-1]
            args = json.dumps(dict(group=group, modot_next_effort=level))
            return dict(
                id=f'resp_{len(wire)}',
                status='completed',
                output=[dict(type='function_call', call_id=str(len(wire)), name='use_tool_group', arguments=args)],
                usage=dict(input_tokens=18000, output_tokens=16),
            )

        with request_owner(session, 'executor'), patch.object(provider, '_once', side_effect=respond):
            result = run('Inspect previous work.', provider, registry, lambda: dict(ok=True),
                         session=session, execution_core=core, executor_only=True, max_turns=3)
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual(
            [(req.get('reasoning') or {}).get('effort') if 'reasoning' in req else req.get('reasoning_effort') for req in wire],
            [None, 'low', 'high'],
        )
        actions = [row for row in result['actions'] if row['act'] == 'tool']
        self.assertEqual([row['args'] for row in actions], [{'group': 'history'}, {'group': 'verification'}])
        self.assertTrue(all(row['ok'] for row in actions))

    def test_fixed_default_and_non_executor_calls_preserve_their_settings(self):
        messages = [Msg('user', 'Question')]
        adaptive = self.provider('adaptive')
        plan = NextEffort(adaptive)
        plan.next = 'low'
        session = Session(self.root)
        with plan.request():
            self.assertNotIn('reasoning_effort', adaptive._body(messages, []))
            with request_owner(session, 'executor'):
                self.assertNotIn('reasoning_effort', self.provider('')._body(messages, []))
                self.assertEqual(self.provider('high')._body(messages, [])['reasoning_effort'], 'high')
                session.context_summary_active = True
                self.assertNotIn('reasoning_effort', adaptive._body(messages, []))
            with request_owner(session, 'project-writeback'):
                self.assertNotIn('reasoning_effort', adaptive._body(messages, []))
        session.context_summary_active = False
        with request_owner(session, 'executor'):
            self.assertNotIn('reasoning_effort', adaptive._body(messages, []))

    def test_hint_is_per_batch_and_never_overwrites_plugin_schema(self):
        plan = NextEffort(self.provider('adaptive'))
        own = dict(name='own', parameters={'type':'object', 'properties':{'modot_next_effort':{'type':'integer'}}})
        other = dict(name='other', parameters={'type':'object', 'properties':{}})
        schemas = plan.schemas([own, other])
        self.assertEqual(schemas[0], own)
        self.assertEqual(other['parameters']['properties'], {})
        calls = [dict(name='own', args=dict(modot_next_effort=7)),
                 dict(name='other', args=dict(modot_next_effort='low')),
                 dict(name='other', args=dict(modot_next_effort='high'))]
        reply = Reply('', tool_calls=calls)
        plan.accept(reply)
        self.assertEqual(plan.next, 'low')
        self.assertEqual([c['args'] for c in reply.tool_calls], [{'modot_next_effort':7}, {}, {}])
        plan.accept(Reply('', tool_calls=[dict(name='other', args={'modot_next_effort':'unreported'})]))
        self.assertIsNone(plan.next)


if __name__ == '__main__':
    unittest.main()
