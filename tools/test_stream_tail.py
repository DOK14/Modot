"""Exercise the streaming executor against a local SSE endpoint."""
import json
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from loop.loop import run
from loop.provider import FallbackProvider, Msg, OpenAICompatProvider
from loop.tools import Registry


def frame(text='', finish=None, **delta):
    if text:
        delta['content'] = text
    choice = dict(delta=delta, finish_reason=finish)
    return ('data: ' + json.dumps(dict(choices=[choice])) + '\n\n').encode()


DONE = b'data: [DONE]\n\n'


class StreamTailTests(unittest.TestCase):
    def setUp(self):
        self.responses = []
        self.requests = []
        self.release = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                outer.requests.append(request)
                if not outer.responses:
                    self.send_error(400, 'Unexpected replay')
                    return
                response = outer.responses.pop(0)
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                if callable(response):
                    response(self.wfile, request)
                else:
                    self.wfile.write(response)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.release.set)
        self.provider = OpenAICompatProvider(base_url=f'http://127.0.0.1:{server.server_port}/v1',
                                             api_key='fixture', model='fixture')
        self.provider.stream_idle_timeout = .5
        self.provider.retries = 1
        self.enterContext(patch('loop.provider.backoff', return_value=.01))

    def stall(self, data):
        def respond(output, request):
            output.write(data)
            self.release.wait(3)
        return respond

    def test_finish_without_done_keeps_usage_and_skips_idle_retry(self):
        self.responses = [self.stall(frame('finished', 'stop') +
                                    b'data: {"choices":[],"usage":{"total_tokens":91}}\n\n')]
        reply = self.provider.chat_stream([Msg('user', 'answer')], [])
        self.assertEqual((reply.text, reply.finish_reason), ('finished', 'stop'))
        self.assertEqual(reply.usage, {'total_tokens': 91})
        self.assertEqual(len(self.requests), 1)

    def test_usage_can_follow_tool_finish_in_a_later_network_packet(self):
        def delayed(output, request):
            output.write(frame('', 'tool_calls', tool_calls=[dict(index=0, id='lookup',
                         function=dict(name='read_action_evidence', arguments='{}'))]))
            self.release.wait(.2)
            output.write(b'data: {"choices":[],"usage":{"prompt_tokens":15700}}\n\n' + DONE)
        self.responses = [delayed]
        reply = self.provider.chat_stream([Msg('user', 'answer')], [])
        self.assertEqual(reply.usage, {'prompt_tokens': 15700})
        self.assertEqual(len(self.requests), 1)

    def test_heartbeats_cannot_hold_a_finished_answer_open(self):
        def heartbeat(output, request):
            output.write(frame('finished', 'stop'))
            while not self.release.wait(.02):
                try:
                    output.write(b': keep-alive\n\n')
                except OSError:
                    return
        self.responses = [heartbeat]
        reply = self.provider.chat_stream([Msg('user', 'answer')], [], request_timeout=1)
        self.assertEqual(reply.text, 'finished')
        self.assertEqual(len(self.requests), 1)

    def execute(self, *responses, limit=4, **kwargs):
        self.responses = list(responses)
        self.deltas = []
        return run('Check the rows.', self.provider, Registry(), lambda: dict(ok=True),
                   executor_only=True, max_turns=limit,
                   on_delta=lambda k, v: self.deltas.append((k, v)), **kwargs)

    @staticmethod
    def confirm(output, request, *, finish='stop'):
        match = re.search(r'\[\[complete-[0-9a-f]+\]\]', request['messages'][-1]['content'])
        marker = match.group() if match else 'Unexpected replay'
        output.write(frame(marker[:7]) + frame(marker[7:], finish))

    def test_idle_without_finish_asks_the_executor_to_confirm_the_existing_table(self):
        table = '| key | value |\n| --- | --- |\n| item | 12 |\n'
        self.provider = FallbackProvider([self.provider], quiet=True)
        result = self.execute(self.stall(frame(table)), self.confirm)
        self.assertEqual((result['status'], result['final']), ('success', table))
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[1]['messages'][-2], dict(role='assistant', content=table))
        self.assertEqual(self.requests[1]['model'], self.requests[0]['model'])
        self.assertEqual(self.deltas, [('text', table)])
        self.assertEqual(self.provider.switches, [])
        self.assertEqual([e['reason'] for e in result['actions'] if e['act'] == 'model_output_continued'],
                         ['incomplete_stream'])

    def test_eof_continues_even_after_a_short_sentence_and_keeps_code_indentation(self):
        first = 'Already done.\n~~~python\ndef f():\n'
        tail = '    return 1\n~~~'
        result = self.execute(frame(first), frame('    ') + frame(tail[4:]) + DONE)
        self.assertEqual((result['status'], result['final']), ('success', first + tail))
        self.assertEqual(self.requests[1]['messages'][-2]['content'], first)
        self.assertEqual(''.join(v for k, v in self.deltas if k == 'text'), first + tail)

    def test_length_without_done_still_uses_the_output_limit_continuation(self):
        prefix = 'Previous paragraph. ' * 8 + '\n24. The next'
        tail = '24. The next row.'
        result = self.execute(self.stall(frame(prefix, 'length')), frame(tail, 'stop'))
        self.assertEqual((result['status'], result['final']), ('success', prefix + ' row.'))
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn('[[complete-', self.requests[1]['messages'][-1]['content'])

    def test_done_without_finish_needs_no_confirmation(self):
        result = self.execute(self.stall(frame('answer') + DONE))
        self.assertEqual((result['status'], result['final']), ('success', 'answer'))
        self.assertEqual(len(self.requests), 1)

    def test_second_incomplete_stream_retains_both_parts_without_claiming_completion(self):
        result = self.execute(frame('1. The row'), frame('1. The row continues.'))
        self.assertEqual(result['status'], 'budget')
        self.assertEqual(result['final'], '1. The row continues.')
        self.assertEqual(len(self.requests), 2)

    def test_confirmation_with_no_terminal_signal_is_not_success(self):
        result = self.execute(frame('finished.'), lambda out, req: self.confirm(out, req, finish=None))
        self.assertEqual((result['status'], result['final']), ('budget', 'finished.'))
        self.assertEqual(self.deltas, [('text', 'finished.')])
        self.assertEqual(len(self.requests), 2)

    def test_connection_cut_during_confirmation_does_not_publish_half_a_control_code(self):
        def cut(output, request):
            token = re.search(r'\[\[complete-[0-9a-f]+\]\]', request['messages'][-1]['content']).group()
            output.write(frame(token[:23]))
        result = self.execute(frame('table body'), cut)
        self.assertEqual((result['status'], result['final']), ('budget', 'table body'))
        self.assertEqual(self.deltas, [('text', 'table body')])

    def test_last_turn_does_not_retry_or_fabricate_a_finish(self):
        result = self.execute(frame('Already complete.'), limit=1)
        self.assertEqual((result['status'], result['final']), ('budget', 'Already complete.'))
        self.assertEqual(len(self.requests), 1)

    def test_stop_after_text_cancels_without_a_confirmation(self):
        result = self.execute(self.stall(frame('text')), should_stop=lambda: bool(self.deltas))
        self.assertEqual(result['status'], 'paused')
        self.assertEqual(len(self.requests), 1)

    def test_stop_during_confirmation_preserves_prefix(self):
        result = self.execute(frame('prior answer'), self.stall(frame('extra')),
                              should_stop=lambda: len(self.requests) >= 2)
        self.assertEqual((result['status'], result['final']), ('paused', 'prior answer'))
        self.assertEqual(len(self.requests), 2)

    def test_tool_fragments_never_become_text_continuations_or_empty_calls(self):
        for args, finish in (('{"x":', None), ('{}', None), ('', 'tool_calls'),
                             ('{"x":', 'tool_calls'), ('[]', 'tool_calls')):
            with self.subTest(args=args, finish=finish):
                self.requests.clear()
                call = dict(index=0, id='t1', function=dict(name='sample', arguments=args))
                result = self.execute(frame('checking', finish, tool_calls=[call]), frame('retry', 'stop'))
                self.assertEqual((result['status'], result['final']), ('success', 'retry'))
                self.assertEqual(len(self.requests), 2)
                self.assertEqual(self.requests[0], self.requests[1])
                self.assertFalse(any(e['act'] in ('tool', 'model_output_continued') for e in result['actions']))


if __name__ == '__main__':
    unittest.main()
