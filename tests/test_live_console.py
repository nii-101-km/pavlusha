"""Human-facing progress leaves actions and technical persistence unchanged."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavlusha_agent.adapters import ChatProvider
from pavlusha_agent.basic_host import BasicHost
from pavlusha_agent.core import ShellResult
from pavlusha_agent.live import LiveConsoleRenderer
from pavlusha_agent import __version__
from pavlusha_agent.runtime import Runtime
from tests.test_events import Provider, reply


class LiveConsoleTests(unittest.TestCase):
    def test_ninfer_response_preview_is_disabled_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = io.StringIO()
            renderer = LiveConsoleRenderer(stream=output, color=False)
            provider = ChatProvider('http://local.invalid/v1', 'inkling-test', '', 10, 1.0, 100,
                                    backend='ninfer')
            chunks = [
                {'model': 'inkling-test', 'choices': [{'delta': {'content': '{"action":"finish",'}}]},
                {'model': 'inkling-test', 'choices': [{'delta': {'content': '"summary":"done"}'}, 'finish_reason': 'stop'}]},
            ]
            wire = ''.join('data: ' + json.dumps(chunk) + '\n\n' for chunk in chunks) + 'data: [DONE]\n\n'
            runtime = Runtime(provider, task='check', session_dir=root/'session',
                              extensions=[BasicHost(root)], live=True, renderer=renderer)
            with patch('urllib.request.urlopen', return_value=io.BytesIO(wire.encode())):
                self.assertEqual(runtime.run(), 'done')
            self.assertNotIn('RESPONSE DRAFT', output.getvalue())
            self.assertNotIn('{"action":"finish"', output.getvalue())
            self.assertIn('FINISH', output.getvalue())

    def test_ninfer_response_is_visible_before_generation_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = io.StringIO()
            renderer = LiveConsoleRenderer(stream=output, color=False)
            provider = ChatProvider('http://local.invalid/v1', 'inkling-test', '', 10, 1.0, 100,
                                    backend='ninfer')
            # Exercise the dormant preview path independently of its default.
            provider.live_content_deltas = True
            chunks = [
                {'model': 'inkling-test', 'choices': [{'delta': {'reasoning_content': 'thinking'}}]},
                {'model': 'inkling-test', 'choices': [{'delta': {'content': '{"action":"finish",'}}]},
                {'model': 'inkling-test', 'choices': [{'delta': {'content': '"summary":"done"}'}, 'finish_reason': 'stop'}]},
            ]

            class Stream(io.BytesIO):
                def __iter__(self):
                    for index, chunk in enumerate(chunks):
                        if index == 2:
                            self_outer.assertIn('{"action":"finish",', output.getvalue())
                            self_outer.assertNotIn('FINISH', output.getvalue())
                        yield ('data: ' + json.dumps(chunk) + '\n\n').encode()
                    yield b'data: [DONE]\n\n'

            self_outer = self
            runtime = Runtime(provider, task='check', session_dir=root/'session',
                              extensions=[BasicHost(root)], live=True, renderer=renderer)
            with patch('urllib.request.urlopen', return_value=Stream()):
                self.assertEqual(runtime.run(), 'done')
            self.assertIn('RESPONSE DRAFT', output.getvalue())
            self.assertIn('generating; not executed', output.getvalue())
            self.assertIn('{"action":"finish","summary":"done"}', output.getvalue())

    def test_other_backends_keep_content_hidden_while_streaming(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = io.StringIO()
            renderer = LiveConsoleRenderer(stream=output, color=False)

            class StreamProvider(Provider):
                def worker_completion(self, messages, **options):
                    options['on_delta']('content', 'draft only')
                    return super().worker_completion(messages, **options)

            provider = StreamProvider([reply({'action': 'finish', 'summary': 'done'})])
            runtime = Runtime(provider, task='check', session_dir=root/'session',
                              extensions=[BasicHost(root)], live=True, renderer=renderer)
            self.assertEqual(runtime.run(), 'done')
            self.assertNotIn('draft only', output.getvalue())
            self.assertNotIn('RESPONSE DRAFT', output.getvalue())

    def test_start_banner_shows_current_release(self):
        for plain in (False, True):
            stream=io.StringIO(); renderer=LiveConsoleRenderer(stream=stream,color=False)
            if plain:
                renderer._console=None
            renderer.start(model='example',task='example',max_steps=1)
            self.assertEqual(__version__, '0.11.2')
            self.assertIn(__version__,stream.getvalue())

    def test_start_banner_lists_only_loaded_modules(self):
        for plain in (False, True):
            stream = io.StringIO()
            renderer = LiveConsoleRenderer(stream=stream, color=False)
            if plain:
                renderer._console = None
            renderer.start(model='example', task='example', max_steps=1,
                           modules=['shell', 'project_state', 'loop_detection'])
            output = stream.getvalue()
            self.assertIn('modules', output)
            self.assertIn('shell', output)
            self.assertIn('project_state', output)
            self.assertIn('loop_detection', output)
            self.assertNotIn('reasoning_code', output)

    def test_streamed_reasoning_shell_and_result_are_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); stream=io.StringIO(); renderer=LiveConsoleRenderer(stream=stream,color=False)
            class StreamProvider(Provider):
                def worker_completion(self,messages,**options):
                    options['on_delta']('reasoning','Проверяю результат. ')
                    return super().worker_completion(messages,**options)
            provider=StreamProvider([reply({'action':'shell','command':'printf ok'}),
                                     reply({'action':'finish','summary':'done'})])
            runner=lambda *a,**kw:ShellResult('printf ok',False,0,False,'ok\n','',.01)
            runtime=Runtime(provider,task='check',session_dir=root/'session',
                            extensions=[BasicHost(root,shell_runner=runner)],live=True,renderer=renderer)
            self.assertEqual(runtime.run(),'done')
            output=stream.getvalue()
            self.assertIn('STEP 1/',output)
            self.assertIn('Проверяю результат.',output)
            self.assertIn('SHELL',output)
            self.assertIn('printf ok',output)
            self.assertIn('ok\n',output)
            self.assertIn('FINISH',output)
            self.assertNotIn('"action": "shell"',output)
            self.assertTrue((root/'session/generation.jsonl').is_file())

    def test_unknown_function_and_error_remain_visible(self):
        stream=io.StringIO();renderer=LiveConsoleRenderer(stream=stream,color=False)
        renderer.action('browser_evaluate',{'action':'browser_evaluate','expression':'document.title'})
        renderer.turn_result(1,{'action':'browser_evaluate'},{'error':'denied','detail':'no access'})
        self.assertIn('browser_evaluate',stream.getvalue())
        self.assertIn('document.title',stream.getvalue())
        self.assertIn('denied: no access',stream.getvalue())

    def test_process_state_is_shown_without_treating_exit_as_shell_failure(self):
        for result in ({'process_id':'P1','state':'running','exit_code':None},
                       {'process_id':'P1','state':'exited','exit_code':-15,'reason':'stopped'}):
            stream=io.StringIO(); renderer=LiveConsoleRenderer(stream=stream,color=False)
            renderer.turn_result(1, {'action':'android_stop'}, result)
            output=stream.getvalue()
            self.assertIn('"state": "' + result['state'] + '"', output)
            self.assertIn('returned', output)
            self.assertNotIn('✗', output)

    def test_shell_exit_still_reports_failure(self):
        stream=io.StringIO(); renderer=LiveConsoleRenderer(stream=stream,color=False)
        renderer.turn_result(1, {'action':'shell'}, {'exit_code':1,'stderr':'failed'})
        self.assertIn('✗', stream.getvalue())
