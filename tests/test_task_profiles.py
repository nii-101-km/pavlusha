import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pavlusha_agent.adapters.lifecycle import configure_backend, create_provider
from pavlusha_agent.adapters.llama_cpp import LlamaCppAdapter
from pavlusha_agent.adapters.ninfer import NInferAdapter
from pavlusha_agent.assembly_config import load_assembly
from pavlusha_web.__main__ import Launcher


class TaskProfileTests(unittest.TestCase):
    def test_launcher_profiles_and_worker_requests(self):
        examples = Path(__file__).resolve().parents[1] / 'examples'
        with TemporaryDirectory() as directory:
            root = Path(directory)
            app = Launcher(root / 'state', config_dirs=[root, examples])
            local = root / 'glimmer.task.config.json'
            local.write_bytes((examples / local.name).read_bytes())
            profiles = set(app.task_profiles().values())
            self.assertEqual(len(profiles), 3)
            self.assertIn(str(local), profiles)
            for path in profiles:
                with self.subTest(path=path):
                    args = load_assembly(path, workdir=root / 'work', session_dir=root / 'session', task='test')
                    args.server_control_path = None
                    configure_backend(args, False)
                    provider = create_provider(args, None)
                    model, adapter, port, effort = {
                        'glimmer': ('glimmer', LlamaCppAdapter, 18087, 'medium'),
                        'nemochonk': ('nano', NInferAdapter, 18081, 'high'),
                        'qwen4': ('qwen4-35b-a3b', NInferAdapter, 8080, 'medium'),
                    }[Path(path).name.split('.')[0]]
                    self.assertIsInstance(provider, adapter)
                    self.assertIsNone(args.llama_server_config)
                    enabled = {m['factory'] for m in app.module_catalog(path) if m['enabled']}
                    self.assertIn('pavlusha_modules.interactive:create_extension', enabled)
                    self.assertIn('pavlusha_modules.project_state:create_extension', enabled)
                    chunk = {'model': model, 'choices': [{'delta': {'content': '{}'}, 'finish_reason': 'stop'}]}
                    if model == 'nano':
                        fn = {'name': 'submit_action', 'arguments': '{"action":"finish"}'}
                        call = {'index': 0, 'type': 'function', 'function': fn}
                        chunk['choices'] = [{'delta': {'tool_calls': [call]}, 'finish_reason': 'tool_calls'}]
                    response = io.BytesIO(('data: ' + json.dumps(chunk) + '\n\ndata: [DONE]\n').encode())
                    with patch('urllib.request.urlopen', return_value=response) as send:
                        turn = provider.worker_completion([{'role': 'user', 'content': 'test'}],
                            reasoning_effort=args.reasoning_effort, on_delta=lambda *_: None,
                            response_format={'type': 'json_schema', 'json_schema': {'name': 'worker_action', 'strict': True, 'schema': {'type': 'object'}}})
                    self.assertEqual(turn.content, '{"action":"finish"}' if model == 'nano' else '{}')
                    request = send.call_args.args[0]
                    self.assertEqual(request.full_url, f'http://127.0.0.1:{port}/v1/chat/completions')
                    payload = json.loads(request.data)
                    self.assertEqual(payload['model'], model)
                    self.assertEqual(payload['temperature'], 0)
                    self.assertEqual(payload['max_tokens'], 8192)
                    if model == 'nano':
                        self.assertNotIn('response_format', payload)
                        self.assertEqual(payload['tool_choice'], 'auto')
                        self.assertEqual(payload['tools'][0]['function']['name'], 'submit_action')
                        self.assertTrue(payload['tools'][0]['function']['strict'])
                    else:
                        self.assertNotIn('tools', payload)
                        self.assertEqual(payload['response_format']['type'], 'json_schema')
                    self.assertEqual(payload['reasoning_effort'], effort)

    def test_server_effort_omits_request_field(self):
        adapter = NInferAdapter('http://127.0.0.1:8080/v1', 'nano', '', 10, 0, 256, backend='ninfer')
        with patch('urllib.request.urlopen', return_value=io.BytesIO(b'data: [DONE]\n')) as send:
            adapter.worker_completion([], reasoning_effort='server', on_delta=lambda *_: None)
        self.assertNotIn('reasoning_effort', json.loads(send.call_args.args[0].data))
