import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavcore import ModelModule
from pavcore.types import ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.services.expert import ExpertService

CONFIG = dict(base_url="https://example.invalid/v1", model="advisor", allow_network=True)
ASK = dict(action="ask_expert", question="6*7?", context="selected")
DONE = dict(action="finish", summary="done")
CHAT = {
    "choices": [{"message": {"content": "42", "reasoning_content": "private"}}],
    "usage": {"prompt_tokens": 12, "completion_tokens": 3},
}


class ExpertTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        connection = patch("http.client.HTTPSConnection")
        self.addCleanup(connection.stop)
        self.connect = connection.start()
        self.conn = self.connect.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = json.dumps(CHAT).encode()

    def agent(self, *steps, config=CONFIG, **options):
        self.steps = iter(steps)
        return assemble(
            ModelModule(self),
            self.work,
            self.root / "session",
            "unrelated task",
            project=False,
            expert_config=config,
            **options,
        )

    def worker_completion(self, messages, **options):
        return ProviderTurn(json.dumps(next(self.steps)), "private", "stop")

    def test_chat_and_budget_on_resume(self):
        path = self.root / "expert.json"
        path.write_text(json.dumps(dict(CONFIG, max_calls=1)))
        with self.agent(ASK, config=path) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("unrelated task")
            first = agent.session.read_history()[0]["result"]["value"]
            self.assertEqual((first["answer"], first["completion_tokens"]), ("42", 3))
            self.assertNotIn("private", str(first))
        with self.agent(ASK, DONE, config=path, resume=True) as agent:
            agent.chat("continue")
            self.assertEqual(
                agent.session.read_history()[1]["result"]["value"]["error"], "expert_call_limit"
            )
        self.conn.request.assert_called_once()
        method, route, data, headers = self.conn.request.call_args.args
        self.assertEqual((method, route), ("POST", "/v1/chat/completions"))
        self.assertNotIn("Authorization", headers)
        body = json.loads(data)
        self.assertNotIn("tools", body)
        self.assertEqual([x["content"] for x in body["messages"][1:]], ["6*7?", "selected"])
        self.assertNotIn("unrelated task", str(body))

    def test_network_separate(self):
        with self.agent(ASK, DONE, config=dict(CONFIG, allow_network=False), network=True) as agent:
            agent.chat("test")
            self.assertEqual(
                agent.session.read_history()[0]["result"]["value"]["error"], "network_not_granted"
            )
        self.connect.assert_not_called()
        with self.agent(config=None, resume=True) as agent:
            self.assertNotIn("expert", agent.modules)

    def test_perplexity(self):
        self.response.read.return_value = json.dumps(
            {
                "status": "completed",
                "output": [
                    {"type": "reasoning", "text": "hidden"},
                    {
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "42"}],
                    },
                ],
                "usage": {"input_tokens": 18, "output_tokens": 6},
            }
        ).encode()
        service = ExpertService(
            dict(CONFIG, transport="perplexity-agent", reasoning_effort="low"), self.work
        )
        for context in ("", "details"):
            result = service.ask("question", context)
            self.assertEqual((result["answer"], result["prompt_tokens"]), ("42", 18))
            _, route, data, _ = self.conn.request.call_args.args
            self.assertEqual(route, "/v1/agent")
            body = json.loads(data)
            self.assertEqual(len(body["input"]), 2 if context else 1)
            self.assertEqual(body["reasoning"], dict(effort="low"))

    @patch.dict(os.environ, TEST_EXPERT_TOKEN="test-secret")
    def test_redaction(self):
        self.response.read.return_value = json.dumps(CHAT).replace("42", "test-secret").encode()
        service = ExpertService(dict(CONFIG, api_key_env="TEST_EXPERT_TOKEN"), self.work)
        result = service.ask("question test-secret", "test-secret")
        self.assertEqual(result["answer"], "[REDACTED]")
        _, _, data, headers = self.conn.request.call_args.args
        self.assertNotIn(b"test-secret", data)
        self.assertEqual(headers["Authorization"], "Bearer test-secret")

    def test_failures_count(self):
        service = ExpertService(dict(CONFIG, max_calls=3), self.work)
        self.response.status = 302
        self.assertEqual(service.ask("q", "")["http_status"], 302)
        self.response.read.assert_not_called()
        self.response.status = 200
        self.response.read.return_value = b"not JSON"
        self.assertEqual(service.ask("q", "")["error"], "expert_malformed_response")
        self.conn.request.side_effect = TimeoutError("secret")
        result = service.ask("q", "")
        self.assertEqual(result["error"], "expert_timeout")
        self.assertNotIn("secret", str(result))
        self.assertEqual(service.ask("q", "")["error"], "expert_call_limit")
        self.assertEqual(self.conn.close.call_count, 3)

    def test_validation(self):
        for config in (
            dict(base_url="file:///tmp/x"),
            dict(base_url="https://user:pass@example.com"),
            dict(api_key="secret"),
            dict(timeout=False),
            dict(max_calls=-1),
            dict(allow_network=1),
        ):
            with self.assertRaises(ValueError):
                ExpertService({**CONFIG, **config}, self.work)
        path = self.work / "expert.json"
        path.write_text(json.dumps(CONFIG))
        with self.assertRaises(ValueError):
            ExpertService(path, self.work)
