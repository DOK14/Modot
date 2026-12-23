"""Output budgets are configurable independently of input context limits."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from loop import models as M
from loop.provider import OpenAICompatProvider as Provider, Msg


class OutputBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith('HARNESS')}
        env.update(HARNESS_MODELS=str(self.root / 'models.json'), HARNESS_PROXY='')
        ctx = patch.dict(os.environ, env, clear=True)
        ctx.start(); self.addCleanup(ctx.stop)
        creds = patch.object(Provider, '_read_creds', return_value={})
        creds.start(); self.addCleanup(creds.stop)
        mc = patch.object(M, '_creds', return_value={})
        mc.start(); self.addCleanup(mc.stop)

    def provider(self, **kw):
        return Provider(base_url='https://api.deepseek.com/v1', api_key='fixture',
                        model='deepseek-flash', **kw)

    def profile(self, **kw):
        result = M.upsert(name='fixture', base_url='https://api.deepseek.com/v1',
                          api_key='fixture', model='deepseek-flash', **kw)
        self.assertTrue(result['ok'], result)
        M.select('main', result['id'])
        return result['id']

    def test_default_output_and_context_stay_separate(self):
        os.environ['HARNESS_CTX'] = '131072'
        pv = self.provider()
        self.assertEqual(pv.max_tokens, 128000)
        self.assertEqual(pv.request_context_limit, 131072)
        self.assertEqual(pv._body([Msg('user', 'hello')], [])['max_tokens'], 128000)

    def test_modot_default_applies_across_endpoints(self):
        for endpoint, model, field in [
            ('https://api.deepseek.com/v1', 'deepseek-v4-pro', 'max_tokens'),
            ('https://gateway.example/v1', 'deepseek-flash', 'max_tokens'),
            ('https://api.deepseek.com/v1', 'deepseek-chat', 'max_tokens'),
            ('https://api.openai.com/v1', 'fixture', 'max_completion_tokens'),
        ]:
            with self.subTest(endpoint=endpoint, model=model):
                pv = Provider(base_url=endpoint, api_key='fixture', model=model)
                self.assertEqual(pv.max_tokens, 128000)
                self.assertEqual(pv._body([], [], stream=True)[field], 128000)

    def test_request_env_profile_credential_precedence_and_zero(self):
        self.profile(max_tokens=64000)
        with patch.object(Provider, '_read_creds', return_value={'HARNESS_MAXTOK': '48000'}):
            self.assertEqual(self.provider().max_tokens, 64000)
            os.environ['HARNESS_MAXTOK'] = '96000'
            self.assertEqual(self.provider().max_tokens, 96000)
            self.assertEqual(self.provider(max_tokens=112000).max_tokens, 112000)
            pv = self.provider(max_tokens=0)
            self.assertNotIn('max_tokens', pv._body([], []))
            self.assertNotIn('max_completion_tokens', pv._body([], []))

    def test_declared_capability_bounds_budget_but_is_not_default_budget(self):
        pid = self.profile(max_output_tokens=393216)
        self.assertEqual(self.provider().max_tokens, 128000)
        self.assertEqual(self.provider(max_tokens=500000).max_tokens, 393216)
        self.assertEqual(self.provider(max_tokens=0).max_tokens, 0)
        self.assertTrue(M.upsert(pid=pid, max_output_tokens=64000)['ok'])
        self.assertEqual(self.provider()._body([], [])['max_tokens'], 64000)

    def test_profile_roundtrip_preserves_optional_values_and_key(self):
        pid = self.profile(max_tokens=0, max_output_tokens=393216)
        self.assertTrue(M.user_action(dict(act='save', id=pid, name='renamed'))['ok'])
        self.assertEqual(M.resolve()['max_tokens'], 0)
        self.assertEqual(M.resolve()['max_output_tokens'], 393216)
        self.assertEqual(M.public()['profiles'][0]['max_tokens'], 0)
        self.assertNotIn('fixture', M.public()['profiles'][0]['key_masked'])
        self.assertTrue(M.user_action(dict(act='save', id=pid, max_tokens=''))['ok'])
        self.assertNotIn('max_tokens', M.resolve())
        self.assertEqual(M.resolve()['api_key'], 'fixture')

    def test_capability_and_model_budget_not_borrowed_for_different_model_or_endpoint(self):
        self.profile(max_tokens=96000, max_output_tokens=64000)
        os.environ['HARNESS_MODEL'] = 'different-model'
        self.assertNotIn('max_tokens', M.resolve())
        self.assertEqual(Provider().max_tokens, 128000)
        os.environ.pop('HARNESS_MODEL')
        os.environ['HARNESS_BASE_URL'] = 'https://other.example/v1'
        self.assertNotIn('max_output_tokens', M.resolve())
        self.assertEqual(Provider().max_tokens, 128000)

    def test_role_profiles_and_zero_env_are_independent(self):
        self.profile(max_tokens=64000)
        os.environ['HARNESS_MAXTOK'] = '0'
        os.environ['HARNESS_REVIEW_MAXTOK'] = '120000'
        self.assertEqual(self.provider().max_tokens, 0)
        self.assertEqual(self.provider(profile='HARNESS_REVIEW').max_tokens, 120000)

    def test_invalid_config_rejected_without_overwriting_file(self):
        pid = self.profile()
        before = M.path().read_bytes()
        for field, value in [('max_tokens', -1), ('max_tokens', True),
                             ('max_tokens', 1.5), ('max_tokens', 'bad'),
                             ('max_output_tokens', 0)]:
            with self.subTest(field=field, value=value):
                r = M.user_action(dict(act='save', id=pid, **{field: value}))
                self.assertFalse(r['ok'])
                self.assertEqual(M.path().read_bytes(), before)

    def test_invalid_env_falls_back_and_explicit_invalid_request_is_rejected(self):
        for value in ('bad', '-4', '1.5'):
            os.environ['HARNESS_MAXTOK'] = value
            self.assertEqual(self.provider().max_tokens, 128000)
        for value in (-1, True, 1.5, 'bad'):
            with self.assertRaises(ValueError):
                self.provider(max_tokens=value)

    def test_existing_completion_field_selection(self):
        pv = Provider(base_url='https://api.openai.com/v1', api_key='fixture', model='fixture', max_tokens=64000)
        body = pv._body([], [])
        self.assertEqual(body['max_completion_tokens'], 64000)
        self.assertNotIn('max_tokens', body)

    def test_changing_saved_model_clears_old_limits_unless_explicitly_rebound(self):
        pid = self.profile(max_tokens=128000, max_output_tokens=393216)
        self.assertTrue(M.upsert(pid=pid, model='another-model')['ok'])
        self.assertNotIn('max_tokens', M.resolve())
        self.assertNotIn('max_output_tokens', M.resolve())
        self.assertTrue(M.upsert(pid=pid, model='third-model', max_tokens=48000)['ok'])
        self.assertEqual(M.resolve()['max_tokens'], 48000)

    def test_per_request_override_does_not_mutate_provider_default(self):
        pv = self.provider()
        seen = []
        def once(req, should_stop=None):
            seen.append(json.loads(req.data))
            return dict(choices=[dict(message=dict(content='ok'), finish_reason='stop')])
        with patch.object(pv, '_once', side_effect=once):
            self.assertEqual(pv.chat([], [], max_tokens=64000).text, 'ok')
            pv.chat([], [])
        self.assertEqual([b['max_tokens'] for b in seen], [64000, 128000])
        self.assertEqual(pv.max_tokens, 128000)

    def test_stream_override_and_declared_capability(self):
        self.profile(max_output_tokens=128000)
        pv = self.provider()
        seen = []
        def stream(req, should_stop=None):
            seen.append(json.loads(req.data))
            yield ('data: ' + json.dumps(dict(choices=[dict(delta=dict(content='ok'), finish_reason='stop')]))).encode()
            yield b'data: [DONE]'
        with patch.object(pv, '_iter_lines', side_effect=stream):
            self.assertEqual(pv.chat_stream([], [], max_tokens=200000).text, 'ok')
        self.assertEqual(seen[0]['max_tokens'], 128000)


if __name__ == '__main__':
    unittest.main()
