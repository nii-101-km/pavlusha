"""NInfer transport contracts that can be checked without a model or GPU."""
import io
import json
import unittest
import urllib.error
from unittest.mock import patch

from pavlusha_agent.adapters import ChatProvider, NInferAdapter
from pavlusha_agent.assembly_config import load_assembly
from pavlusha_agent.core import AgentError
from pavlusha_agent.model_backend import ProviderContextOverflow, ProviderUnsupported


class NInferAdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = ChatProvider('http://127.0.0.1:8080/v1', 'inkling-test', '', 10, .1, 256,
                                    backend='ninfer')

    def test_strict_action_tool_stream_preserves_usage_and_returns_one_action(self):
        self.adapter.strict_action_tool = True
        schema = {"type": "json_schema", "json_schema": {"name": "worker_action", "strict": True,
                  "schema": {"type": "object", "minProperties": 1}}}
        deltas = [
            {"reasoning_content": "check"},
            {"tool_calls": [{"index": 0, "type": "function",
                             "function": {"name": "submit_action", "arguments": '{"action":'}}]},
            {"tool_calls": [{"index": 0, "function": {"arguments": '"finish"}'}}]},
        ]
        chunks = [{"choices": [{"delta": d}]} for d in deltas]
        chunks.append({"choices": [{"delta": {}, "finish_reason": "tool_calls"}],
                       "usage": {"completion_tokens_details": {"reasoning_tokens": 9}}})
        wire = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n"
        with patch("urllib.request.urlopen", return_value=io.BytesIO(wire.encode())) as send:
            turn = self.adapter.worker_completion([], response_format=schema, reasoning_effort="high", on_delta=lambda *args: None)
        body = json.loads(send.call_args.args[0].data)
        self.assertNotIn("response_format", body)
        self.assertEqual(body["reasoning_effort"], "high")
        self.assertEqual(body["tool_choice"], "auto")
        fn = body["tools"][0]["function"]
        self.assertTrue(fn["strict"])
        self.assertEqual(fn["name"], "submit_action")
        self.assertEqual(fn["parameters"], {"type": "object"})
        self.assertIn("minProperties", schema["json_schema"]["schema"])
        self.assertEqual((turn.content, turn.finish_reason, turn.tool_calls), ('{"action":"finish"}', "stop", []))
        self.assertEqual((turn.reasoning_content, turn.reasoning_tokens), ("check", 9))

    def test_action_history_preserves_reasoning_and_pairs_results(self):
        action = '{"action":"read_file","path":"stock.txt"}'
        history = [{"role": "user", "content": "read stock"},
                   {"role": "assistant", "content": action, "reasoning_content": "check"},
                   {"role": "user", "content": 'RESULT:\n{"qty":5}'},
                   {"role": "assistant", "content": "Done"},
                   {"role": "user", "content": 'RESULT:\n{"qty":6}'}]
        converted = self.adapter._action_history(history)
        call = converted[1]["tool_calls"][0]
        self.assertEqual(call["function"], {"name": "submit_action", "arguments": action})
        self.assertEqual(converted[1]["reasoning_content"], "check")
        self.assertEqual(converted[2], dict(role="tool", tool_call_id=call["id"], content='{"qty":5}'))
        self.assertEqual(converted[3:], history[3:])
        self.assertEqual(history[1]["content"], action)
        self.assertEqual(history[2]["role"], "user")

    def test_strict_action_tool_rejects_ambiguous_or_incomplete_calls(self):
        self.adapter.strict_action_tool = True
        fmt = {"type": "json_schema", "json_schema": {"name": "worker_action", "schema": {}}}
        call = {"type": "function", "function": {"name": "submit_action", "arguments": "{}"}}
        for calls, text, reason in (([dict(call, function={"name": "submit_action", "arguments": '{}{}'})], "", "tool_calls"),
                                    ([], "{}", "stop"), ([call, call], "", "tool_calls"),
                                    ([call], "extra", "tool_calls"), ([call], "", "length"),
                                    ([dict(call, function={"name": "shell", "arguments": "{}"})], "", "tool_calls")):
            reply = {"choices": [{"message": {"content": text, "tool_calls": calls}, "finish_reason": reason}]}
            with self.subTest(reply=reply), patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(reply).encode())):
                with self.assertRaises(AgentError):
                    self.adapter.worker_completion([], response_format=fmt)

    def test_existing_reasoning_history_uses_assistant_field(self):
        history = [
            {'role': 'user', 'content': 'TASK:\nExample'},
            {'role': 'user', 'content': 'WORKER REASONING (working hypotheses):\nthink'},
            {'role': 'assistant', 'content': '{"action":"shell"}'},
            {'role': 'user', 'content': 'RESULT:\n{"ok":true}'},
        ]
        prepared = self.adapter.prepare_messages(history)
        self.assertEqual(prepared[1], {'role': 'assistant', 'content': '{"action":"shell"}',
                                       'reasoning_content': 'think'})
        self.assertEqual(prepared[2], history[3])
        self.assertEqual(history[1]['role'], 'user')
        self.assertEqual(self.adapter.prepare_messages(prepared), prepared)
        self.assertEqual(self.adapter.prepare_messages(history[:2]), history[:2])

    def test_schema_compatibility_keeps_original_and_property_names(self):
        original = {'json_schema': {'schema': {'type': 'object', 'minProperties': 1,
                    'properties': {'minProperties': {'type': 'array', 'uniqueItems': True}}}}}
        converted = NInferAdapter._compatible_format(original)
        self.assertEqual(original['json_schema']['schema']['minProperties'], 1)
        self.assertNotIn('minProperties', converted['json_schema']['schema'])
        self.assertEqual(converted['json_schema']['schema']['properties']['minProperties'], {'type': 'array'})

    def test_selection_and_example_configuration(self):
        self.assertIsInstance(self.adapter, NInferAdapter)
        self.assertFalse(self.adapter.live_content_deltas)
        args = load_assembly('examples/inkling.ninfer.config.json', workdir='/tmp/work',
                             session_dir='/tmp/session', task='example')
        self.assertEqual(args.backend, 'ninfer')
        self.assertIsNone(args.llama_server_config)
        self.assertGreater(args.worker_context_budget, 0)

    def test_streamed_schema_reasoning_and_usage(self):
        schema = {'type': 'json_schema', 'json_schema': {'name': 'action', 'strict': True,
                  'schema': {'type': 'object', 'properties': {'action': {'const': 'finish'}},
                             'required': ['action'], 'additionalProperties': False}}}
        chunks = [
            {'model': 'inkling-test', 'choices': [{'delta': {'reasoning_content': 'think'}, 'finish_reason': None}]},
            {'model': 'inkling-test', 'choices': [{'delta': {'content': '{"action":"finish"}'}, 'finish_reason': None}]},
            {'model': 'inkling-test', 'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
            {'model': 'inkling-test', 'choices': [], 'usage': {'prompt_tokens': 14, 'completion_tokens': 5}},
        ]
        wire = ''.join('data: '+json.dumps(chunk)+'\n\n' for chunk in chunks)+'data: [DONE]\n\n'
        observed = []
        with patch('urllib.request.urlopen', return_value=io.BytesIO(wire.encode())) as request:
            out = self.adapter.worker_completion([{'role': 'user', 'content': 'task'},
                {'role': 'user', 'content': 'WORKER REASONING (working hypotheses):\nearlier'},
                {'role': 'assistant', 'content': '{"action":"shell"}'}],
                response_format=schema, reasoning_effort='medium', on_delta=lambda *x: observed.append(x))
        payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(payload['response_format'], schema)
        self.assertEqual(payload['reasoning_effort'], 'medium')
        self.assertEqual(payload['messages'][1]['reasoning_content'], 'earlier')
        self.assertEqual(payload['messages'][1]['role'], 'assistant')
        self.assertTrue(payload['stream_options']['include_usage'])
        self.assertEqual((out.content, out.reasoning_content), ('{"action":"finish"}', 'think'))
        self.assertEqual((out.prompt_tokens, out.completion_tokens), (14, 5))
        self.assertEqual(observed, [('reasoning', 'think'), ('content', '{"action":"finish"}')])

    def test_context_discovery_requires_single_model(self):
        def response(models):
            return [io.BytesIO(json.dumps({'data': [{'id': m} for m in models]}).encode()),
                    io.BytesIO(b'{"default_generation_settings":{"n_ctx":110000}}')]
        with patch('urllib.request.urlopen', side_effect=response(['inkling-test'])):
            self.assertEqual(self.adapter.discover_context_length(), 110000)
        with patch('urllib.request.urlopen', side_effect=response(['inkling-test', 'other'])):
            with self.assertRaises(AgentError): self.adapter.discover_context_length()

    def test_documented_overflow_and_unrelated_400(self):
        def err(code):
            return urllib.error.HTTPError('http://local', 400, 'Bad Request', {},
                io.BytesIO(json.dumps({'error': {'code': code, 'message': 'bad input'}}).encode()))
        with patch('urllib.request.urlopen', side_effect=err('context_length_exceeded')):
            with self.assertRaises(ProviderContextOverflow):
                self.adapter.worker_completion([{'role': 'user', 'content': 'x'}])
        with patch('urllib.request.urlopen', side_effect=err('vision_disabled')):
            with self.assertRaises(AgentError) as raised:
                self.adapter.worker_completion([{'role': 'user', 'content': 'x'}])
            self.assertNotIsInstance(raised.exception, ProviderContextOverflow)

    def test_attached_server_cannot_be_released_or_owned(self):
        with self.assertRaises(ProviderUnsupported): self.adapter.released_worker()
        with self.assertRaises(AgentError):
            ChatProvider('http://127.0.0.1:8080/v1', 'inkling-test', '', 10, .1, 256,
                         backend='ninfer', llama_server=object())

    def test_mismatched_model_is_rejected(self):
        response = {'model': 'different', 'choices': [{'message': {'content': 'ok'}, 'finish_reason': 'stop'}]}
        with patch('urllib.request.urlopen', return_value=io.BytesIO(json.dumps(response).encode())):
            with self.assertRaises(AgentError):
                self.adapter.worker_completion([{'role': 'user', 'content': 'x'}])


if __name__ == '__main__': unittest.main()

class NInferSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.adapter = ChatProvider('http://local/v1', 'model', 'key', 10, .1, 30, backend='ninfer')
        self.adapter.ninfer_snapshots = True
        self.digest = '0123456789abcdef'

    def response(self, obj):
        return io.BytesIO(json.dumps(obj).encode())

    def worker(self, stream=False):
        chunk = {'model':'model', 'id_slot':2, 'session_digest':self.digest,
                 'choices':[{'message':{'content':'ok'}, 'delta':{'content':'ok'}, 'finish_reason':'stop'}]}
        wire = ('data: '+json.dumps(chunk)+'\n\ndata: [DONE]\n\n').encode() if stream else json.dumps(chunk).encode()
        with patch('urllib.request.urlopen', return_value=io.BytesIO(wire)):
            self.adapter.worker_completion([{'role':'user','content':'hello'}],
                                           **({'on_delta':lambda *args: None} if stream else {}))

    def test_save_restore_from_worker_response(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                self.worker(stream)
                requests = []
                def call(req, timeout):
                    requests.append(req)
                    if req.full_url.endswith('/models'):
                        return self.response({'data':[{'id':'model'}]})
                    payload = json.loads(req.data)
                    if 'action=save' in req.full_url:
                        self.assertEqual(payload['if_digest'], self.digest)
                        return self.response({'id_slot':2,'filename':payload['filename'],
                            'session_digest':self.digest,'n_saved':12,'n_written':64})
                    return self.response({'id_slot':2,'filename':payload['filename'],
                        'session_digest':self.digest,'n_restored':12,'n_read':64})
                with patch('urllib.request.urlopen', side_effect=call):
                    snapshot = self.adapter.save_context()
                    self.adapter.restore_context(snapshot)
                self.assertEqual(snapshot.digest, self.digest)
                self.assertEqual(requests[1].get_header('Authorization'), 'Bearer key')

    def test_rejects_stale_slot_disabled_and_wrong_restore(self):
        self.worker()
        with patch('urllib.request.urlopen', side_effect=[self.response({'data':[{'id':'model'}]}),
             urllib.error.HTTPError('http://local',409,'conflict',{},io.BytesIO())]):
            with self.assertRaises(AgentError): self.adapter.save_context()
        with patch('urllib.request.urlopen', side_effect=[self.response({'data':[{'id':'model'}]}),
             urllib.error.HTTPError('http://local',501,'disabled',{},io.BytesIO())]):
            with self.assertRaises(ProviderUnsupported): self.adapter.save_context()
        from pavlusha_agent.adapters.ninfer import NInferSnapshot
        snap = NInferSnapshot(2,self.digest,'keep.bin',12,64)
        with patch('urllib.request.urlopen', return_value=self.response({'id_slot':2,'filename':'keep.bin',
                   'session_digest':self.digest,'n_restored':11,'n_read':64})):
            with self.assertRaisesRegex(AgentError,'retained'): self.adapter.restore_context(snap)
        self.assertEqual(self.adapter.context_snapshot_reference(snap), 'keep.bin')

    def test_worker_failure_invalidates_old_identity_and_router_is_rejected(self):
        self.worker()
        with patch('urllib.request.urlopen', side_effect=OSError('offline')):
            with self.assertRaises(AgentError): self.adapter.worker_completion([])
        with self.assertRaises(ProviderUnsupported): self.adapter.save_context()
        self.worker()
        with patch('urllib.request.urlopen', return_value=self.response({'data':[{'id':'model'},{'id':'other'}]})):
            with self.assertRaises(ProviderUnsupported): self.adapter.save_context()
