"""Correlate session and managed-server journals without changing the prompt."""
import json
from datetime import datetime
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from pavlusha_agent.basic_host import BasicHost
from pavlusha_agent.adapters.llama_cpp import LlamaCppAdapter
from pavlusha_agent.core import ProviderTurn
from pavlusha_agent.adapters.llama_server import ManagedLlamaServer
from pavlusha_agent.runtime import Runtime


class Provider:
    def __init__(self, log_path=None, error=None):
        self.llama_server = None
        self.error = error
        self.messages = None
        self.child = None
        if log_path is not None:
            self.llama_server = object.__new__(ManagedLlamaServer)
            self.llama_server.log_path = log_path
            self.llama_server.process = None
            if log_path.is_file():
                with log_path.open('ab') as out:
                    self.child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                                  stdout=out, stderr=subprocess.STDOUT)
                self.llama_server.process = self.child

    @property
    def request_trace_marker(self):
        return getattr(self.llama_server, 'mark_worker_request', None)

    def stop(self):
        if self.child is not None:
            self.child.terminate()
            self.child.wait(timeout=5)

    def worker_completion(self, messages, **options):
        self.messages = messages
        if self.llama_server is not None and self.llama_server.log_path.is_file():
            with self.llama_server.log_path.open('a') as out:
                out.write('llama simulated task 42\n')
        if self.error:
            raise self.error
        return ProviderTurn('{"action":"finish","summary":"done"}', '', 'stop')


class RequestTraceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work = self.root / 'work'
        self.work.mkdir()

    def make_runtime(self, provider):
        self.addCleanup(provider.stop)
        return Runtime(provider, task='PRIVATE TASK', session_dir=self.root / 'session',
                       extensions=[BasicHost(self.work)], max_steps=1)

    def journal(self):
        return [json.loads(line) for line in (self.root / 'session/events.jsonl').read_text().splitlines()]

    def test_managed_request_markers_match_journal_and_bracket_server_output(self):
        log = self.root / 'server.log'
        log.touch()
        provider = Provider(log)
        self.assertEqual(self.make_runtime(provider).run(), 'done')
        events = self.journal()
        for event in events:
            self.assertIsNotNone(datetime.fromisoformat(event['timestamp_utc']).utcoffset())
        request = next(e for e in events if e['kind'] == 'request')
        complete = next(e for e in events if e['kind'] == 'turn_completed')
        self.assertEqual(request['server_trace'], 'managed_log')
        self.assertEqual(request['request_id'], complete['request']['request_id'])
        lines = log.read_text().splitlines()
        self.assertEqual(lines[1], 'llama simulated task 42')
        begin, end = [json.loads(line.removeprefix('PAVLUSHA_REQUEST ')) for line in (lines[0], lines[2])]
        self.assertEqual([begin['phase'], end['phase']], ['begin', 'end'])
        for marker in (begin, end):
            self.assertEqual(marker['request_id'], request['request_id'])
            self.assertEqual(marker['turn_id'], request['turn_id'])
            self.assertEqual(marker['context_epoch'], request['context_epoch'])
        self.assertNotIn('PRIVATE TASK', log.read_text())
        self.assertNotIn(request['request_id'], json.dumps(provider.messages))

    def test_failed_request_still_writes_closing_marker(self):
        log = self.root / 'server.log'
        log.touch()
        with self.assertRaisesRegex(RuntimeError, 'provider failure'):
            self.make_runtime(Provider(log, RuntimeError('provider failure'))).run()
        markers = [json.loads(line.removeprefix('PAVLUSHA_REQUEST ')) for line in log.read_text().splitlines()
                   if line.startswith('PAVLUSHA_REQUEST ')]
        self.assertEqual([m['phase'] for m in markers], ['begin', 'end'])
        self.assertEqual(markers[0]['request_id'], markers[1]['request_id'])

    def test_failed_log_marker_is_recorded_and_does_not_break_work(self):
        provider = Provider(self.root / 'missing' / 'server.log')
        self.assertEqual(self.make_runtime(provider).run(), 'done')
        events = self.journal()
        self.assertEqual([e['phase'] for e in events if e['kind'] == 'server_trace_unavailable'], ['begin', 'end'])

    def test_adopted_server_with_different_log_is_not_misidentified(self):
        actual = self.root / 'actual.log'
        actual.touch()
        provider = Provider(actual)
        other = self.root / 'other.log'
        other.touch()
        provider.llama_server.log_path = other
        self.assertEqual(self.make_runtime(provider).run(), 'done')
        self.assertNotIn('PAVLUSHA_REQUEST', other.read_text())
        self.assertEqual(len([e for e in self.journal() if e['kind'] == 'server_trace_unavailable']), 2)

    def test_external_provider_does_not_claim_a_server_marker(self):
        self.assertEqual(self.make_runtime(Provider()).run(), 'done')
        request = next(e for e in self.journal() if e['kind'] == 'request')
        self.assertEqual(request['server_trace'], 'journal_only')

    def test_managed_http_stream_brackets_real_server_output(self):
        # A tiny HTTP server stands in for llama-server; no model or GPU is needed.
        script = self.root / 'stub.py'
        script.write_text('''
import http.server, json
class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        print('llama simulated task 42', flush=True)
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        obj = {'model':'model', 'choices':[{'delta':{'content':'{"action":"finish","summary":"done"}'}, 'finish_reason':'stop'}]}
        self.wfile.write(('data: '+json.dumps(obj)+'\\n\\ndata: [DONE]\\n\\n').encode())
        self.wfile.flush()
s = http.server.HTTPServer(('127.0.0.1', 0), Handler)
print('READY '+str(s.server_port), flush=True)
s.serve_forever()
''')
        log = self.root / 'http-server.log'
        with log.open('ab') as out:
            child = subprocess.Popen([sys.executable, '-u', str(script)], stdout=out, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: (child.terminate(), child.wait(timeout=5)) if child.poll() is None else None)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and 'READY ' not in log.read_text():
            if child.poll() is not None:
                self.fail('test HTTP server exited')
            time.sleep(.02)
        port = int(log.read_text().split('READY ')[1].splitlines()[0])
        server = object.__new__(ManagedLlamaServer)
        server.log_path, server.process = log, child
        provider = LlamaCppAdapter(f'http://127.0.0.1:{port}/v1', 'model', '', 5, .1, 100,
                                   llama_server=server, backend='llama-cpp')
        runtime = Runtime(provider, task='PRIVATE TASK', session_dir=self.root / 'session',
                          extensions=[BasicHost(self.work)], max_steps=1)
        self.assertEqual(runtime.run(), 'done')
        request = next(e for e in self.journal() if e['kind'] == 'request')
        lines = log.read_text().splitlines()
        marker_lines = [i for i, line in enumerate(lines) if line.startswith('PAVLUSHA_REQUEST ')]
        task_line = lines.index('llama simulated task 42')
        self.assertEqual(len(marker_lines), 2)
        self.assertLess(marker_lines[0], task_line)
        self.assertLess(task_line, marker_lines[1])
        for i in marker_lines:
            marker = json.loads(lines[i].removeprefix('PAVLUSHA_REQUEST '))
            self.assertEqual(marker['request_id'], request['request_id'])
        self.assertNotIn('PRIVATE TASK', log.read_text())


if __name__ == '__main__':
    unittest.main()
