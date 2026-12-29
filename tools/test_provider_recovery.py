"""Actual HTTP failure injection through the production response boundary."""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote
from unittest.mock import patch
from loop.context_inspection import request_owner
from loop.provider import OpenAICompatProvider, Msg, ProviderError, Interrupted, FallbackProvider
from loop.session import Session

OK = b'data: {"choices":[{"delta":{"content":"recovered"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'


class RecoveryTests(unittest.TestCase):
    def fixture(self, responses, retries=1):
        observed=[]
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                observed.append(self.rfile.read(int(self.headers.get('Content-Length',0))))
                code, body = responses[min(len(observed)-1,len(responses)-1)]
                if code is None:
                    self.close_connection = True
                    return
                self.send_response(code)
                self.send_header('Content-Type','text/event-stream')
                if callable(body):
                    self.end_headers()
                    body(self)
                    return
                self.send_header('Content-Length',str(len(body)))
                self.end_headers(); self.wfile.write(body)
            def log_message(self,*args): pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        t=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01},daemon=True);t.start()
        self.addCleanup(lambda: (server.shutdown(),server.server_close(),t.join()))
        pv=object.__new__(OpenAICompatProvider)
        pv.base_url='http://127.0.0.1:%d'%server.server_port
        pv.model='fixture'
        pv.api_key='fixture'
        pv._opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        pv.timeout=2;pv.retries=retries;pv.recovery_seconds=2;pv.proxy='offline'
        pv._body=lambda *a,**kw: dict(messages=[dict(role='user',content='fixture')])
        pv._request=lambda body: urllib.request.Request('http://127.0.0.1:%d/'%server.server_port,data=json.dumps(body).encode())
        cm=patch('loop.context_manager.prepare',side_effect=lambda p,b,s:b);cm.start();self.addCleanup(cm.stop)
        delay=patch('loop.provider.backoff',return_value=.01);delay.start();self.addCleanup(delay.stop)
        return pv,observed

    def test_empty_embedded_error_truncation_and_503_recover(self):
        for first in ((200,b''),(200,b'data: {"error":{"type":"server_error"}}\n\n'),
                      (200,b'data: {"choices":['),(503,b'busy')):
            with self.subTest(first=first):
                pv,seen=self.fixture([first,(200,OK)])
                self.assertEqual(pv.chat_stream([Msg('user','fixture')],[]).text,'recovered')
                self.assertEqual(len(seen),2); self.assertEqual(seen[0],seen[1])

    def test_sse_request_deadline_closes_heartbeat_stream_without_replaying(self):
        disconnected = threading.Event()

        def unfinished(response):
            response.wfile.write(b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n')
            until = time.monotonic() + 1.25
            while time.monotonic() < until:
                try:
                    response.wfile.write(b": keep-alive\n\n")
                except OSError:
                    disconnected.set()
                    return
                time.sleep(.02)

        provider, seen = self.fixture([(200, unfinished), (200, OK)])
        with self.assertRaises(ProviderError) as caught:
            provider.chat_stream([Msg("user", "fixture")], [], request_timeout=.3)
        self.assertEqual(caught.exception.kind, "request_deadline")
        self.assertEqual(len(seen), 1)
        self.assertTrue(disconnected.wait(.5))
        self.assertEqual(provider.chat_stream([], []).text, "recovered")

    def test_partial_tool_not_returned_and_text_is_reset(self):
        body=b'data: {"choices":[{"delta":{"content":"partial","tool_calls":[{"index":0,"function":{"name":"write_file","arguments":"{bad"}}]}}]}\n\n'
        pv,seen=self.fixture([(200,body),(200,OK)])
        deltas=[]
        result=pv.chat_stream([],[],on_delta=lambda k,t:deltas.append((k,t)))
        self.assertEqual(result.tool_calls,[]); self.assertEqual(result.text,'recovered')
        self.assertIn(('interrupted',''),deltas);self.assertEqual(len(seen),2)

    def test_auth_no_retry_and_exhaustion_is_distinct(self):
        pv,seen=self.fixture([(401,b'invalid')])
        with self.assertRaises(ProviderError) as err: pv.chat_stream([],[])
        self.assertEqual(err.exception.kind,'auth');self.assertEqual(len(seen),1)
        pv,seen=self.fixture([(200,b'')])
        with self.assertRaises(ProviderError) as err: pv.chat_stream([],[])
        self.assertEqual(err.exception.kind,'recovery_exhausted');self.assertEqual(len(seen),2)

    def test_upstream_error_masks_the_sent_key_before_writing_recovery_receipts(self):
        from loop.context_inspection import request_owner
        from loop.session import Session

        key = "fixture%8/opaque+account"
        encoded_key = quote(key, safe="")
        header_token = "fixture-other-opaque-token"
        structured = json.dumps({"error": {
            "status": "RESOURCE_EXHAUSTED",
            "message": f"Quota denied for supplied key {key}. Retry later.",
        }}).encode()
        plaintext = f"Quota denied for {encoded_key}. Authorization: Bearer {header_token}; retry later.".encode()
        authorizations = []

        def reply(body):
            def send(handler):
                authorizations.append(handler.headers.get("Authorization") == "Bearer " + key)
                handler.wfile.write(body)
            return send

        for method in ("chat", "chat_stream"):
            with self.subTest(method=method):
                authorizations.clear()
                provider, seen = self.fixture([(429, reply(structured)), (429, reply(plaintext))])
                provider.api_key = key
                del provider._request  # Use the real request builder and Authorization header.
                with tempfile.TemporaryDirectory() as directory:
                    session = Session(directory)
                    with (request_owner(session, "executor"), patch("loop.context_inspection.capture", return_value=None),
                          self.assertRaises(ProviderError) as caught):
                        getattr(provider, method)([Msg("user", "fixture")], [])
                    events_text = session.events_path.read_text(encoding="utf8")
                self.assertEqual(len(seen), 2)
                self.assertEqual(authorizations, [True, True])
                self.assertEqual(caught.exception.kind, "recovery_exhausted")
                self.assertEqual(caught.exception.__cause__.status, 429)
                rows = [json.loads(line) for line in events_text.splitlines()]
                events = [row for row in rows if row["act"] == "provider_recovery"]
                self.assertEqual([(row["state"], row["httpStatus"]) for row in events],
                                 [("waiting", 429), ("exhausted", 429)])
                self.assertIn("RESOURCE_EXHAUSTED: Quota denied", events[0]["detail"])
                self.assertIn("Quota denied", events[1]["detail"])
                self.assertIn("retry later", str(caught.exception))
                output = events_text + str(caught.exception) + str(caught.exception.__cause__)
                for secret in (key, encoded_key, header_token):
                    self.assertNotIn(secret, output)

    def test_stop_during_backoff_starts_no_new_request(self):
        pv,seen=self.fixture([(503,b'busy'),(200,OK)])
        with self.assertRaises(Interrupted): pv.chat_stream([],[],should_stop=lambda: bool(seen))
        self.assertEqual(len(seen),1)

    def test_owned_dialogue_reconnects_after_original_attempt_budget(self):
        from loop.context_inspection import request_owner
        from loop.session import Session

        pv, seen = self.fixture([(None, b'')] * 4 + [(200, OK)], retries=2)
        pv.wait_for_network = True
        with tempfile.TemporaryDirectory() as directory:
            session = Session(directory)
            with request_owner(session, 'executor'):
                reply = pv.chat_stream([Msg('user', 'keep this request')], [], should_stop=lambda: False)
            rows = [json.loads(line) for line in session.events_path.read_text(encoding='utf8').splitlines()]
        self.assertEqual(reply.text, 'recovered')
        self.assertEqual(reply.recovered_transport['retries'], 4)
        self.assertEqual(len(seen), 5)
        self.assertEqual(len(set(seen)), 1)
        self.assertEqual([row['state'] for row in rows if row['act'] == 'provider_recovery'],
                         ['waiting'] * 4 + ['recovered'])

    def test_offline_backoff_yields_to_user_followup(self):
        from loop.context_inspection import request_owner
        from loop.control import request_stop
        from loop.session import Session

        pv, seen = self.fixture([(None, b''), (200, OK)], retries=0)
        pv.wait_for_network = True
        with tempfile.TemporaryDirectory() as directory:
            session = Session(directory)

            def follow_up(event):
                if event.get('state') == 'waiting':
                    request_stop(session.dir, after_turn=True)

            session.on_event = follow_up
            with request_owner(session, 'executor'), self.assertRaises(Interrupted):
                pv.chat_stream([], [], should_stop=lambda: False)
        self.assertEqual(len(seen), 1)

    def test_fallback_wrapper_returns_reply_not_generator(self):
        pv,seen=self.fixture([(200,OK)])
        self.assertEqual(FallbackProvider([pv],quiet=True).chat_stream([],[]).text,'recovered')

    def test_nonstream_empty_and_bad_tool_args_recover(self):
        complete=json.dumps({'choices':[{'message':{'content':'recovered'},'finish_reason':'stop'}]}).encode()
        for broken in (b'{}',b'{broken',json.dumps({'choices':[{'message':{'tool_calls':[{'function':{'name':'edit','arguments':'{bad'}}]}}]}).encode()):
            pv,seen=self.fixture([(200,broken),(200,complete)])
            self.assertEqual(pv.chat([],[]).text,'recovered')
            self.assertEqual(len(seen),2)

    def test_recovery_deadline_and_balance_are_not_silent_empty_success(self):
        pv,seen=self.fixture([(503,b'busy')],retries=100)
        pv.recovery_seconds=.025
        with self.assertRaises(ProviderError) as error:pv.chat_stream([],[])
        self.assertEqual(error.exception.kind,'recovery_exhausted')
        self.assertLess(len(seen),10)
        pv,seen=self.fixture([(402,b'insufficient balance')])
        with self.assertRaises(ProviderError) as error:pv.chat_stream([],[])
        self.assertEqual(error.exception.kind,'balance');self.assertEqual(len(seen),1)

    def test_reasoning_only_retries_but_budget_exhaustion_does_not(self):
        for finish,kind in (('stop','empty_response'),('length','budget')):
            body=('data: '+json.dumps({'choices':[{'delta':{'reasoning_content':'thinking'},'finish_reason':finish}]})+'\n\ndata: [DONE]\n\n').encode()
            pv,seen=self.fixture([(200,body),(200,OK)])
            if kind=='empty_response':
                self.assertEqual(pv.chat_stream([],[]).text,'recovered');self.assertEqual(len(seen),2)
            else:
                with self.assertRaises(ProviderError) as error:pv.chat_stream([],[])
                self.assertEqual(error.exception.kind,kind);self.assertEqual(len(seen),1)

    def test_deepseek_thinking_history_preserves_assistant_summary_and_reasoning_fields(self):
        provider = OpenAICompatProvider(base_url='https://api.deepseek.com', api_key='fixture',
                                       model='deepseek-flash')
        provider.reasoning_effort = 'low'
        summary = '[context-update:working-summary:fixture]\nWorking summary'
        history = [Msg('user', 'User task'), Msg('assistant', 'Earlier answer', reasoning='retained'),
                   Msg('assistant', summary)]
        final = dict(choices=[dict(message=dict(content='recovered'), finish_reason='stop')])
        with patch.object(provider, '_once', return_value=final) as transport:
            self.assertEqual(provider.chat(history, []).text, 'recovered')
        from loop.context_inspection import model_request_parameters

        packet = json.loads(transport.call_args.args[0].data)
        sent = packet['messages']
        self.assertEqual(sent[-2]['reasoning_content'], 'retained')
        self.assertEqual(sent[-1], dict(role='assistant',content=summary,reasoning_content=''))
        self.assertEqual(model_request_parameters(packet), {
            "protocol": "chat_completions", "reasoningEffort": "low", "thinkingMode": "enabled",
            "maxOutputTokens": provider.max_tokens,
        })

        provider.reasoning_effort = "none"
        packet = provider._body(history, [])
        self.assertEqual(packet["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", packet)
        self.assertEqual(model_request_parameters(packet)["thinkingMode"], "disabled")

        provider.reasoning_effort = ""
        self.assertNotIn("thinkingMode", model_request_parameters(provider._body(history, [])))

    def test_parallel_tool_calls_sharing_zero_index_with_distinct_ids_do_not_corrupt(self):
        # Gemini's OpenAI-compatible SSE stream emits index=0 on every parallel tool call
        # while differentiating each call by id (and may attach extra_content thought signatures).
        frames = [
            {"choices": [{"delta": {"content": "我先查看上下文和代码。"}}]},
            {"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_a", "type": "function",
                "extra_content": {"google": {"thought_signature": "sig-a"}},
                "function": {"name": "search_conversation_history", "arguments": "{\"kind\":"}
            }]}}]},
            # Follow-up chunk for call_a without id must append to call_a, not open a new slot.
            {"choices": [{"delta": {"tool_calls": [{
                "index": 0, "function": {"arguments": "\"dialogue\"}"}
            }]}}]},
            {"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_b", "type": "function",
                "function": {"name": "read_task_requirements", "arguments": "{}"}
            }]}}]},
            {"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_c", "type": "function",
                "function": {"name": "inspect_project_work", "arguments": "{}"}
            }]}}]},
            {"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_d", "type": "function",
                "function": {"name": "read_project_resource", "arguments": "{\"resource_id\":\"r1\"}"}
            }]}, "finish_reason": "stop"}]},
        ]
        stream = b"".join(
            b"data: " + json.dumps(frame, ensure_ascii=False).encode("utf-8") + b"\n\n"
            for frame in frames
        ) + b"data: [DONE]\n\n"
        pv, seen = self.fixture([(200, stream)])
        reply = pv.chat_stream([Msg("user", "继续排查")], [])
        self.assertEqual(len(seen), 1)
        self.assertEqual(reply.text, "我先查看上下文和代码。")
        self.assertEqual([c["id"] for c in reply.tool_calls], ["call_a", "call_b", "call_c", "call_d"])
        self.assertEqual(
            [c["name"] for c in reply.tool_calls],
            ["search_conversation_history", "read_task_requirements", "inspect_project_work", "read_project_resource"],
        )
        self.assertEqual(reply.tool_calls[0]["args"], {"kind": "dialogue"})
        self.assertEqual(reply.tool_calls[0]["extra_content"], {"google": {"thought_signature": "sig-a"}})
        self.assertEqual(reply.tool_calls[3]["args"], {"resource_id": "r1"})
        self.assertTrue(all("_bad_args" not in c for c in reply.tool_calls))

    def test_same_id_repeated_across_chunks_merges_into_single_call(self):
        from loop.provider import StreamAcc

        acc = StreamAcc()
        acc.feed({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_1", "function": {"name": "read_file", "arguments": "{\"path\":"}}
        ]}}]})
        acc.feed({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_1", "function": {"arguments": "\"a.py\"}"}}
        ]}, "finish_reason": "tool_calls"}]})
        reply = acc.reply()
        self.assertEqual(len(reply.tool_calls), 1)
        self.assertEqual(reply.tool_calls[0]["id"], "call_1")
        self.assertEqual(reply.tool_calls[0]["name"], "read_file")
        self.assertEqual(reply.tool_calls[0]["args"], {"path": "a.py"})


class _ScriptedHttpServer:
    """Real local ThreadingHTTPServer sending genuine status codes, SSE frames, and keep-alives."""

    def __init__(self, script):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.script = list(script)
        self.requests = []
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length else b""
                with outer.lock:
                    idx = len(outer.requests)
                    outer.requests.append(json.loads(raw.decode("utf-8")) if raw else {})
                    step = outer.script[min(idx, len(outer.script) - 1)]
                try:
                    step(self, idx, outer.stop_event)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self):
        self.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class _FastResetTcpServer:
    """Real local TCP socket that immediately resets connections via SO_LINGER=0."""

    def __init__(self):
        import socket
        import struct

        self._struct = struct
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.sock.settimeout(0.05)
        self.port = self.sock.getsockname()[1]
        self.stop_event = threading.Event()
        self.accepts = 0
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        import socket

        while not self.stop_event.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.accepts += 1
            try:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, self._struct.pack("hh", 1, 0))
            except OSError:
                pass
            conn.close()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self):
        self.stop_event.set()
        self.sock.close()
        self.thread.join(timeout=1)


def _sse(obj):
    return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")


class ProviderWaitRecoveryHttpTests(unittest.TestCase):
    """Real local HTTP end-to-end tests for progress tracking, hanging errors, and recovery budgets."""

    def _provider(self, base_url, *, timeout=3.0, idle=0.25, recovery=0.55, retries=1,
                  first_chunk_timeout=None, error_body_timeout=0.35, model="models/gemini-4-neon",
                  api_key="fixture-secret-credential-98765"):
        pv = OpenAICompatProvider(base_url=base_url, api_key=api_key, model=model)
        pv.timeout = timeout
        pv.stream_idle_timeout = idle
        pv.first_chunk_timeout = first_chunk_timeout
        pv.error_body_timeout = error_body_timeout
        pv.recovery_seconds = recovery
        pv.retries = retries
        pv.wait_for_network = True
        pv.network_recovery_seconds = None
        return pv

    def _session(self, root: Path):
        import uuid

        s = Session(root)
        s.run_id = uuid.uuid4().hex
        s.request_context_limit = 131072
        return s

    def test_sent_then_disconnected_is_bounded_but_can_reconnect(self):
        def drop(h, idx, stop):
            h.close_connection = True

        def ok(h, idx, stop):
            h.send_response(200)
            h.end_headers()
            h.wfile.write(OK)

        for recover in (False, True):
            with self.subTest(recover=recover), tempfile.TemporaryDirectory() as td:
                srv = _ScriptedHttpServer([drop] * 4 + ([ok] if recover else []))
                self.addCleanup(srv.close)
                sess = self._session(Path(td))
                pv = self._provider(srv.base_url, retries=1, recovery=1 if recover else .35)
                with patch("loop.provider.backoff", return_value=.05), request_owner(sess, "executor"):
                    def call():
                        return pv.chat_stream([Msg("user", "go")], [], should_stop=lambda: len(srv.requests) >= 12)
                    if recover:
                        self.assertEqual(call().text, "recovered")
                        self.assertEqual(len(srv.requests), 5)
                    else:
                        with self.assertRaises(ProviderError) as result:
                            call()
                        self.assertEqual(result.exception.kind, "recovery_exhausted")
                rows = [json.loads(line) for line in sess.events_path.read_text("utf8").splitlines()]
                events = [r for r in rows if r["act"] == "provider_recovery"]
                self.assertEqual(events[-1]["state"], "recovered" if recover else "exhausted")
                self.assertEqual(events[-1]["attempt"], len(srv.requests))
                self.assertTrue(events[0]["requestSent"])
                self.assertEqual(events[0]["stage"], "awaiting_first_chunk")

    def test_request_deadline_during_hanging_http_error_finishes_observation(self):
        def hang(h, idx, stop):
            h.send_response(403)
            h.send_header("Content-Length", "512")
            h.end_headers()
            stop.wait(2)

        srv = _ScriptedHttpServer([hang])
        self.addCleanup(srv.close)
        with tempfile.TemporaryDirectory() as td:
            sess = self._session(Path(td))
            pv = self._provider(srv.base_url, error_body_timeout=1.5)
            with request_owner(sess, "executor"), self.assertRaises(ProviderError) as result:
                pv.chat_stream([Msg("user", "go")], [], request_timeout=.3)
            self.assertEqual(result.exception.kind, "request_deadline")
            self.assertEqual(len(srv.requests), 1)
            snapshot, = (sess.dir / "model-responses").glob("*.json")
            row = json.loads(snapshot.read_text("utf8"))
            self.assertEqual(row["state"], "error")
            self.assertEqual(row["error"]["httpStatus"], 403)
            self.assertEqual(row["error"]["kind"], "request_deadline")

    def test_slow_ttfb_and_chunked_tool_arguments_succeed_once(self):
        from loop.loop import run as loop_run
        from loop.policy import Policy
        from loop.tools import Registry, Tool

        def step_tool(h, idx, stop):
            stop.wait(0.22)
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"content": "正在写入。"}}]}))
            h.wfile.flush()
            args_full = json.dumps({"path": "slow.txt", "content": "HELLO-SLOW-ARGS"})
            for i, chunk in enumerate((args_full[:12], args_full[12:26], args_full[26:])):
                tc = {"index": 0, "function": {"arguments": chunk}}
                if i == 0:
                    tc.update({"id": "call_slow_1", "type": "function"})
                    tc["function"]["name"] = "write_file"
                h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"tool_calls": [tc]},
                                                 "finish_reason": "tool_calls" if i == 2 else None}]}))
                h.wfile.flush()
                if i < 2:
                    stop.wait(0.14)
            h.wfile.write(b"data: [DONE]\n\n")
            h.wfile.flush()

        def step_done(h, idx, stop):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"content": "写入完成。"}, "finish_reason": "stop"}]}))
            h.wfile.write(b"data: [DONE]\n\n")
            h.wfile.flush()

        srv = _ScriptedHttpServer([step_tool, step_done])
        self.addCleanup(srv.close)
        with tempfile.TemporaryDirectory() as td:
            sess = self._session(Path(td) / "slow")
            writes = []

            def do_write(path, content):
                writes.append((path, content))
                (Path(td) / path).write_text(content, encoding="utf-8")
                return {"ok": True, "path": path}

            reg = Registry()
            reg.add(Tool(
                "write_file", "write",
                {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                 "required": ["path", "content"]},
                do_write, "switchable", danger=False, kind="write",
            ))
            pv = self._provider(srv.base_url, idle=0.25, recovery=0.6, retries=2)
            out = loop_run("Write slow.txt", pv, reg, lambda: {"ok": True},
                           session=sess, executor_only=True, allow_danger=True,
                           policy=Policy("workspace", root=Path(td)), on_delta=lambda k, v: None)
            self.assertEqual(out["status"], "success")
            self.assertEqual(len(srv.requests), 2)
            self.assertEqual(writes, [("slow.txt", "HELLO-SLOW-ARGS")],
                             sess.events_path.read_text(encoding="utf-8"))
            self.assertEqual((Path(td) / "slow.txt").read_text(encoding="utf-8"), "HELLO-SLOW-ARGS")

    def test_http_400_401_403_no_retry_redacted_and_hanging_error_body_interruptible_and_bounded(self):
        secret = "fixture-secret-credential-98765"
        for code, expected_kind in ((400, "bad_request"), (401, "auth"), (403, "auth")):
            def make_step(c):
                def step(h, idx, stop):
                    body = json.dumps({"error": {"code": f"E{c}", "message": f"Denied Bearer {secret}"}}).encode()
                    h.send_response(c)
                    h.send_header("Content-Type", "application/json")
                    h.send_header("Content-Length", str(len(body)))
                    h.end_headers()
                    h.wfile.write(body)
                    h.wfile.flush()
                return step

            srv = _ScriptedHttpServer([make_step(code)])
            try:
                pv = self._provider(srv.base_url, api_key=secret)
                with self.assertRaises(ProviderError) as ctx:
                    pv.chat_stream([Msg("user", "hi")], [])
                self.assertEqual(ctx.exception.kind, expected_kind)
                self.assertEqual(ctx.exception.status, code)
                self.assertEqual(len(srv.requests), 1)
                self.assertNotIn(secret, str(ctx.exception) + getattr(ctx.exception, "upstream_detail", ""))
            finally:
                srv.close()

        # Correctable 400 output_limit still recovers cleanly.
        def step_output_limit(h, idx, stop):
            body = json.dumps({"error": {"code": "max_output_tokens_exceeded",
                                         "message": "max_tokens exceeds 4096"}}).encode()
            h.send_response(400)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
            h.wfile.flush()

        def step_ok(h, idx, stop):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"content": "恢复成功"}, "finish_reason": "stop"}]}))
            h.wfile.write(b"data: [DONE]\n\n")
            h.wfile.flush()

        srv_fix = _ScriptedHttpServer([step_output_limit, step_ok])
        self.addCleanup(srv_fix.close)
        pv_fix = self._provider(srv_fix.base_url)
        with patch("loop.provider._recover_context", side_effect=lambda p, b, e, a, c: b if e.kind == "output_limit" and a == 0 else None):
            rep = pv_fix.chat_stream([Msg("user", "hi")], [])
            self.assertEqual(rep.text, "恢复成功")
            self.assertEqual(len(srv_fix.requests), 2)

        # Hanging 403 error body: Stop interrupts quickly; without Stop it bounds on error_body_timeout.
        def step_403_hang(h, idx, stop):
            h.send_response(403)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", "4096")
            h.end_headers()
            h.wfile.write(f'{{"error":{{"message":"forbidden {secret}'.encode())
            h.wfile.flush()
            stop.wait(2.5)

        srv_hang = _ScriptedHttpServer([step_403_hang])
        self.addCleanup(srv_hang.close)
        pv_stop = self._provider(srv_hang.base_url, timeout=2.5, error_body_timeout=1.5, api_key=secret)
        t0 = time.monotonic()
        with self.assertRaises(Interrupted):
            pv_stop.chat_stream([Msg("user", "hi")], [], should_stop=lambda: time.monotonic() - t0 >= 0.12)
        self.assertLess(time.monotonic() - t0, 1.0 * max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0"))))
        self.assertEqual(len(srv_hang.requests), 1)

        srv_hang2 = _ScriptedHttpServer([step_403_hang])
        self.addCleanup(srv_hang2.close)
        pv_bound = self._provider(srv_hang2.base_url, timeout=2.5, error_body_timeout=0.3, api_key=secret)
        t0 = time.monotonic()
        with self.assertRaises(ProviderError) as ctx:
            pv_bound.chat_stream([Msg("user", "hi")], [])
        elapsed = time.monotonic() - t0
        self.assertEqual(ctx.exception.kind, "auth")
        self.assertEqual(ctx.exception.status, 403)
        self.assertLess(elapsed, 1.6 * max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0"))))
        self.assertEqual(len(srv_hang2.requests), 1)
        self.assertNotIn(secret, str(ctx.exception) + getattr(ctx.exception, "upstream_detail", ""))

    def test_normal_l0_without_request_timeout_distinguishes_no_first_chunk_heartbeat_and_midstream_stall(self):
        # 1) Sent request body, no headers/first chunk -> no_first_chunk (bounded even with wait_for_network=True)
        def step_silent(h, idx, stop):
            stop.wait(2.0)

        # 2) Headers + keep-alive comments + empty frames only -> heartbeat_timeout
        def step_heartbeat_only(h, idx, stop):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            end = time.monotonic() + 2.0
            i = 0
            while time.monotonic() < end and not stop.is_set():
                if i % 2 == 0:
                    h.wfile.write(b": keep-alive\n\n")
                else:
                    h.wfile.write(_sse({"choices": [{"index": 0, "delta": {}}]}))
                h.wfile.flush()
                i += 1
                stop.wait(0.05)

        # 3) Partial tool call then keep-alives -> incomplete_stream (heartbeatOnly=True)
        def step_midstream_hb(h, idx, stop):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "c_part", "type": "function",
                 "function": {"name": "write_file", "arguments": "{\"path\":\"half.txt\""}}
            ]}}]}))
            h.wfile.flush()
            end = time.monotonic() + 2.0
            while time.monotonic() < end and not stop.is_set():
                h.wfile.write(b": keep-alive\n\n")
                h.wfile.flush()
                stop.wait(0.05)

        cases = [
            ("silent", step_silent, "no_first_chunk", "awaiting_first_chunk", False),
            ("heartbeat", step_heartbeat_only, "heartbeat_timeout", "awaiting_first_chunk", True),
            ("midstream", step_midstream_hb, "incomplete_stream", "streaming", True),
        ]
        for name, fn, expected_kind, expected_stage, expect_hb in cases:
            with self.subTest(case=name):
                srv = _ScriptedHttpServer([fn])
                try:
                    with tempfile.TemporaryDirectory() as td:
                        sess = self._session(Path(td) / name)
                        deltas = []
                        pv = self._provider(srv.base_url, timeout=3.0, idle=0.22, recovery=1.2, retries=1)
                        with patch("loop.provider.backoff", return_value=0.04), request_owner(sess, "executor"):
                            with self.assertRaises(ProviderError) as ctx:
                                # Normal L0 path: request_timeout is NOT passed (None).
                                pv.chat_stream([Msg("user", "go")], [], should_stop=lambda: False,
                                               on_delta=lambda k, v: deltas.append((k, v)))
                        self.assertEqual(ctx.exception.kind, "recovery_exhausted")
                        self.assertEqual(len(srv.requests), 2)
                        rows = [json.loads(line) for line in sess.events_path.read_text(encoding="utf-8").splitlines()]
                        recs = [r for r in rows if r.get("act") == "provider_recovery"]
                        self.assertEqual([r["state"] for r in recs], ["waiting", "exhausted"])
                        self.assertEqual(recs[-1]["errorKind"], expected_kind)
                        self.assertEqual(recs[-1]["stage"], expected_stage)
                        self.assertTrue(recs[-1]["requestSent"])
                        if expect_hb:
                            self.assertTrue(recs[-1].get("heartbeatOnly"))
                        if name == "midstream":
                            interrupted = [v for k, v in deltas if k == "interrupted"]
                            self.assertEqual(interrupted, ["", "exhausted"])
                finally:
                    srv.close()

    def test_incident_32575d_deadline_preserved_across_network_errors_and_attempt10_not_killed(self):
        # Path A: stream stall -> multiple fast TCP RSTs -> original recovery deadline is NOT cleared on network switch.
        def attempt1_stall(h, idx, stop):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"content": "准备编辑"}}]}))
            h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "c1", "type": "function",
                 "function": {"name": "write_file", "arguments": "{\"path\":\"a.txt\""}}
            ]}}]}))
            h.wfile.flush()
            stop.wait(2.0)

        srv = _ScriptedHttpServer([attempt1_stall])
        rst = _FastResetTcpServer()
        self.addCleanup(srv.close)
        self.addCleanup(rst.close)
        with tempfile.TemporaryDirectory() as td:
            sess = self._session(Path(td) / "pause")
            pv = self._provider(srv.base_url, timeout=3.0, idle=0.22, recovery=0.45, retries=2)
            orig_open = pv._opener.open
            calls = {"n": 0}

            def switch_after_first(req, *args, **kwargs):
                calls["n"] += 1
                if calls["n"] >= 2:
                    req.full_url = rst.base_url + "/chat/completions"
                return orig_open(req, *args, **kwargs)

            pv._opener.open = switch_after_first
            t0 = time.monotonic()
            with patch("loop.provider.backoff", return_value=0.14), request_owner(sess, "executor"):
                with self.assertRaises(ProviderError) as ctx:
                    pv.chat_stream([Msg("user", "edit")], [], should_stop=lambda: False)
            elapsed = time.monotonic() - t0
            self.assertEqual(ctx.exception.kind, "recovery_exhausted")
            self.assertLess(elapsed, 1.6 * max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0"))))
            rows = [json.loads(line) for line in sess.events_path.read_text(encoding="utf-8").splitlines()]
            recs = [r for r in rows if r.get("act") == "provider_recovery"]
            self.assertEqual(recs[0]["errorKind"], "incomplete_stream")
            self.assertEqual(recs[-1]["state"], "exhausted")
            self.assertEqual(sum(1 for r in recs if r["state"] == "exhausted"), 1)
            self.assertLessEqual(calls["n"], 5)

        # Path B (Attempt 10): resumed attempt streams valid tool chunks past recovery_seconds and completes intact.
        def attempt_resumed_valid(h, idx, stop):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            stop.wait(0.12)
            h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "c10", "type": "function",
                 "function": {"name": "write_file", "arguments": "{\"path\":\"ok.txt\","}}
            ]}}]}))
            h.wfile.flush()
            for chunk in ['"content":', '"saved-', *'across-deadline', '"}']:
                stop.wait(0.12)
                h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"tool_calls": [
                    {"index": 0, "function": {"arguments": chunk}}
                ]}}]}))
                h.wfile.flush()
            h.wfile.write(_sse({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}))
            h.wfile.write(b"data: [DONE]\n\n")
            h.wfile.flush()

        for resume in (True, False):
            with self.subTest(resume=resume), tempfile.TemporaryDirectory() as td:
                last = attempt_resumed_valid if resume else attempt1_stall
                srv2 = _ScriptedHttpServer([attempt1_stall, attempt1_stall, last])
                self.addCleanup(srv2.close)
                sess = self._session(Path(td) / "attempt10")
                pv = self._provider(srv2.base_url, idle=.35, recovery=2, retries=2)
                orig_open = pv._opener.open
                attempts = []

                def route(req, *args, **kwargs):
                    attempts.append(len(attempts) + 1)
                    if 2 <= len(attempts) <= 8:
                        # Reset during TLS negotiation, before the HTTP body can be sent.
                        req.full_url = rst.base_url.replace("http:", "https:") + "/chat/completions"
                    return orig_open(req, *args, **kwargs)

                pv._opener.open = route
                with patch("loop.provider.backoff", return_value=.04), request_owner(sess, "executor"):
                    if resume:
                        reply = pv.chat_stream([Msg("user", "edit")], [], should_stop=lambda: False)
                        self.assertEqual(len(reply.tool_calls), 1)
                        self.assertEqual(reply.tool_calls[0]["args"],
                                         {"path": "ok.txt", "content": "saved-across-deadline"})
                    else:
                        with self.assertRaises(ProviderError) as result:
                            pv.chat_stream([Msg("user", "edit")], [], should_stop=lambda: False)
                        self.assertEqual(result.exception.kind, "recovery_exhausted")
                rows = [json.loads(line) for line in sess.events_path.read_text("utf8").splitlines()]
                recs = [r for r in rows if r["act"] == "provider_recovery"]
                self.assertEqual([r["attempt"] for r in recs], list(range(1, 11)))
                self.assertEqual(len({r["requestId"] for r in recs}), 1)
                self.assertEqual([r["errorKind"] for r in recs[:-1]],
                                 ["incomplete_stream"] + ["network"] * 7 + ["incomplete_stream"])
                self.assertEqual([r["attempt"] for r in rows if r["act"] == "model_request_sent"], [1, 9, 10])
                self.assertEqual(len(srv2.requests), 3)
                self.assertEqual(recs[-1]["state"], "recovered" if resume else "exhausted")
                if resume:
                    self.assertGreater(recs[-1]["recoveryElapsedMs"], 2000)

    def test_prior_write_plus_incomplete_tool_pause_and_resume_with_model_switch_never_replays(self):
        import uuid
        from loop.loop import run as loop_run
        from loop.policy import Policy
        from loop.tools import Registry, Tool

        def s_alpha(h, idx, stop):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            args = json.dumps({"path": "alpha.txt", "content": "ALPHA-V1"})
            h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "call_alpha", "type": "function",
                 "function": {"name": "write_file", "arguments": args}}
            ]}, "finish_reason": "tool_calls"}]}))
            h.wfile.write(b"data: [DONE]\n\n")
            h.wfile.flush()

        def s_partial_beta(h, idx, stop):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "call_beta_bad", "type": "function",
                 "function": {"name": "write_file", "arguments": "{\"path\":\"beta.txt\""}}
            ]}}]}))
            h.wfile.flush()
            stop.wait(1.5)

        def s_beta_ok(h, idx, stop):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            args = json.dumps({"path": "beta.txt", "content": "BETA-V1"})
            h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "call_beta_ok", "type": "function",
                 "function": {"name": "write_file", "arguments": args}}
            ]}, "finish_reason": "tool_calls"}]}))
            h.wfile.write(b"data: [DONE]\n\n")
            h.wfile.flush()

        def s_done(h, idx, stop):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"content": "全部完成。"}, "finish_reason": "stop"}]}))
            h.wfile.write(b"data: [DONE]\n\n")
            h.wfile.flush()

        srv = _ScriptedHttpServer([s_alpha, s_partial_beta, s_partial_beta, s_beta_ok, s_done])
        self.addCleanup(srv.close)
        with tempfile.TemporaryDirectory() as td:
            sess = Session(Path(td) / "resume")
            sess.request_context_limit = 131072
            writes = []

            def do_write(path, content):
                writes.append((path, content))
                (Path(td) / path).write_text(content, encoding="utf-8")
                return {"ok": True, "path": path}

            reg = Registry()
            reg.add(Tool(
                "write_file", "write",
                {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                 "required": ["path", "content"]},
                do_write, "switchable", danger=False, kind="write",
            ))
            pv_a = self._provider(srv.base_url, idle=0.22, recovery=0.45, retries=1, model="model-primary")
            with patch("loop.provider.backoff", return_value=0.04):
                out1 = loop_run("Write alpha and beta", pv_a, reg, lambda: {"ok": True},
                                session=sess, executor_only=True, allow_danger=True,
                                policy=Policy("workspace", root=Path(td)), on_delta=lambda k, v: None)
            self.assertEqual(out1["status"], "paused")
            self.assertEqual(writes, [("alpha.txt", "ALPHA-V1")],
                             sess.events_path.read_text(encoding="utf-8"))
            self.assertFalse((Path(td) / "beta.txt").exists())

            rows1 = [json.loads(line) for line in sess.events_path.read_text(encoding="utf-8").splitlines()]
            unavail = [r for r in rows1 if r.get("act") == "provider_unavailable"]
            self.assertEqual(len(unavail), 1)
            self.assertEqual(unavail[0].get("modelName"), "model-primary")
            self.assertEqual(unavail[0].get("errorKind"), "incomplete_stream")

            # Resume from saved state using a newly selected model; alpha.txt must NOT replay.
            saved = sess.load()
            self.assertEqual(saved["status"], "paused")
            resume_msgs = [Msg.load(m) for m in saved["msgs"]]
            pv_b = self._provider(srv.base_url, idle=0.22, recovery=0.45, retries=1, model="model-backup")
            with patch("loop.provider.backoff", return_value=0.04):
                out2 = loop_run("Write alpha and beta", pv_b, reg, lambda: {"ok": True},
                                session=sess, executor_only=True, allow_danger=True,
                                policy=Policy("workspace", root=Path(td)),
                                resume_msgs=resume_msgs, on_delta=lambda k, v: None)
            self.assertEqual(out2["status"], "success")
            self.assertEqual(writes, [("alpha.txt", "ALPHA-V1"), ("beta.txt", "BETA-V1")])
            self.assertEqual((Path(td) / "alpha.txt").read_text(encoding="utf-8"), "ALPHA-V1")
            self.assertEqual((Path(td) / "beta.txt").read_text(encoding="utf-8"), "BETA-V1")
            self.assertEqual(srv.requests[0]["model"], "model-primary")
            self.assertEqual(srv.requests[1]["model"], "model-primary")
            self.assertEqual(srv.requests[2]["model"], "model-primary")
            self.assertEqual(srv.requests[3]["model"], "model-backup")

    def test_switching_default_model_mid_flight_does_not_rewrite_active_request(self):
        from loop import models as M

        with tempfile.TemporaryDirectory() as td:
            models_file = Path(td) / "models.json"
            models_seen = []
            switched = threading.Event()

            def s1_stall(h, idx, stop):
                models_seen.append(srv.requests[idx]["model"])
                h.send_response(200)
                h.send_header("Content-Type", "text/event-stream")
                h.end_headers()
                # Switch default model in models.json while Attempt 1 is in flight!
                cfg = json.loads(models_file.read_text(encoding="utf-8"))
                cfg["main"] = "backup"
                models_file.write_text(json.dumps(cfg), encoding="utf-8")
                switched.set()
                h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"content": "前半段"}}]}))
                h.wfile.flush()
                stop.wait(1.5)

            def s2_ok(h, idx, stop):
                models_seen.append(srv.requests[idx]["model"])
                h.send_response(200)
                h.send_header("Content-Type", "text/event-stream")
                h.end_headers()
                h.wfile.write(_sse({"choices": [{"index": 0, "delta": {"content": "完成"}, "finish_reason": "stop"}]}))
                h.wfile.write(b"data: [DONE]\n\n")
                h.wfile.flush()

            srv = _ScriptedHttpServer([s1_stall, s2_ok])
            self.addCleanup(srv.close)
            models_file.write_text(json.dumps({
                "version": 1,
                "main": "primary",
                "profiles": [
                    {"id": "primary", "name": "Primary", "base_url": srv.base_url, "api_key": "k1", "model": "model-alpha"},
                    {"id": "backup", "name": "Backup", "base_url": srv.base_url, "api_key": "k2", "model": "model-beta"},
                ],
            }), encoding="utf-8")
            with patch.dict(os.environ, {"HARNESS_MODELS": str(models_file)}, clear=False):
                env_clean = {k: v for k, v in os.environ.items() if k not in {"HARNESS_BASE_URL", "HARNESS_API_KEY", "HARNESS_MODEL"}}
                with patch.dict(os.environ, env_clean, clear=True):
                    pv = OpenAICompatProvider()
                    pv.stream_idle_timeout = 0.2
                    pv.recovery_seconds = 1.0
                    pv.retries = 2
                    with patch("loop.provider.backoff", return_value=0.04):
                        reply = pv.chat_stream([Msg("user", "stay")], [])
                    self.assertTrue(switched.is_set())
                    self.assertEqual(reply.text, "完成")
                    # Both Attempt 1 and retry Attempt 2 stayed on model-alpha!
                    self.assertEqual(models_seen, ["model-alpha", "model-alpha"])
                    # A subsequent new provider picks up the new default model-beta.
                    pv_next = OpenAICompatProvider()
                    self.assertEqual(pv_next.model, "model-beta")


if __name__=='__main__': unittest.main()
