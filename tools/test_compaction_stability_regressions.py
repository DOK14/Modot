"""Regression tests for auto context compaction stability (attachment scope, retain_tokens, tool_calls, CJK bound, overhead)."""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from loop import context_manager as C, context_view as V, history_compaction as H
from loop.context_inspection import request_owner
from loop.provider import Msg, Reply, _context_limit_error
from tools import test_context_checkpoints as F


SUMMARY = '\n'.join('## ' + h + '\n- ' + text for h, text in zip(H.HEADINGS, (
    json.dumps('Keep original user intent intact.'),
    'Python; Modot L0 context compaction.',
    'loop/context_view.py: summarizes older history into checkpoint.',
    'Previous check ran and produced detailed logs.',
    '(none)',
    'Compacting older turns while retaining recent work.',
    'Continue handling the latest user request.',
    'Original history stays archived for read_context_history.',
)))


class CompactionStabilityTests(unittest.TestCase):
    def setUp(self):
        f = F.CheckpointTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.session = f.session
        self.provider = f.provider
        self.events = f.events
        self.session.executor_core = object()
        self.session.task_input = dict(id='task-1')
        self.session.request_context_limit = 131072
        self.provider.count_input_tokens = lambda body: H.measure(body)['tokens']
        p = patch('loop.memory_runtime.prepare_body', side_effect=lambda s, r, b: b)
        p.start()
        self.addCleanup(p.stop)

    def _long_body(self, *, turns=14, tools=None):
        messages = [
            Msg('system', 'LIVE_RULES: compact cleanly'),
            Msg('user', 'Keep original user intent intact.'),
        ]
        for i in range(turns):
            messages += [
                Msg('assistant', f'step {i}: ' + ('detailed log output ' * 1600)),
                Msg('assistant', 'check', tool_calls=[dict(
                    id=f'c{i}', type='function',
                    function=dict(name='run_project_check', arguments='{"cmd":"test"}'),
                )]),
                Msg('tool', json.dumps({'ok': True, 'step': i, 'out': 'result ' * 200}), tool_call_id=f'c{i}'),
            ]
        messages.append(Msg('user', 'Latest user follow-up.', context_parts=(('currentSend', ''),)))
        return self.provider._body(messages, tools or [])

    def test_adding_new_attachment_preserves_existing_compaction_checkpoint_while_revocation_invalidates(self):
        code_res = dict(id='code-1', kind='code', path='/repo', permission='read')
        att_1 = dict(id='att-1', kind='attachment', path='/att/1', permission='read')
        att_2 = dict(id='att-2', kind='attachment', path='/att/2', permission='read')
        initial_scope = dict(projectId='p1', plugins=[], resources=[code_res, att_1])
        self.session.context_scope = deepcopy(initial_scope)

        body = self._long_body()
        with request_owner(self.session, 'executor'), \
                patch('loop.projects.scope', return_value=deepcopy(initial_scope)), \
                patch.object(self.provider, 'chat', return_value=Reply(SUMMARY)):
            compacted = C.prepare(self.provider, body)
        cp_id = compacted.work_summary['archive']['checkpoint_id']
        self.assertTrue(cp_id)

        # Adding a brand-new .md attachment expands attachments (strict superset, zero revocation).
        # The previously committed checkpoint MUST still be reused instead of flooding raw history back in.
        expanded_scope = dict(projectId='p1', plugins=[], resources=[code_res, att_1, att_2])
        self.session.context_scope = deepcopy(expanded_scope)
        self.session.task_input = dict(id='task-2')
        followup = deepcopy(body)
        followup['messages'].append(dict(role='user', content='Attached a new 3KB markdown note.'))
        with patch('loop.projects.scope', return_value=deepcopy(expanded_scope)):
            reused = V.checkpoint(self.session, followup)
            self.assertIsNotNone(reused, 'Adding a new attachment must NOT invalidate prior compaction checkpoint')
            self.assertEqual(reused['archive']['checkpoint_id'], cp_id)

        # Revoking an earlier attachment MUST still immediately invalidate the checkpoint.
        revoked_att_scope = dict(projectId='p1', plugins=[], resources=[code_res, att_2])
        with patch('loop.projects.scope', return_value=deepcopy(revoked_att_scope)):
            self.assertIsNone(V.checkpoint(self.session, followup))

        # Changing/adding a non-attachment resource MUST still invalidate the checkpoint.
        changed_code_scope = dict(projectId='p1', plugins=[], resources=[
            code_res, att_1, dict(id='code-2', kind='code', path='/other', permission='read'),
        ])
        with patch('loop.projects.scope', return_value=deepcopy(changed_code_scope)):
            self.assertIsNone(V.checkpoint(self.session, followup))

    def test_preflight_auto_compaction_relaxes_retain_tokens_when_recent_tail_exceeds_retain_budget(self):
        # One large assistant analysis message + non-prunable (<=8192 char) parallel tool calls (~115K tokens total).
        # Since the recent tool group + assistant reply exceeds retainTokens (~21K) and sits right after user[1],
        # preflight DSH compaction (overflow=False) must relax retain_tokens down toward 0 rather than
        # throwing HistoryCapacityBlocked("没有可提炼的旧工作结论").
        with patch('loop.projects.scope', return_value=dict(resources=[])):
            messages = [
                Msg('system', 'LIVE_RULES: compact cleanly'),
                Msg('user', 'Keep original user intent intact.'),
                Msg('assistant', 'running big parallel batch', tool_calls=[
                    dict(id=f'big_{i}', type='function',
                         function=dict(name='run_shell', arguments=json.dumps({'i': i})))
                    for i in range(60)
                ]),
                *[Msg('tool', json.dumps({'ok': True, 'data': 'x' * 7500}), tool_call_id=f'big_{i}') for i in range(60)],
                Msg('assistant', 'Batch finished.'),
                Msg('user', 'Now continue with this 3KB markdown note.', context_parts=(('currentSend', ''),)),
            ]
            # Wait: user[1] is 1 small message before the big batch, so let's place the big batch directly
            # after a prior checkpoint (where start=2), OR make user[1] small and verify pass 1+2 both succeed!
            # Actually test BOTH: here user[1] is before big batch, so retainTokens stops at index 2 -> pass 1 summarizes
            # ONLY user[1], then pass 2 sees start=2 and boundaries=[]!
            body = self.provider._body(messages, [])
            with request_owner(self.session, 'executor'), \
                    patch.object(self.provider, 'chat', return_value=Reply(SUMMARY)) as chat:
                result = C.prepare(self.provider, body)
            self.assertTrue(chat.called)
            self.assertLess(H.measure(result)['tokens'], 104857)
            self.assertIn('Now continue with this 3KB markdown note.', json.dumps(result))

    def test_convergence_retry_relaxes_retain_tokens_when_pass_one_tail_still_exceeds_threshold(self):
        # Earlier turn + huge recent unprunable (<=8192 char) parallel batch (> retainTokens, > threshold).
        # Pass 1 with retainTokens only summarizes the earlier turn; Pass 2 MUST relax retain_tokens
        # so it compacts the big batch instead of repeating the same cut and aborting with ContextBlocked.
        with patch('loop.projects.scope', return_value=dict(resources=[])):
            messages = [
                Msg('system', 'LIVE_RULES: compact cleanly'),
                Msg('user', 'Keep original user intent intact.'),
                Msg('assistant', 'early small note ' * 300),
                Msg('assistant', 'big batch', tool_calls=[
                    dict(id=f'g_{i}', type='function',
                         function=dict(name='run_shell', arguments=json.dumps({'i': i})))
                    for i in range(60)
                ]),
                *[Msg('tool', json.dumps({'ok': True, 'data': 'y' * 7500}), tool_call_id=f'g_{i}') for i in range(60)],
                Msg('assistant', 'Done with big batch.'),
                Msg('user', 'Next step please.', context_parts=(('currentSend', ''),)),
            ]
            body = self.provider._body(messages, [])
            with request_owner(self.session, 'executor'), \
                    patch.object(self.provider, 'chat', return_value=Reply(SUMMARY)):
                result = C.prepare(self.provider, body)
            self.assertLess(H.measure(result)['tokens'], 104857)
            self.assertIn('Next step please.', json.dumps(result))

    def test_summarize_retries_once_with_tool_choice_none_when_model_emits_tool_calls(self):
        tools = [dict(name='inspect_code', description='read file', parameters={'type': 'object'})]
        body = self._long_body(turns=14, tools=tools)
        sent = []

        def fake_once(req, should_stop=None):
            payload = json.loads(req.data)
            sent.append(payload)
            if len(sent) == 1:
                return dict(
                    choices=[dict(
                        message=dict(
                            content='',
                            tool_calls=[dict(id='tc1', type='function',
                                             function=dict(name='inspect_code', arguments='{}'))],
                        ),
                        finish_reason='tool_calls',
                    )],
                    usage=dict(prompt_tokens=90000, completion_tokens=50),
                )
            return dict(
                choices=[dict(message=dict(content=SUMMARY), finish_reason='stop')],
                usage=dict(prompt_tokens=90000, completion_tokens=400),
            )

        with request_owner(self.session, 'executor'), \
                patch('loop.projects.scope', return_value=dict(resources=[])), \
                patch.object(self.provider, '_once', side_effect=fake_once):
            result = C.prepare(self.provider, body)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[1].get('tool_choice'), 'none')
        self.assertLess(H.measure(result)['tokens'], 104857)

    def test_summarize_unmeasured_prefix_fit_uses_cold_token_bound_for_chinese_history(self):
        # 10 Chinese assistant messages of 25,000 chars each (75,000 UTF-8 bytes each!).
        # Prefix before retain_tokens has 6 Chinese msgs (150,000 chars > 131,072 capacity), triggering unmeasured_input_bound.
        # Under _cold_token_bound (1 unit/char), 5 msgs (~125K) fit inside 131K capacity (8 msgs in first call).
        # Under _unmeasured_bytes (3 bytes/CJK char), even 2 msgs (150K bytes) exceed 131K -> fit=1 (4 msgs in first call).
        del self.provider.count_input_tokens
        messages = [
            Msg('system', '规则'),
            Msg('user', '原始需求'),
            *[Msg('assistant', f'第{i}段' + ('中文历史记录' * 4160)) for i in range(10)],  # ~25,000 chars each
            Msg('user', '最新追问', context_parts=(('currentSend', ''),)),
        ]
        body = self.provider._body(messages, [])
        first_call_msgs = []

        def fake_chat(msgs, tools, **kwargs):
            first_call_msgs.append(len(msgs))
            return Reply(SUMMARY)

        with request_owner(self.session, 'executor'), \
                patch('loop.projects.scope', return_value=dict(resources=[])), \
                patch.object(self.provider, 'chat', side_effect=fake_chat):
            result = C.prepare(self.provider, body)
        # Expect first summary call to carry system + user + >=4 Chinese msgs + SUMMARY_INSTRUCTION (>=7 msgs),
        # NOT clipped down to 1 Chinese msg (<=4 msgs) by 3x UTF-8 _unmeasured_bytes!
        self.assertGreaterEqual(first_call_msgs[0], 7,
                                f'Expected _cold_token_bound fit (>=7 msgs), got per-pass msg counts={first_call_msgs}')
        self.assertIn('最新追问', json.dumps(result, ensure_ascii=False))

    def test_context_limit_error_recognizes_common_upstream_phrasings(self):
        for msg in (
            'prompt is too long: 210000 tokens > 200000 maximum',
            'Range of input length should be [1, 131072]',
            'input token count (150000) exceeds the maximum number of tokens allowed (131072)',
        ):
            parsed = _context_limit_error({'message': msg})
            self.assertIsNotNone(parsed, f'Failed to parse context limit error: {msg}')

    def test_summary_usage_anchors_overhead_for_cold_model_post_compaction_check(self):
        # Case 1: Cold/switched model where system + tools (~95K ASCII chars, ~24K real tokens) + history (~60K chars)
        # triggers unmeasured_input_bound, summarize() runs WITH tools and gets verified prompt_tokens (~30K).
        # That verified usage MUST tighten dialogue overhead so post-compaction H.measured() stays below threshold
        # even when retained tail + tools + system > 131K ASCII chars!
        del self.provider.count_input_tokens
        big_tools = [
            dict(name=f'tool_{i}', description='detailed tool schema specification ' * 105, parameters={'type': 'object'})
            for i in range(18)
        ]  # ~66K chars
        messages = [
            Msg('system', 'Detailed system prompt rules. ' * 900),  # ~27K chars
            Msg('user', 'Keep original user intent intact.'),
            *[Msg('assistant', f'turn {i} ' + ('code detail ' * 900)) for i in range(12)],  # ~130K chars
            Msg('user', 'Follow up with small md attachment.', context_parts=(('currentSend', ''),)),
        ]
        body = self.provider._body(messages, big_tools)

        def fake_once(req, should_stop=None):
            return dict(
                choices=[dict(message=dict(content=SUMMARY), finish_reason='stop')],
                usage=dict(prompt_tokens=30000, completion_tokens=300),
            )

        with request_owner(self.session, 'executor'), \
                patch('loop.projects.scope', return_value=dict(resources=[])), \
                patch.object(self.provider, '_once', side_effect=fake_once):
            result = C.prepare(self.provider, body)
            after = H.measured(self.provider, result, 131072)
            overhead_tokens = C.dialogue_meter_for(self.provider)['overhead']['tokens']
        self.assertNotEqual(after['source'], 'unmeasured_input_bound')
        self.assertLess(after['tokens'], 104857)
        self.assertEqual(overhead_tokens, 30000)

    def test_minimum_summary_drops_tools_if_tools_alone_overflow_cold_bound(self):
        # Case 2: Cold model where system (~27K) + huge tools (~105K) alone exceed 131K ASCII chars.
        # Even for the minimum summary boundary, summarize() drops tools instead of failing immediately.
        del self.provider.count_input_tokens
        huge_tools = [
            dict(name=f'tool_{i}', description='detailed tool schema specification ' * 165, parameters={'type': 'object'})
            for i in range(18)
        ]
        messages = [
            Msg('system', 'Detailed system prompt rules. ' * 900),
            Msg('user', 'Keep original user intent intact.'),
            *[Msg('assistant', f'turn {i} ' + ('code detail ' * 300)) for i in range(6)],
            Msg('user', 'Follow up.', context_parts=(('currentSend', ''),)),
        ]
        body = self.provider._body(messages, huge_tools)
        seen_tool_counts = []

        def fake_once(req, should_stop=None):
            payload = json.loads(req.data)
            seen_tool_counts.append(len(payload.get('tools', [])))
            return dict(
                choices=[dict(message=dict(content=SUMMARY), finish_reason='stop')],
                usage=dict(prompt_tokens=12000, completion_tokens=200),
            )

        with request_owner(self.session, 'executor'), \
                patch('loop.projects.scope', return_value=dict(resources=[])), \
                patch.object(self.provider, '_once', side_effect=fake_once):
            # Also verify summarize() itself succeeds by dropping tools when needed.
            projected = V.project(self.session, 'executor', body)
            compacted = V.summarize(self.provider, self.session, 'executor', projected, None, capacity=131072, retain_tokens=0)
        self.assertIn(0, seen_tool_counts)
        self.assertLess(H.measure(compacted)['tokens'], H.measure(projected)['tokens'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
