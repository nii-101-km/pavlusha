"""Diagnostic codes and safe terminal boundaries for dialog workers."""

import contextlib
import hashlib
import json
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock


from pavlusha_web import dialogs as D
from pavcore import Cancelled
from pavcore.types import OutputLimitReached, StepLimitReached
from pavcore.model_backend import WorkerStreamInterrupted

SECRET = "private-exception-canary"


class FakeJournal:
    def __init__(self, confirmed=False):
        self.finished = ""
        self.question = ""
        self._confirmed = confirmed

    def confirmed_boundary(self, session_id, turn_id):
        return self._confirmed


class FakeChannel:
    def __init__(self):
        self.sent = []
        self.closed = False

    def send_bytes(self, data):
        self.sent.append(json.loads(data.decode()))

    def close(self):
        self.closed = True

    @property
    def terminal(self):
        for msg in reversed(self.sent):
            if msg and msg[0] in ("done", "question", "pending", "error", "stopped"):
                return tuple(msg)
        raise AssertionError(f"no terminal message in {self.sent!r}")


class FakeAgent:
    def __init__(self, journal, chat):
        self.modules = {"journal": journal}
        self.session = types.SimpleNamespace(
            session_id="s1", committed_turn_id=1, request_start=0, pause_controller=None
        )
        self._chat = chat
        self.chat_calls = 0

    def chat(self, message, on_event=None, should_cancel=None):
        self.chat_calls += 1
        self._chat(self, message)


class FakePlan:
    def __init__(self, agent):
        self._agent = agent
        self.options = {}

    @contextlib.contextmanager
    def assemble(self, *a, **k):
        yield self._agent


def _run_turn(chat, *, confirmed=False):
    journal = FakeJournal(confirmed=confirmed)
    agent = FakeAgent(journal, chat)
    plan = FakePlan(agent)
    channel = FakeChannel()
    cancel_event = threading.Event()
    agent.cancel_event = cancel_event
    signals = types.SimpleNamespace(requested=threading.Event(), ready=threading.Event())
    with (
        mock.patch("pavlusha.assembly_config.load_assembly", return_value=(None, {}, plan, "KEY", None)),
        mock.patch.object(D.TaskPanelCollector, "snapshot", return_value={}),
    ):
        D._turn(
            channel,
            "profile",
            "work",
            "dir",
            "original",
            "SECRET_INPUT",
            False,
            cancel_event,
            signals,
            "run1",
        )
    return channel, agent, journal


class TurnPendingTests(unittest.TestCase):
    def test_output_limit_is_not_a_step_limit(self):
        def chat(agent, msg):
            raise OutputLimitReached(SECRET)

        with self.assertLogs(level="WARNING") as cm:
            channel, agent, _ = _run_turn(chat)
        self.assertEqual(channel.terminal, ("pending", ""))
        self.assertEqual(agent.chat_calls, 1)
        self.assertEqual(channel.sent[-2], ["task_panel", {"pending_reason": "output_limit"}])
        self.assertIn("reason=output_limit_unresolved", cm.output[0])
        self.assertNotIn(SECRET, cm.output[0])

    def test_step_limit_without_boundary_is_pending_once(self):
        def chat(agent, msg):
            raise StepLimitReached(SECRET)

        with self.assertLogs(level="WARNING") as cm:
            channel, agent, _ = _run_turn(chat, confirmed=False)
        self.assertEqual(channel.terminal, ("pending", ""))
        self.assertEqual(agent.chat_calls, 1)
        text = "\n".join(r.getMessage() for r in cm.records)
        self.assertEqual(channel.sent[-2], ["task_panel", {"pending_reason": "step_limit"}])
        self.assertIn("reason=step_limit_unresolved", text)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("SECRET_INPUT", text)

    def test_step_limit_with_confirmed_finished_is_done(self):
        def chat(agent, msg):
            agent.modules["journal"].finished = "final"
            raise StepLimitReached(SECRET)

        with self.assertNoLogs(level="WARNING"):
            channel, agent, _ = _run_turn(chat, confirmed=True)
        self.assertEqual(channel.terminal, ("done", "final"))
        self.assertEqual(agent.chat_calls, 1)

    def test_stream_interrupted_without_cancel_is_pending(self):
        def chat(agent, msg):
            raise WorkerStreamInterrupted(SECRET)

        with self.assertLogs(level="WARNING") as cm:
            channel, _, _ = _run_turn(chat)
        self.assertEqual(channel.terminal, ("pending", ""))
        self.assertIn(
            "reason=stream_interrupted_unresolved", "\n".join(r.getMessage() for r in cm.records)
        )

    def test_stream_interrupted_cancelled_at_boundary_is_stopped(self):
        def chat(agent, msg):
            agent.cancel_event.set()
            raise WorkerStreamInterrupted(SECRET)

        with self.assertNoLogs(level="WARNING"):
            channel, _, _ = _run_turn(chat, confirmed=True)
        self.assertEqual(channel.terminal, ("stopped", ""))

    def test_cancelled_without_boundary_is_pending(self):
        # Cancelled raised before any cancel signal / confirmed boundary.
        def chat(agent, msg):
            raise Cancelled(SECRET)

        with self.assertLogs(level="WARNING") as cm:
            channel, _, _ = _run_turn(chat)
        self.assertEqual(channel.terminal, ("pending", ""))
        self.assertIn("reason=cancel_unresolved", "\n".join(r.getMessage() for r in cm.records))

    def test_worker_exception_after_start_is_pending_no_secret(self):
        def chat(agent, msg):
            raise RuntimeError(f"boom {SECRET}")

        with self.assertLogs(level="WARNING") as cm:
            channel, agent, _ = _run_turn(chat)
        self.assertEqual(channel.terminal, ("pending", ""))
        self.assertEqual(agent.chat_calls, 1)
        text = "\n".join(r.getMessage() for r in cm.records)
        self.assertIn("reason=worker_exception_pending", text)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("RuntimeError", text)

    def test_missing_terminal_response_is_pending(self):
        def chat(agent, msg):
            pass  # returns normally, journal has no terminal

        with self.assertLogs(level="WARNING") as cm:
            channel, _, _ = _run_turn(chat)
        self.assertEqual(channel.terminal, ("pending", ""))
        self.assertIn("reason=missing_terminal_response", "\n".join(r.getMessage() for r in cm.records))

    def test_done_and_question_boundaries_preserved(self):
        def done(agent, msg):
            agent.modules["journal"].finished = "answer"

        with self.assertNoLogs(level="WARNING"):
            self.assertEqual(_run_turn(done)[0].terminal, ("done", "answer"))

        def question(agent, msg):
            agent.modules["journal"].question = "confirm?"

        with self.assertNoLogs(level="WARNING"):
            self.assertEqual(_run_turn(question)[0].terminal, ("question", "confirm?"))


class ExecutePendingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.work = root / "work"
        self.work.mkdir()
        self.config = root / "profile.json"
        self.config.write_text("{}")
        self.key, self.run_id = "a" * 32, "b" * 32

    def _service(self, runner):
        svc = object.__new__(D.Dialogs)
        svc.lock = threading.RLock()
        svc.active = {self.key: "queued"}
        svc._active_run = {self.key: self.run_id}
        svc._cancel_events = {}
        svc._controls = {}
        svc.closed = False
        svc._default_runner = False
        svc.runner = runner
        svc.sleep = None

        class Store:
            def __init__(s):
                s.finished = []

            def session(s, k, r):
                return ("sess1", "original", "message")

            def finish(s, k, r, text, state):
                s.finished.append((k, r, text, state))

        class Launcher:
            data_dir = root_state = Path(self.tmp.name) / "state"
            sessions = data_dir / "sessions"

            def validate(self, data, require_task=False):
                return {
                    "workdir": str(self.work),
                    "config": str(self.config),
                    "modules": ["finish"],
                    "task": "first",
                }

            def prepare_config(self, settings, dest):
                return self.config

        Launcher.work = self.work
        Launcher.config = self.config
        svc.store = Store()
        svc.launcher = Launcher()
        return svc

    def _settings(self):
        return {
            "workdir": str(self.work),
            "config": str(self.config),
            "modules": ["finish"],
            "digest": hashlib.sha256(self.config.read_bytes()).hexdigest(),
        }

    def test_invalid_runner_result_is_pending_once(self):
        calls = []

        def runner(*a, **k):
            calls.append(a)
            return ("bogus", SECRET)

        svc = self._service(runner)
        with self.assertLogs(level="WARNING") as cm:
            svc._execute(self.key, self.run_id, self._settings())
        self.assertEqual(len(calls), 1)
        self.assertEqual(svc.store.finished, [(self.key, self.run_id, "", "pending")])
        self.assertIn("reason=invalid_runner_result", "\n".join(r.getMessage() for r in cm.records))
        self.assertNotIn(SECRET, "\n".join(r.getMessage() for r in cm.records))

    def test_runner_exception_is_pending_no_secret(self):
        def runner(*a, **k):
            raise RuntimeError(SECRET)

        svc = self._service(runner)
        with self.assertLogs(level="WARNING") as cm:
            svc._execute(self.key, self.run_id, self._settings())
        self.assertEqual(svc.store.finished, [(self.key, self.run_id, "", "pending")])
        self.assertIn("reason=runner_exception", "\n".join(r.getMessage() for r in cm.records))
        self.assertNotIn(SECRET, "\n".join(r.getMessage() for r in cm.records))

    def test_stopped_without_cancel_is_pending(self):
        svc = self._service(lambda *a, **k: ("stopped", ""))
        with self.assertLogs(level="WARNING") as cm:
            svc._execute(self.key, self.run_id, self._settings())
        self.assertEqual(svc.store.finished, [(self.key, self.run_id, "", "pending")])
        self.assertIn("reason=stopped_without_cancel", "\n".join(r.getMessage() for r in cm.records))

    def test_done_preserved(self):
        svc = self._service(lambda *a, **k: ("done", "result"))
        with self.assertNoLogs(level="WARNING"):
            svc._execute(self.key, self.run_id, self._settings())
        self.assertEqual(svc.store.finished, [(self.key, self.run_id, "result", "done")])


if __name__ == "__main__":
    unittest.main()
