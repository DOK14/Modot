"""Observability at the real HTTP/Provider and persisted event boundaries."""
import gzip
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError
from unittest.mock import patch

from loop.context_inspection import request_owner
from loop.provider import OpenAICompatProvider, Msg, ProviderError, Interrupted
from loop.session import Session


class ObservationBoundary(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name);self.wire=[];self.responses=[]
        outer=self
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                outer.wire.append(request)
                response=outer.responses.pop(0)
                code,body=response(request) if callable(response) else response
                self.send_response(code);self.send_header('Content-Type','text/event-stream')
                self.send_header('Content-Length',str(len(body)));self.end_headers()
                try:self.wfile.write(body)
                except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError):pass
            def log_message(self,*args):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        worker=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01},daemon=True);worker.start()
        self.addCleanup(lambda:(server.shutdown(),server.server_close(),worker.join()))
        self.provider=OpenAICompatProvider(base_url='http://127.0.0.1:'+str(server.server_port)+'/v1',
            api_key='fixture-private-value-not-for-storage',model='fixture')
        self.provider.max_tokens=1024;self.provider.retries=0

    def session(self,name='owner'):
        session=Session(self.root/name);session.run_id='a'*32;session.request_context_limit=131072
        return session

    def packets(self,*objects):
        return (''.join('data: '+json.dumps(obj)+'\n\n'for obj in objects)+'data: [DONE]\n\n').encode()

    def records(self,session):
        return [json.loads(p.read_text(encoding='utf8'))for p in (session.dir/'model-responses').glob('*.json')if not p.name.startswith('quota-')]

    def test_sent_event_follows_body_write_and_precedes_response_headers(self):
        session = self.session()
        sent = threading.Event()
        markers = []

        def note(row):
            if row['act'] == 'model_request_sent':
                markers.append(row)
                sent.set()

        session.on_event = note
        observed_before_headers = []

        def respond(request):
            observed_before_headers.append(sent.wait(3))
            return 200, self.packets(dict(choices=[dict(delta=dict(content='done'), finish_reason='stop')]))

        self.responses = [respond]
        with request_owner(session, 'executor'):
            self.assertEqual(self.provider.chat_stream([Msg('user', 'Say done.')], []).text, 'done')
        self.assertEqual(observed_before_headers, [True])
        self.assertEqual(len(markers), 1)
        self.assertEqual(markers[0]['modelName'], self.wire[0]['model'])
        self.assertEqual(markers[0]['snapshot_id'], self.records(session)[0]['snapshot_id'])
        self.assertEqual(markers[0]['run_id'], session.run_id)

    def test_prepared_request_to_refused_connection_has_no_sent_event(self):
        from loop.model_observation import begin

        session = self.session()
        # Hold a port without listening so it cannot be taken by another service.
        with socket.socket() as port, request_owner(session, 'executor'):
            port.bind(('127.0.0.1', 0))
            self.provider.base_url = f'http://127.0.0.1:{port.getsockname()[1]}/v1'
            request = self.provider._request(self.provider._body([Msg('user', 'Say done.')], []))
            begin(request, self.provider, None, 'sse')
            with self.assertRaises(URLError):
                self.provider._opener.open(request, timeout=2)
        events = [json.loads(line)['act'] for line in session.events_path.read_text(encoding='utf8').splitlines()]
        self.assertIn('context_request', events)
        self.assertNotIn('model_request_sent', events)

    def test_received_fields_reply_and_event_links_leave_the_wire_and_reply_unchanged(self):
        packet=dict(id='upstream-one',end_turn=False,choices=[dict(index=0,delta=dict(content='Next I will inspect the interface.',
            phase='commentary'),finish_reason='stop')])
        body=self.packets(packet);self.responses=[(200,body),(200,body)]
        replies=[]
        for enabled in ['0','1']:
            session=self.session('capture-'+enabled)
            with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_LOG=enabled),request_owner(session,'executor'):
                reply=self.provider.chat_stream([Msg('user','Read the interface; preserve HUMAN_NOTE.')],[])
            replies.append(reply)
            session.emit('llm',turn=1,model='fixture')
            session.emit('say',role='executor',turn=1,text=reply.text,roleSummary=True)
            session.emit('end',status='success',turns=1,why='')
            records=self.records(session)
            self.assertEqual(len(records),1,'each physical attempt needs a response observation')
            record=records[0]
            self.assertEqual(record['state'],'parsed')
            self.assertEqual(record['reply']['toolCallCount'],0)
            self.assertEqual(record['signals']['end_turn']['values'][0]['value'],False)
            self.assertTrue(record['signals']['end_turn']['present'])
            self.assertFalse(record['signals']['stop_reason']['present'])
            self.assertIn('text_reply',[r.get('branch')for r in record['links']])
            self.assertIn('run_end',[r.get('branch')for r in record['links']])
            if enabled=='1':
                raw=json.loads(gzip.decompress((session.dir/record['bodyRef']).read_bytes()))
                self.assertEqual(raw['frames'][0]['end_turn'],False)
                self.assertEqual(raw['frames'][0]['choices'][0]['delta']['phase'],'commentary')
                self.assertEqual(raw['reply']['text'],reply.text)
        self.assertEqual(self.wire[0],self.wire[1])
        self.assertEqual(replies[0].text,replies[1].text)
        self.assertEqual(replies[0].tool_calls,replies[1].tool_calls)
        self.assertEqual(len(self.wire),2,'observing end_turn=false must not send another request')

    def test_cross_packet_credentials_are_masked_without_copying_private_reasoning(self):
        key=self.provider.api_key;secret_thought='PRIVATE_THOUGHT_NOT_FOR_ANOTHER_ARCHIVE'
        frames=[dict(id='response-tools',choices=[dict(index=0,delta=dict(
            content=key[:14],reasoning_content=secret_thought,
            tool_calls=[dict(index=1,id='second',type='function',function=dict(name='read_project_file',arguments='{"password":')),
                        dict(index=0,id='first',type='function',function=dict(name='unknown_tool',arguments='{"x":'))]),finish_reason=None)]),
            dict(choices=[dict(index=0,delta=dict(content=key[14:],
                tool_calls=[dict(index=0,function=dict(arguments='1}')),
                            dict(index=1,function=dict(arguments='"tiny"}'))]),finish_reason='tool_calls')])]
        self.responses=[(200,self.packets(*frames))];session=self.session()
        with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_LOG='1'),request_owner(session,'executor'):
            reply=self.provider.chat_stream([Msg('user','Return two calls.')],[])
        self.assertEqual(reply.text,key,'redaction must not mutate the actual Reply')
        self.assertEqual([c['id']for c in reply.tool_calls],['first','second'])
        self.assertEqual(reply.tool_calls[1]['args'],{'password':'tiny'})
        record=self.records(session)[0]
        body=gzip.decompress((session.dir/record['bodyRef']).read_bytes()).decode()
        text=body+json.dumps(record)
        for private in [key,key[:14],key[14:],secret_thought,'tiny']:
            self.assertNotIn(private,text)
        self.assertEqual(record['reply']['reasoning']['chars'],len(secret_thought))
        raw=json.loads(body)
        self.assertEqual(raw['frames'][0]['choices'][0]['delta']['tool_calls'][0]['index'],1)
        self.assertEqual(raw['frames'][1]['choices'][0]['finish_reason'],'tool_calls')

    def test_nonstream_retry_has_distinct_attempts_and_preserves_null_signals(self):
        self.provider.retries=1
        value=dict(id='json-response',end_turn=None,choices=[dict(index=0,
            message=dict(role='assistant',content='done',phase='final'),finish_reason='stop')])
        self.responses=[(200,b'{invalid json'),(200,json.dumps(value).encode())];session=self.session()
        with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_LOG='1'),request_owner(session,'executor'):
            reply=self.provider.chat([Msg('user','Return once.')],[])
        records=sorted(self.records(session),key=lambda r:r['at'])
        self.assertEqual(reply.text,'done');self.assertEqual(len(records),2)
        self.assertEqual(len({r['snapshot_id']for r in records}),2)
        self.assertEqual(len({r['requestVersion']for r in records}),1)
        self.assertEqual(len({r['recoveryRequestId']for r in records}),1)
        self.assertEqual([r['attempt']for r in records],[1,2])
        self.assertEqual(records[0]['state'],'error')
        self.assertEqual(records[0]['malformedFrames'],1)
        self.assertEqual(records[0]['signalCoverage'],'incomplete')
        self.assertTrue(records[1]['signals']['end_turn']['present'])
        self.assertIsNone(records[1]['signals']['end_turn']['values'][0]['value'])
        self.assertEqual(records[1]['upstreamIds'][0]['value'],'json-response')
        self.assertEqual(self.wire[0],self.wire[1])

    def test_worker_action_and_late_async_receipt_keep_their_original_response(self):
        def call(name,ident):
            return dict(index=0,id=ident,function=dict(name=name,arguments='{}'))
        self.responses=[(200,self.packets(dict(choices=[dict(delta=dict(tool_calls=[call('run_project_check','c1')]),finish_reason='tool_calls')]))),
            (200,self.packets(dict(choices=[dict(delta=dict(tool_calls=[call('ask_human','c2')]),finish_reason='tool_calls')])))]
        session=self.session()
        with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_LOG='1'),request_owner(session,'executor'):
            self.provider.chat_stream([Msg('user','check')],[])
            session.emit('say',role='executor',turn=1,toolPrelude=True,text='Check.')
            thread=threading.Thread(target=lambda:session.emit('action',turn=1,role='executor',action_id='A1',tool='run_project_check',state='running'))
            thread.start();thread.join()
            session.emit('tool',call_id='c1',action_id='A1',tool='run_project_check',backgroundPending=True)
            self.provider.chat_stream([Msg('user','ask')],[])
            session.emit('say',role='executor',turn=2,toolPrelude=True,text='Question.')
            thread=threading.Thread(target=lambda:session.emit('action',role='executor',action_id='A1',tool='run_project_check',state='completed',operation_id='OP1'))
            thread.start();thread.join()
            session.emit('ask_human',question='Which one?')
            session.emit('end',status='needs_human',turns=2)
        records=sorted(self.records(session),key=lambda r:r['at']);first,second=records
        self.assertTrue(any(r.get('act')=='action' and r.get('state')=='running' for r in first['links']))
        self.assertTrue(any(r.get('action_id')=='A1' and r.get('state')=='completed' for r in first['links']))
        self.assertFalse(any(r.get('action_id')=='A1' for r in second['links']))
        self.assertIn('human_question',[r.get('branch') for r in second['links']])
        self.assertEqual(first['actionCalls']['A1'],['c1'])
        self.assertTrue(any(r.get('operation_id')=='OP1' for r in first['links']))

    def test_quotas_and_unwritable_sidecar_do_not_change_responses(self):
        text='public output '*400
        packet=self.packets(dict(choices=[dict(delta=dict(content=text),finish_reason='stop')]))
        self.responses=[(200,packet)]*4
        with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_LOG='1',HARNESS_MODEL_RESPONSE_MAX_BYTES='2048'):
            session=self.session('response-quota')
            with request_owner(session,'executor'):
                self.assertEqual(self.provider.chat_stream([Msg('user','same')],[]).text,text)
            row=self.records(session)[0]
            self.assertEqual(row['bodyCapture'],'response_quota');self.assertFalse(row['complete'])
            self.assertNotIn('bodyRef',row);self.assertEqual(row['signalCoverage'],'complete')
        session=self.session('run-quota')
        with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_LOG='1'),request_owner(session,'executor'):
            self.provider.chat_stream([Msg('user','same')],[])
            count=self.records(session)[0]['bodyBytes']
            with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_RUN_BYTES=str(count)):
                self.provider.chat_stream([Msg('user','same')],[])
        records=sorted(self.records(session),key=lambda r:r['at'])
        self.assertEqual([r['bodyCapture']for r in records],['stored','run_quota'])
        session=self.session('unwritable');(session.dir/'model-responses').write_text('collision',encoding='utf8')
        with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_LOG='1'),request_owner(session,'executor'):
            self.assertEqual(self.provider.chat_stream([Msg('user','same')],[]).text,text)
        self.assertEqual(len(self.wire),4)
        self.assertTrue(all(body==self.wire[0]for body in self.wire))

    def test_rejected_tool_arguments_remain_a_parse_failure_not_zero_calls(self):
        packet=self.packets(dict(choices=[dict(delta=dict(tool_calls=[dict(index=0,id='bad',
            function=dict(name='read_project_resource',arguments='{"path":'))]),finish_reason='tool_calls')]))
        self.responses=[(200,packet)];session=self.session()
        with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_LOG='1'),request_owner(session,'executor'):
            with self.assertRaises(ProviderError):self.provider.chat_stream([Msg('user','bad')],[])
        record=self.records(session)[0]
        self.assertEqual(record['state'],'error');self.assertFalse(record['complete'])
        self.assertEqual(record['reply']['toolCallCount'],1)
        self.assertFalse(record['replyReturned'])
        self.assertEqual(record['error']['kind'],'incomplete_stream')
        raw=json.loads(gzip.decompress((session.dir/record['bodyRef']).read_bytes()))
        self.assertEqual(raw['frames'][0]['choices'][0]['delta']['tool_calls'][0]['function']['arguments'],'{"path":')

    def test_concurrent_roles_and_summary_requests_do_not_share_a_last_response(self):
        from concurrent.futures import ThreadPoolExecutor
        session=self.session();barrier=threading.Barrier(3)
        def response(body):
            name=body['messages'][-1]['content']
            return 200,self.packets(dict(id='upstream-'+name,choices=[dict(delta=dict(content=name),finish_reason='stop')]))
        self.responses=[response]*3
        def run(role):
            barrier.wait()
            with request_owner(session,role):
                reply=self.provider.chat_stream([Msg('user',role)],[])
                session.emit('say',role=role,turn=1,text=reply.text,roleSummary=True)
                session.emit('role_attempt_end',role=role,status='success')
                return reply.text
        with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_LOG='1'),ThreadPoolExecutor(max_workers=3) as workers:
            self.assertEqual(set(workers.map(run,['executor','planner','reviewer'])),{'executor','planner','reviewer'})
        records=self.records(session);self.assertEqual(len(records),3)
        self.assertEqual(len({r['snapshot_id']for r in records}),3)
        for r in records:
            self.assertEqual(r['upstreamIds'][0]['value'],'upstream-'+r['role'])
            raw=json.loads(gzip.decompress((session.dir/r['bodyRef']).read_bytes()))
            self.assertEqual(raw['reply']['text'],r['role'])
            self.assertEqual(len([link for link in r['links']if link.get('branch')=='run_end']),1)
        # Summary uses the same owner but is an independent physical request.
        session.context_summary_active=True
        self.responses=[(200,json.dumps(dict(choices=[dict(message=dict(content='summary'),finish_reason='stop')])).encode())]
        with request_owner(session,'executor'):self.provider.chat([Msg('user','summarize history')],[])
        session.context_summary_active=False
        records=self.records(session);self.assertEqual(len(records),4)
        self.assertEqual(len([r for r in records if r['purpose']=='context-summary']),1)

    def test_user_cancellation_and_empty_response_are_not_final_answers(self):
        reached=threading.Event()
        def delayed(body):
            reached.set();time.sleep(.3)
            return 200,self.packets(dict(choices=[dict(delta=dict(content='late'),finish_reason='stop')]))
        self.responses=[delayed];session=self.session('cancelled')
        with request_owner(session,'executor'):
            with self.assertRaises(Interrupted):
                self.provider.chat_stream([Msg('user','cancel')],[],should_stop=reached.is_set)
        row=self.records(session)[0]
        self.assertEqual(row['error']['type'],'Interrupted');self.assertFalse(row['replyReturned'])
        self.assertEqual(row['signalCoverage'],'incomplete');self.assertEqual(row['state'],'error')
        self.responses=[(200,self.packets(dict(choices=[dict(delta={},finish_reason='stop')])))]
        session=self.session('empty')
        with request_owner(session,'executor'):
            with self.assertRaises(ProviderError):self.provider.chat_stream([Msg('user','empty')],[])
        row=self.records(session)[0]
        self.assertEqual(row['error']['kind'],'empty_response')
        self.assertFalse(row['replyReturned']);self.assertEqual(row['reply']['toolCallCount'],0)

    def test_unknown_extensions_and_auth_failure_do_not_archive_private_payloads(self):
        private='PRIVATE_EXTENSION_NOT_FOR_STORAGE'
        value=dict(choices=[dict(message=dict(content='done',vendor_private_payload=private),finish_reason='stop')])
        self.responses=[(200,json.dumps(value).encode()),(401,json.dumps({'error':{'message':self.provider.api_key}}).encode())]
        session=self.session()
        with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_LOG='1'),request_owner(session,'executor'):
            self.provider.chat([Msg('user','read')],[])
            with self.assertRaises(ProviderError):self.provider.chat([Msg('user','unauthorized')],[])
        records=sorted(self.records(session),key=lambda r:r['at'])
        raw=json.loads(gzip.decompress((session.dir/records[0]['bodyRef']).read_bytes()))
        self.assertEqual(raw['frames'][0]['choices'][0]['message']['vendor_private_payload'],{'omitted':'unknown_field','type':'str'})
        self.assertNotIn(private,json.dumps(raw))
        self.assertEqual(records[1]['error']['httpStatus'],401)
        self.assertEqual(records[1]['frames'],0);self.assertEqual(records[1]['signalCoverage'],'incomplete')
        for r in records:self.assertNotIn(self.provider.api_key,json.dumps(r))

    def test_nested_summary_does_not_steal_the_outer_reply_branch(self):
        self.responses=[(200,self.packets(dict(choices=[dict(delta=dict(content='outer answer'),finish_reason='stop')]))),
            (200,json.dumps(dict(choices=[dict(message=dict(content='inner summary'),finish_reason='stop')])).encode())]
        session=self.session();nested=[]
        def delta(kind,text):
            if kind=='text' and not nested:
                nested.append(True);session.context_summary_active=True
                try:self.provider.chat([Msg('user','summarize')],[])
                finally:session.context_summary_active=False
        with request_owner(session,'executor'):
            self.provider.chat_stream([Msg('user','outer')],[],on_delta=delta)
            session.emit('say',role='executor',turn=1,text='outer answer',roleSummary=True)
            session.emit('end',status='success')
        records=self.records(session)
        outer=next(r for r in records if r['purpose']=='dialogue')
        inner=next(r for r in records if r['purpose']=='context-summary')
        self.assertIn('text_reply',[r.get('branch')for r in outer['links']])
        self.assertNotIn('text_reply',[r.get('branch')for r in inner['links']])

    def test_metadata_ceiling_and_archive_write_failure_are_explicit_and_fail_open(self):
        frames=[dict(phase='phase-'+str(i)+'x'*240,status='status-'+str(i)+'x'*240,
                     stop_reason='reason-'+str(i)+'x'*240,
                     choices=[dict(delta=dict(content='.'),finish_reason=None)]) for i in range(128)]
        frames.append(dict(choices=[dict(delta=dict(content='done'),finish_reason='stop')]))
        self.responses=[(200,self.packets(*frames))];session=self.session('metadata-limit')
        with request_owner(session,'executor'):
            self.assertEqual(self.provider.chat_stream([Msg('user','many signals')],[]).text,'.'*128+'done')
        row=self.records(session)[0];self.assertTrue(row['metadataClipped'])
        self.assertEqual(row['signalCoverage'],'incomplete');self.assertFalse(row['complete'])
        self.assertLessEqual((session.dir/'model-responses'/(row['snapshot_id']+'.json')).stat().st_size,64*1024)
        session=self.session('archive-failure')
        def fail_archive(body):
            marker=next((session.dir/'model-responses').glob('a*.json'))
            marker.with_suffix('.json.gz').mkdir()
            return 200,self.packets(dict(choices=[dict(delta=dict(content='unchanged'),finish_reason='stop')]))
        self.responses=[fail_archive]
        with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_LOG='1'),request_owner(session,'executor'):
            self.assertEqual(self.provider.chat_stream([Msg('user','IO failure')],[]).text,'unchanged')
        row=self.records(session)[0]
        self.assertIn('observationError',row);self.assertFalse(row['complete'])
        self.assertEqual(row['bodyCoverage'],'unavailable');self.assertTrue(row['replyReturned'])

    def test_missing_and_duplicate_call_ids_are_observed_without_repairing_them(self):
        packet=dict(choices=[dict(delta=dict(tool_calls=[
            dict(index=0,function=dict(name='read_project_resource',arguments='{}')),
            dict(index=1,id='duplicate',function=dict(name='unknown_tool',arguments='{}')),
            dict(index=2,id='duplicate',function=dict(name='ask_human',arguments='{}'))]),finish_reason='tool_calls')])
        self.responses=[(200,self.packets(packet))];session=self.session()
        with request_owner(session,'executor'):
            reply=self.provider.chat_stream([Msg('user','IDs')],[])
        row=self.records(session)[0]
        self.assertEqual([c['id']for c in reply.tool_calls],['call_0','duplicate','duplicate'])
        self.assertFalse(row['sourceCalls'][0]['idPresent'])
        self.assertEqual(row['reply']['toolCalls'][0]['id'],'call_0')
        self.assertEqual(row['reply']['duplicateCallIds'],['duplicate'])

    def test_unhandled_adapter_exception_is_recorded_and_raised_unchanged(self):
        malformed={'choices':['not-a-choice-object']}
        self.responses=[(200,self.packets(malformed)),(200,json.dumps(malformed).encode())]
        for mode in ('sse','json'):
            session=self.session(mode)
            with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_LOG='1'),request_owner(session,'executor'):
                with self.assertRaises(AttributeError):
                    if mode=='sse':self.provider.chat_stream([Msg('user','bad structure')],[])
                    else:self.provider.chat([Msg('user','bad structure')],[])
            record=self.records(session)[0]
            self.assertEqual(record['state'],'error');self.assertEqual(record['error']['type'],'AttributeError')
            self.assertFalse(record['replyReturned']);self.assertFalse(record['complete'])
        self.assertEqual(len(self.wire),2,'observation cannot turn an adapter exception into a retry')

    def test_recovery_events_use_request_and_attempt_identity_not_the_latest_reply(self):
        self.responses=[(200,self.packets(dict(choices=[dict(delta=dict(content='done'),finish_reason='stop')])))]
        session=self.session()
        with request_owner(session,'executor'):
            self.provider.chat_stream([Msg('user','done')],[])
            record=self.records(session)[0]
            unrelated=session.emit('provider_recovery',role='executor',requestId='another-request',attempt=1,state='cancelled')
            not_sent=session.emit('provider_recovery',role='executor',requestId=record['recoveryRequestId'],attempt=2,state='cancelled')
            matched=session.emit('provider_recovery',role='executor',requestId=record['recoveryRequestId'],attempt=1,state='observed')
            session.emit('end',status='success')
        seqs={r['seq']for r in self.records(session)[0]['links']}
        self.assertNotIn(unrelated['seq'],seqs);self.assertNotIn(not_sent['seq'],seqs)
        self.assertIn(matched['seq'],seqs)

    def test_structured_private_reasoning_cannot_impersonate_our_redaction_marker(self):
        private='STRUCTURED_PRIVATE_REASONING_NOT_FOR_STORAGE'
        reasoning={'privateReasoning':True,'present':True,'chars':12,'text':private}
        value=dict(choices=[dict(message=dict(content='done',reasoning_content=reasoning),finish_reason='stop')])
        self.responses=[(200,json.dumps(value).encode())];session=self.session()
        with patch.dict(os.environ,HARNESS_MODEL_RESPONSE_LOG='1'),request_owner(session,'executor'):
            reply=self.provider.chat([Msg('user','private extension')],[])
        self.assertEqual(reply.reasoning,reasoning,'observation must not repair the upstream payload')
        row=self.records(session)[0]
        raw=gzip.decompress((session.dir/row['bodyRef']).read_bytes()).decode()
        self.assertNotIn(private,raw+json.dumps(row))

    def test_observation_records_stage_transport_progress_and_sent_identity(self):
        frames = (
            b": keep-alive\n\n"
            + b"data: " + json.dumps({"choices": [{"delta": {}}]}).encode() + b"\n\n"
            + b"data: " + json.dumps({"choices": [{"delta": {"content": "有效回复"}, "finish_reason": "stop"}]}).encode() + b"\n\n"
            + b"data: [DONE]\n\n"
        )
        self.responses = [(200, frames)]
        session = self.session("stage-progress")
        with request_owner(session, "executor"):
            reply = self.provider.chat_stream([Msg("user", "检查阶段记录")], [])
        self.assertEqual(reply.text, "有效回复")
        row = self.records(session)[0]
        self.assertEqual(row["stage"], "streaming")
        self.assertIsNotNone(row["sentAt"])
        self.assertIsNotNone(row["firstProgressAt"])
        self.assertIsNotNone(row["lastTransportAt"])
        self.assertIsNotNone(row["lastProgressAt"])
        self.assertGreaterEqual(row["heartbeatLines"], 2)
        self.assertGreaterEqual(row["progressEvents"], 1)
        events = [json.loads(line) for line in session.events_path.read_text(encoding="utf-8").splitlines()]
        sent = [e for e in events if e.get("act") == "model_request_sent"]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].get("requestId"), row["recoveryRequestId"])
        self.assertEqual(sent[0].get("attempt"), 1)


if __name__=='__main__':unittest.main(verbosity=2)
