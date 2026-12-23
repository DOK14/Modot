"""Provider-boundary limits: estimates never authorize context removal."""
import json
import io
import urllib.error
import unittest
from unittest.mock import patch

from loop import context_manager as C
from loop.context_inspection import request_owner
from tools import test_context_checkpoints as checkpoint_fixture
from loop.provider import Msg,ProviderError
from loop import execution_policy as E,workbench as W


class StrictContextLimitsTests(unittest.TestCase):
    def setUp(self):
        fixture=checkpoint_fixture.CheckpointTests();fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture;self.session=fixture.session;self.provider=fixture.provider
        if hasattr(self.provider,'count_input_tokens'):del self.provider.count_input_tokens

    def test_estimate_output_reserve_and_safety_margin_cannot_trigger_compaction(self):
        body=self.fixture.body()
        self.assertGreater(C.assess(body,50000)['estimatedTotal'],50000)
        with request_owner(self.session,'executor'):
            actual=C.prepare(self.provider,body)
        self.assertEqual(actual,body)
        self.assertFalse((self.fixture.root/'context-checkpoints').exists())

    def test_precompact_hook_runs_only_at_the_confirmed_boundary(self):
        body=self.fixture.body()
        with request_owner(self.session,'executor'),patch('loop.hooks.run',return_value=[]) as hook:
            C.prepare(self.provider,body);hook.assert_not_called()
            C.record_usage(self.provider,body,dict(prompt_tokens=50000))
            C.prepare(self.provider,body)
            hook.assert_called_once()
            self.assertEqual(hook.call_args.args[1]['tokens'],50000)
            self.assertEqual(hook.call_args.args[1]['limit'],50000)

    def test_api_confirmed_overflow_archives_then_retries_without_replaying_tools(self):
        messages=[Msg.load(message) for message in self.fixture.body()['messages']]
        sent=[]
        def once(request,should_stop=None):
            body=json.loads(request.data);sent.append(body)
            if len(sent)==1:
                payload=dict(error=dict(code='context_length_exceeded',message='Context window exceeded',context_window=50000,input_tokens=51000))
                raise urllib.error.HTTPError(request.full_url,400,'bad request',{},io.BytesIO(json.dumps(payload).encode()))
            return dict(choices=[dict(message=dict(content='Recovered without tool replay'),finish_reason='stop')],usage=dict(prompt_tokens=12000))
        with request_owner(self.session,'executor'),patch.object(self.provider,'_once',side_effect=once),patch('loop.context_inspection.capture'):
            reply=self.provider.chat(messages,[])
        self.assertEqual(reply.text,'Recovered without tool replay')
        self.assertEqual(len(sent),2)
        self.assertLess(len(json.dumps(sent[1])),len(json.dumps(sent[0])))
        checkpoint=next((self.fixture.root/'context-checkpoints').glob('cp-*.json'))
        self.assertEqual(json.loads(checkpoint.read_text(encoding='utf-8'))['trigger']['kind'],'api_context_limit')

    def test_manual_context_floor_and_old_preferences_only_upgrade_for_future_runs(self):
        with self.assertRaises(W.Problem):E.validate(dict(contextLimit=100000))
        self.assertEqual(E.validate(dict(contextLimit=131072))['contextLimit'],131072)
        self.assertEqual(E.validate(dict(contextLimit=307200))['contextLimit'],307200)
        self.assertEqual(E.validate(dict(contextLimit=0))['contextLimit'],0)
        old=dict(execution=dict(E.defaults(),contextLimit=60000),executionRolesVersion=E.ROLE_LAYOUT_VERSION)
        self.assertEqual(E.saved_config(old)['contextLimit'],131072)
        self.assertEqual(old['execution']['contextLimit'],60000)

    def test_repeated_api_overflow_adopts_from_the_original_working_history(self):
        messages=[Msg.load(message) for message in self.fixture.body()['messages']];sent=[]
        def once(request,should_stop=None):
            sent.append(json.loads(request.data))
            if len(sent)<3:
                payload=dict(error=dict(code='context_length_exceeded',context_window=50000,input_tokens=51000))
                raise urllib.error.HTTPError(request.full_url,400,'bad request',{},io.BytesIO(json.dumps(payload).encode()))
            return dict(choices=[dict(message=dict(content='Recovered'),finish_reason='stop')],usage=dict(prompt_tokens=10000))
        with request_owner(self.session,'executor'),patch.object(self.provider,'_once',side_effect=once),patch('loop.context_inspection.capture'):
            self.provider.chat(messages,[])
        self.assertEqual(len(sent),3)
        self.assertTrue(C.adopt(self.session,'executor',messages))
        self.assertEqual([m.to_dict() for m in messages],sent[-1]['messages'])
        self.assertLess(len(json.dumps(sent[2])),len(json.dumps(sent[1])))

    def test_actual_returned_usage_triggers_only_after_the_configured_limit(self):
        messages=[Msg.load(message) for message in self.fixture.body()['messages']]
        sent=[]
        def once(request,should_stop=None):
            sent.append(json.loads(request.data))
            return dict(choices=[dict(message=dict(content='Observed'),finish_reason='stop')],
                        usage=dict(prompt_tokens=49999 if len(sent)==1 else 50000))
        with request_owner(self.session,'executor'),patch.object(self.provider,'_once',side_effect=once),patch('loop.context_inspection.capture'):
            self.provider.chat(messages,[])
            self.provider.chat(messages,[])
            self.assertFalse((self.fixture.root/'context-checkpoints').exists())
            self.provider.chat(messages,[])
        self.assertEqual(sent[0],sent[1])
        self.assertLess(len(json.dumps(sent[2])),len(json.dumps(sent[1])))

    def test_output_reservation_rejection_reduces_only_output_not_context(self):
        self.provider.max_tokens=32768
        messages=[Msg.load(message) for message in self.fixture.body()['messages']];sent=[]
        def once(request,should_stop=None):
            body=json.loads(request.data);sent.append(body)
            if len(sent)==1:
                payload=dict(error=dict(code='context_length_exceeded',context_window=50000,input_tokens=45000))
                raise urllib.error.HTTPError(request.full_url,400,'bad request',{},io.BytesIO(json.dumps(payload).encode()))
            return dict(choices=[dict(message=dict(content='Output ceiling adjusted'),finish_reason='stop')],usage={})
        with request_owner(self.session,'executor'),patch.object(self.provider,'_once',side_effect=once),patch('loop.context_inspection.capture'):
            self.provider.chat(messages,[])
        self.assertEqual(sent[0]['messages'],sent[1]['messages'])
        self.assertEqual(sent[1]['max_tokens'],5000)
        self.assertFalse((self.fixture.root/'context-checkpoints').exists())

    def test_unrelated_bad_request_never_compacts_or_retries(self):
        messages=[Msg.load(message) for message in self.fixture.body()['messages']]
        payload=dict(error=dict(code='invalid_request_error',message='Unsupported tool schema'))
        failure=urllib.error.HTTPError(self.provider.base_url,400,'bad request',{},io.BytesIO(json.dumps(payload).encode()))
        with request_owner(self.session,'executor'),patch.object(self.provider,'_once',side_effect=failure) as send,patch('loop.context_inspection.capture'):
            with self.assertRaises(Exception):self.provider.chat(messages,[])
        self.assertEqual(send.call_count,1)
        self.assertFalse((self.fixture.root/'context-checkpoints').exists())

    def test_user_and_real_api_limits_are_independent_including_unknown_models(self):
        self.session.context_user_limit=307200
        C.bind_capacity(self.session,self.provider,1048576)
        self.assertEqual(C.capacity_for(self.session,self.provider),307200)
        C.bind_capacity(self.session,self.provider,128000)
        self.assertEqual(C.capacity_for(self.session,self.provider),128000)
        C.bind_capacity(self.session,self.provider,0)
        self.assertEqual(C.capacity_for(self.session,self.provider),307200)

    def test_usage_cannot_cross_roles_models_or_rewritten_prefixes(self):
        body=self.fixture.body()
        with request_owner(self.session,'executor'):
            C.record_usage(self.provider,body,dict(prompt_tokens=50000))
            self.assertEqual(C.observed_input(self.provider,body)['tokens'],50000)
            rewritten=json.loads(json.dumps(body));rewritten['messages'][0]['content']='new permissions'
            self.assertIsNone(C.observed_input(self.provider,rewritten))
            self.provider.model='different-model'
            self.assertIsNone(C.observed_input(self.provider,body))
            self.provider.model='fixture'
        with request_owner(self.session,'reviewer'):
            self.assertIsNone(C.observed_input(self.provider,body))

    def test_explicit_compaction_disable_keeps_the_original_even_with_counted_pressure(self):
        body=self.fixture.body();self.session.context_compaction_enabled=False
        with request_owner(self.session,'executor'):
            C.record_usage(self.provider,body,dict(prompt_tokens=60000))
            self.assertIs(C.prepare(self.provider,body),body)
        self.assertFalse((self.fixture.root/'context-checkpoints').exists())

    def test_streaming_context_error_retries_but_partial_output_does_not(self):
        messages=[Msg.load(message) for message in self.fixture.body()['messages']]
        error=dict(error=dict(code='context_length_exceeded',context_window=50000,input_tokens=51000))
        for partial in (False,True):
            with self.subTest(partial=partial):
                sent=[]
                def lines(request,should_stop=None):
                    sent.append(json.loads(request.data))
                    if len(sent)==1:
                        if partial:yield ('data: '+json.dumps(dict(choices=[dict(delta=dict(content='already visible'))]))).encode()
                        yield ('data: '+json.dumps(error)).encode()
                    else:
                        yield ('data: '+json.dumps(dict(choices=[dict(delta=dict(content='recovered'),finish_reason='stop')],usage=dict(prompt_tokens=10000)))).encode()
                        yield b'data: [DONE]'
                with request_owner(self.session,'executor'),patch.object(self.provider,'_iter_lines',side_effect=lines),patch('loop.context_inspection.capture'):
                    if partial:
                        with self.assertRaises(ProviderError):self.provider.chat_stream(messages,[])
                        self.assertEqual(len(sent),1)
                    else:
                        self.assertEqual(self.provider.chat_stream(messages,[]).text,'recovered')
                        self.assertEqual(len(sent),2)
                        self.assertLess(len(json.dumps(sent[1])),len(json.dumps(sent[0])))


if __name__=='__main__':unittest.main()
