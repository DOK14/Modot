"""Retired presets cannot enter requests; current memory and user history remain."""
import importlib.util
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from loop import agents as A, charter as C, execution_policy as E
from loop import memory_runtime as MR, memory_service as M, paths as P
from loop.native_entry import NativeEntry
from loop.provider import MockProvider, Msg
from loop.session import Session
from loop.tools import default_registry
from tools.test_l0_core_slimming import NativeToolsFixture, CORE, exposed

PRESET = 'RETIRED_PRESET_MUST_NEVER_LOAD'
CURRENT = 'CURRENT_SESSION_MEMORY_MUST_REMAIN'


class PresetRetirement(NativeToolsFixture):
    def config(self):
        folder = self.fixture.root / 'retired-presets'
        (folder / 'tree').mkdir(parents=True, exist_ok=True)
        (folder / 'tree/Old.md').write_text('# Old\n## Preset\n' + PRESET, encoding='utf8')
        return dict(roots=[str(folder)], charter=['Old'], active_mode='full',
            inject='every', modes=dict(full=dict(layers=['Old'])),
            context_limit=131072, memory_tiers='facts=edit,rules=propose,habits=propose')

    def test_native_request_ignores_full_every_presets_and_preserves_tools(self):
        self.session.task_input = dict(self.session.task_input, kind='new')
        provider = MockProvider([dict(text='Completed with explicit remaining scope.', finish_reason='stop')])
        entry = NativeEntry(self.session, self.root, lambda: False)
        self.addCleanup(entry.close)
        with patch.object(C, 'load_config', return_value=self.config()), \
             patch.object(C, 'build', side_effect=AssertionError('Preset compiler reached a runtime request')):
            reg = default_registry(self.root, sub_provider=provider)
            system, fragments, task, parts = entry.prepare(reg, 'BASE', 'BASE',
                self.session.task_input, None, 'Original user requirement', [('task','Original user requirement')], None)
            self.assertEqual(exposed(reg), CORE)
            for name in ('task', 'add_layer', 'read_layer'):
                self.assertIsNone(reg.get(name))
            result = entry.run(task, provider, reg, lambda: dict(ok=False, why='Unverified scope'),
                session=self.session, system=system, system_fragments=fragments,
                task_message=Msg('user', task, context_parts=parts), ctx_limit=131072,
                max_turns=0, should_stop=lambda: False)
        self.assertEqual(result['status'], 'success')
        self.assertEqual(provider.i, 1)
        self.assertIn('Original user requirement', str(provider.seen))
        self.assertNotIn(PRESET, str(provider.seen))
        self.assertFalse(result['verify']['ok'])

    def test_existing_preset_tree_is_absent_from_views_and_current_memory_requests(self):
        ident = self.fixture.t['id']
        node = M.mutate(ident, dict(expectedRevision=0, title='Collected memory', body=CURRENT))
        with patch.object(C, 'load_config', return_value=self.config()), \
             patch.object(C, 'build', side_effect=AssertionError('Preset projection reached')):
            view = M.resolve(ident)
            self.assertTrue(any(n['id'] == node['id'] for n in view['nodes']))
            self.assertNotIn(PRESET, json.dumps(view, ensure_ascii=False))
            body = MR.prepare_body(self.session, 'executor', dict(messages=[
                dict(role='system', content='Stable runtime instructions'),
                dict(role='user', content='Current user requirement')]))
        text = json.dumps(body, ensure_ascii=False)
        self.assertIn(CURRENT, text)
        self.assertIn('Current user requirement', text)
        self.assertNotIn(PRESET, text)

    def test_unadopted_habit_file_is_preserved_without_becoming_current_memory(self):
        from loop import habits as H
        file = self.fixture.root/'manual-habits.md'
        original = '# Habits\n## Draft\n### Not adopted\n' + PRESET + '\n'
        file.write_text(original, encoding='utf8')
        with patch.object(H, 'path', return_value=file):
            self.assertNotIn(PRESET, json.dumps(M.resolve(self.fixture.t['id']), ensure_ascii=False))
        self.assertEqual(file.read_text(encoding='utf8'), original)

    def test_generic_subagent_keeps_scoped_facts_without_old_preset_prompt(self):
        with patch.object(C, 'build', side_effect=AssertionError('Subagent loaded presets')), \
             patch('loop.facts.block', return_value=CURRENT):
            body = A.system_prompt(dict(name='general', desc='Assigned investigation', body='Only this assigned task',
                memory='project', write=True), self.root)
        self.assertIn(CURRENT, body)
        self.assertIn('Only this assigned task', body)
        self.assertIn('隔离副本', body)
        self.assertNotIn(PRESET, body)
        self.assertNotIn('这个项目的规矩', body)

    def test_generic_subagent_actual_turn_has_no_preset_injection(self):
        from loop import subagent
        provider = MockProvider([dict(text='Assigned investigation completed.', finish_reason='stop')])
        with patch.object(C, 'build', side_effect=AssertionError('Subagent invoked preset compiler')):
            result = subagent.run('Investigate only the assigned question.', provider, self.root)
        self.assertTrue(result['ok'], result)
        self.assertEqual(provider.i, 1)
        self.assertIn('Investigate only the assigned question.', str(provider.seen))
        self.assertNotIn(PRESET, str(provider.seen))
        self.assertNotIn('这个项目的规矩（习惯 + 规则）', str(provider.seen))

    def test_managed_resume_does_not_restore_frozen_charter_or_lose_dialogue(self):
        spec = importlib.util.spec_from_file_location('preset_retirement_main',
            Path(__file__).resolve().parents[1] / 'bin/run-task.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        saved = Session(self.fixture.root/'runs'/self.fixture.t['id'])
        saved.save(status='paused', task='Original user requirement', charter_text=PRESET,
            msgs=[Msg('user', 'Original user requirement').dump(),
                  Msg('assistant', 'Prior factual progress stays in history.').dump()])
        provider = MockProvider([dict(text='Continued normally.', finish_reason='stop')])
        provider.base_url, provider.model, provider.api_key = '', 'fixture', ''
        original_dir = os.getcwd()
        try:
            with patch.object(module.PR, 'chain_from_env', return_value=provider), \
                 patch.object(C, 'build', side_effect=AssertionError('Resume rebuilt presets')), \
                 patch.object(module, '_post'), patch.object(C, 'load_config', return_value=self.config()), \
                 patch.dict(os.environ, HARNESS_MODELS=str(self.fixture.root/'no-models'),
                     HARNESS_CREDS=str(self.fixture.root/'no-credentials')), redirect_stdout(io.StringIO()):
                result = module.main(['--resume', str(saved.dir), '--cwd', str(self.root),
                    '--out', str(self.fixture.root/'resumed.md'), '--execution-config',
                    json.dumps(dict(E.defaults(), charter='legacy', contextLimit=131072)), '--no-stream'])
            self.assertEqual(result, 0)
            self.assertNotIn(PRESET, str(provider.seen))
            self.assertIn('Prior factual progress stays in history.', str(provider.seen))
            self.assertEqual(saved.load()['status'], 'success')
            self.assertEqual(saved.load()['charter_text'], PRESET, 'Original evidence is not rewritten')
        finally:
            os.chdir(original_dir)

    def test_first_start_does_not_seed_old_rule_library(self):
        app, data = self.fixture.root/'app', self.fixture.root/'data'
        (app/'memory/tree').mkdir(parents=True)
        (app/'memory/tree/Old.md').write_text(PRESET, encoding='utf8')
        with patch.object(P, 'app_root', return_value=app), patch.object(P, 'data_root', return_value=data):
            result = P.seed()
        self.assertEqual(result['error'], '')
        self.assertFalse((data/'memory').exists())
