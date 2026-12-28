"""Generation recovery with synthetic model and backend failures."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavcore import ModelModule
from pavcore.model_backend import ProviderContextOverflow, WorkerStreamInterrupted
from pavcore.types import AgentError, OutputLimitReached, ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.services.journal import Journal
from pavlusha.services.reasoning_loop import (
    ReasoningGuard,
    ReasoningLoopDetector,
    RepeatedReasoning,
)
from pavlusha.services.results import ShellResult
from pavlusha.services.sandbox import Capabilities
from pavlusha.services.signals import PauseController
from pavlusha.services.turns import Repetition

WRITE = dict(action="shell", command="write once")
FINISH = dict(action="finish", summary="done")
DRAFT_MARKER = "SYNTH_DRAFT_MARKER_7f3a"
REASONING_MARKER = "SYNTH_REASONING_MARKER_9c1e"


class Backend:
    capabilities = Capabilities("Example", "workspace")

    def __init__(self):
        self.commands = []
        self.fail_with = None
        self.on_run = None

    def start(self, workdir, access):
        pass

    def close(self):
        pass

    def run(self, command, **options):
        self.commands.append(command)
        if self.on_run:
            self.on_run(command)
        if self.fail_with is not None:
            raise self.fail_with
        return ShellResult(command, False, 0, False, "unique output", "", 0, 13, 0)


class StubTerminal:
    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    def read_message(self, prompt, *, require_message=False):
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else ""


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.session = self.root / "session"
        self.backend = Backend()
        self.steps = iter(())
        self.requests = []
        self.controller = None
        self.terminal = None

    def agent(self, *steps, **options):
        self.steps = iter(steps)
        options.setdefault("project", False)
        agent = assemble(
            ModelModule(self),
            self.work,
            self.session,
            "original task",
            backend=self.backend,
            **options,
        )
        if self.controller is not None:
            agent.session.pause_controller = self.controller
        return agent

    def worker_completion(self, messages, **options):
        self.requests.append(str(messages))
        step = next(self.steps)
        if callable(step):
            step = step(options)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, ProviderTurn):
            return step
        return ProviderTurn(json.dumps(step), REASONING_MARKER, "stop")

    def snapshot(self):
        return json.loads((self.session / "session.json").read_text(encoding="utf-8"))

    def snapshot_bytes(self):
        return (self.session / "session.json").read_bytes()


class CurrentBehaviorTests(Base):
    def test_connection_break_before_action_leaves_no_pending_or_draft(self):
        def first(options):
            if options.get("on_delta"):
                options["on_delta"]("reasoning", DRAFT_MARKER)
                options["on_delta"]("content", DRAFT_MARKER)
            raise WorkerStreamInterrupted(None)

        with self.agent(first, project=False) as agent:
            with self.assertRaises(WorkerStreamInterrupted):
                agent.chat("original task")
            self.assertEqual(agent.session.read_history(), [])
        self.assertEqual(self.backend.commands, [])
        state = self.snapshot()["state"]
        self.assertIsNone(state["pending"])
        self.assertEqual(state["history"], [])
        self.assertNotIn(DRAFT_MARKER, self.snapshot_bytes().decode("utf-8"))
        with self.agent(FINISH, project=False, resume=True) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(self.backend.commands, [])

    def test_provider_error_before_action_is_not_dispatched(self):
        with self.agent(TimeoutError("model timeout"), project=False) as agent:
            with self.assertRaises(TimeoutError):
                agent.chat("original task")
        self.assertEqual(self.backend.commands, [])
        self.assertIsNone(self.snapshot()["state"]["pending"])
        with self.agent(FINISH, project=False, resume=True) as agent:
            self.assertEqual(agent.chat("original task"), "done")

    def test_length_limited_partial_action_is_discarded(self):
        partial = ProviderTurn(json.dumps(WRITE), DRAFT_MARKER, "length")
        with self.agent(partial, partial, project=False) as agent:
            with self.assertRaises(OutputLimitReached):
                agent.chat("original task")
            self.assertEqual(agent.session.read_history(), [])
        self.assertEqual(self.backend.commands, [])
        self.assertNotIn(DRAFT_MARKER, self.snapshot_bytes().decode("utf-8"))
        with self.agent(FINISH, project=False, resume=True) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(self.backend.commands, [])

    def test_context_overflow_after_commit_recovers_once(self):
        with self.agent(WRITE, ProviderContextOverflow("overflow"), FINISH, project=False) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(self.backend.commands, ["write once"])

    def test_urgent_during_generation_discards_draft_no_dispatch(self):
        self.terminal = StubTerminal([""])
        self.controller = PauseController(self.terminal)

        def first(options):
            if options.get("on_delta"):
                options["on_delta"]("reasoning", DRAFT_MARKER)
            self.controller.request_urgent()
            return WRITE

        with self.agent(first, FINISH) as agent:
            self.assertEqual(agent.chat("original task"), "done")
            self.assertEqual(
                [t["action"] for t in agent.session.read_history() if t["action"]],
                [FINISH],
            )
        self.assertEqual(self.backend.commands, [])
        self.assertEqual(len(self.terminal.prompts), 1)
        self.assertNotIn(DRAFT_MARKER, self.requests[-1])
        self.assertNotIn(DRAFT_MARKER, self.snapshot_bytes().decode("utf-8"))

    def test_urgent_during_tool_executes_once(self):
        self.controller = PauseController(StubTerminal(["changed"]))
        self.backend.on_run = lambda cmd: self.controller.request_urgent()
        with self.agent(WRITE, FINISH) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(self.backend.commands, ["write once"])

    def test_reasoning_loop_detector_confirms_repetition(self):
        detector = ReasoningLoopDetector(window_words=8, stride_words=4, min_lag_words=8)
        phrase = "alpha beta gamma delta epsilon zeta eta theta " * 30
        detector.feed(phrase)
        self.assertIsNotNone(detector.confirmation)
        self.assertTrue(detector.confirmation.confirmed)

    def test_reasoning_guard_retries_then_stops_without_storing_text(self):
        repeated = "alpha beta gamma delta epsilon zeta eta theta " * 30

        class FakeModel:
            def worker_completion(self, messages, on_delta=None, **options):
                return ProviderTurn('{"action": "finish"}', repeated, "stop")

        class FakeSession:
            committed_turn_id = 0
            observe = None

        class FakeJournal:
            def __init__(self):
                self.records = []

            def record_reasoning_loop(self, data):
                self.records.append(data)

        journal = FakeJournal()
        guard = ReasoningGuard(
            max_interruptions=2,
            reasoning_window_words=8,
            reasoning_stride_words=4,
            reasoning_min_lag_words=8,
        )
        guard.start({"model": FakeModel(), "session": FakeSession(), "journal": journal})
        with self.assertRaises(RepeatedReasoning):
            guard.worker_completion([])
        with self.assertRaises(RepeatedReasoning):
            guard.worker_completion([])
        with self.assertRaisesRegex(AgentError, "Retry limit"):
            guard.worker_completion([])
        self.assertEqual(len(journal.records), 3)
        for record in journal.records:
            self.assertNotIn("alpha beta", json.dumps(record))
            self.assertIn("word_count", record)

    def test_repetition_single_action_adds_no_warning(self):
        repetition = Repetition()
        repetition.committed({"turn_id": 1, "action": WRITE, "result": {"value": {}}})
        messages = []
        self.assertEqual(repetition.prepare_turn(["tool"], messages), ["tool"])
        self.assertEqual(messages, [])

    def test_failure_during_action_persists_pending_and_blocks_resume(self):
        self.backend.fail_with = RuntimeError("tool crashed")
        with self.agent(WRITE, project=False) as agent:
            with self.assertRaisesRegex(RuntimeError, "tool crashed"):
                agent.chat("original task")
        self.assertEqual(self.backend.commands, ["write once"])
        record = self.snapshot()
        self.assertEqual(record["state"]["pending"], WRITE)
        self.assertEqual(record["state"]["turn_id"], 0)
        before = self.snapshot_bytes()
        with self.assertRaisesRegex(AgentError, "Uncertain"):
            self.agent(FINISH, project=False, resume=True)
        self.assertEqual(self.backend.commands, ["write once"])
        self.assertEqual(self.snapshot_bytes(), before)

    def test_hand_edited_pending_is_refused_without_model_call(self):
        with self.agent(WRITE, FINISH, project=False) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        record = self.snapshot()
        record["state"]["pending"] = WRITE
        (self.session / "session.json").write_text(json.dumps(record), encoding="utf-8")
        calls_before = len(self.requests)
        with self.assertRaisesRegex(AgentError, "Uncertain"):
            self.agent(FINISH, project=False, resume=True)
        self.assertEqual(len(self.requests), calls_before)
        self.assertEqual(self.backend.commands, ["write once"])

    def test_crash_after_write_before_publish_does_not_reexecute(self):
        original_publish = Journal.publish
        calls = {"n": 0}

        def crash_once(self_journal, turn):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("crash after _write, before publish")
            return original_publish(self_journal, turn)

        with patch.object(Journal, "publish", crash_once):
            with self.agent(WRITE, project=False) as agent:
                with self.assertRaisesRegex(RuntimeError, "crash after _write"):
                    agent.chat("original task")
        self.assertEqual(self.backend.commands, ["write once"])
        record = self.snapshot()
        self.assertIsNone(record["state"]["pending"])
        self.assertEqual(record["state"]["turn_id"], 1)
        with self.agent(FINISH, project=False, resume=True) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(self.backend.commands, ["write once"])
