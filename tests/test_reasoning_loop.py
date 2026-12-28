import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavcore import ModelConfig, ModelModule
from pavcore.model_backend import WorkerStreamInterrupted
from pavcore.types import AgentError, ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.services.reasoning_loop import ReasoningLoopDetector

SMALL = dict(reasoning_window_words=8, reasoning_stride_words=4, reasoning_min_lag_words=8)
REPEAT = "альфа бета гамма дельта " * 5
DANGER = json.dumps(dict(action="shell", command="touch unwanted"))
DONE = json.dumps(dict(action="finish", summary="done"))


class LoopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.session = self.root / "session"
        self.requests = []

    def agent(self, model=None, settings=SMALL):
        return assemble(
            model or ModelModule(self),
            self.work,
            self.session,
            "task",
            project=False,
            reasoning_loop=settings,
        )

    def worker_completion(self, messages, **options):
        self.requests.append(messages)
        return next(self.responses)

    def test_sse_discards_action(self):
        def event(**delta):
            return "data: " + json.dumps({"choices": [{"delta": delta}]}) + "\n\n"

        stream = io.BytesIO(
            (
                event(content=DANGER)
                + "".join(event(reasoning_content=c) for c in REPEAT)
                + "data: invalid after interruption\n"
            ).encode()
        )
        retry = io.BytesIO((event(content=DONE) + "data: [DONE]\n").encode())
        model = ModelConfig.preset("glimmer-task").build()
        with (
            patch("urllib.request.urlopen", side_effect=[stream, retry]) as endpoint,
            self.agent(model) as agent,
        ):
            self.assertEqual(agent.chat("important correction"), "done")
            self.assertTrue(stream.closed)
            messages = json.loads(endpoint.call_args.args[0].data)["messages"]
            self.assertIn("REASONING RECOVERY", str(messages))
            self.assertIn("important correction", str(messages))
            self.assertNotIn("альфа", str(messages))
            self.assertNotIn("unwanted", str(messages))
            self.assertEqual(agent.session.read_history()[0]["action"]["action"], "finish")
        self.assertFalse((self.work / "unwanted").exists())
        self.assertNotIn("unwanted", (self.session / "session.json").read_text())

    def test_budget_and_events(self):
        self.responses = iter([ProviderTurn(DANGER, REPEAT, "stop")] * 3)
        events = []
        with self.agent() as agent:
            with self.assertRaisesRegex(AgentError, "Retry limit"):
                agent.chat("test", on_event=lambda name, data: events.append((name, data)))
            self.assertFalse(agent.session.read_history())
        self.assertEqual([x["retry"] for n, x in events if n == "reasoning_loop"], [True, True, False])
        log = (self.session / "reasoning-loops.jsonl").read_text()
        self.assertEqual(len(log.splitlines()), 3)
        self.assertNotIn("альфа", log)
        self.assertFalse((self.work / "unwanted").exists())

    def test_unrelated_interruption(self):
        with (
            self.agent() as agent,
            patch.object(
                self, "worker_completion", side_effect=WorkerStreamInterrupted(None)
            ) as provider,
        ):
            with self.assertRaises(WorkerStreamInterrupted):
                agent.chat("test")
            self.assertEqual(provider.call_count, 1)

    def test_disabled(self):
        self.responses = iter([ProviderTurn(DONE, REPEAT * 100, "stop")])
        with self.agent(settings=False) as agent:
            self.assertEqual(agent.chat("test"), "done")
            self.assertNotIn("reasoning_guard", agent.modules)

    def test_end_of_nonstreaming_response(self):
        self.responses = iter(
            [ProviderTurn(DANGER, REPEAT.strip(), "stop"), ProviderTurn(DONE, "", "stop")]
        )
        with self.agent() as agent:
            self.assertEqual(agent.chat("test"), "done")
        self.assertEqual(len(self.requests), 2)

    def test_fenced_code_and_unique_words(self):
        for marker in ("```", "~~~"):
            d = ReasoningLoopDetector(window_words=8, stride_words=4, min_lag_words=8)
            for c in "text\n" + marker + "python\n" + REPEAT * 20 + "\n" + marker + "\n":
                d.feed(c)
            d.feed(" ".join("word" + str(n) for n in range(120)) + " ")
            self.assertIsNone(d.confirmation)
            d.feed(REPEAT * 2)
            self.assertTrue(d.confirmation)

    def test_default_window_and_no_retry(self):
        self.responses = iter([ProviderTurn(DANGER, REPEAT * 40, "stop")])
        with self.agent(settings={"max_interruptions": 0}) as agent:
            with self.assertRaisesRegex(AgentError, "Retry limit"):
                agent.chat("test")
        signal = json.loads((self.session / "reasoning-loops.jsonl").read_text())
        self.assertEqual(signal["word_count"], 760)
        self.assertEqual(signal["consecutive_matches"], 2)
        self.assertFalse(signal["retry"])

    def test_only_reasoning_is_scanned(self):
        self.responses = iter(
            [ProviderTurn(json.dumps(dict(action="finish", summary=REPEAT)), "", "stop")]
        )
        with self.agent() as agent:
            self.assertEqual(agent.chat("test").strip(), REPEAT.strip())

    def test_invalid_settings(self):
        for key in (*SMALL, "max_interruptions"):
            with self.assertRaises(ValueError):
                self.agent(settings={key: -1})
