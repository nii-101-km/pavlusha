"""Interruption and recovery at the boundaries of the single-snapshot journal."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavcore import ModelModule
from pavcore.model_backend import WorkerStreamInterrupted
from pavcore.types import AgentError, OutputLimitReached, ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.services.journal import Journal
from pavlusha.services.results import ShellResult
from pavlusha.services.sandbox import Capabilities

WRITE = dict(action="shell", command="write once")
FINISH = dict(action="finish", summary="done")


class Backend:
    """Fake backend: records every attempt; can fail during the action."""

    capabilities = Capabilities("Example", "workspace")

    def __init__(self):
        self.commands = []
        self.fail_with = None  # exception raised by run() after recording

    def start(self, workdir, access):
        pass

    def close(self):
        pass

    def run(self, command, **options):
        self.commands.append(command)
        if self.fail_with is not None:
            raise self.fail_with
        return ShellResult(command, False, 0, False, "unique output", "", 0, 13, 0)


class InterruptionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.session = self.root / "session"
        self.backend = Backend()
        self.steps = iter(())

    def agent(self, *steps, **options):
        self.steps = iter(steps)
        return assemble(
            ModelModule(self), self.work, self.session, "original task", backend=self.backend, **options
        )

    def worker_completion(self, messages, **options):
        step = next(self.steps)
        if isinstance(step, Exception):
            raise step
        return ProviderTurn(json.dumps(step), "reasoning", "stop")

    def snapshot(self):
        return json.loads((self.session / "session.json").read_text(encoding="utf-8"))

    # -- before an action -------------------------------------------------

    def test_interruption_before_second_action_preserves_first(self):
        with self.agent(WRITE, WorkerStreamInterrupted(None), project=False) as agent:
            with self.assertRaises(WorkerStreamInterrupted):
                agent.chat("original task")
            self.assertEqual([turn["action"] for turn in agent.session.read_history()], [WRITE])
        self.assertEqual(self.backend.commands, ["write once"])
        self.assertIsNone(self.snapshot()["state"]["pending"])
        with self.agent(FINISH, project=False, resume=True) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(self.backend.commands, ["write once"])

    def test_generation_failure_before_action_leaves_no_pending(self):
        with self.agent(TimeoutError("model timeout"), project=False) as agent:
            with self.assertRaises(TimeoutError):
                agent.chat("original task")
        self.assertEqual(self.backend.commands, [])
        state = self.snapshot()["state"]
        self.assertIsNone(state["pending"])
        self.assertEqual(state["history"], [])
        with self.agent(FINISH, project=False, resume=True) as agent:
            self.assertEqual(agent.chat("original task"), "done")

    # -- during an action -------------------------------------------------

    def test_interruption_during_action_persists_pending_and_blocks_resume(self):
        self.backend.fail_with = KeyboardInterrupt()
        with self.agent(WRITE, project=False) as agent:
            with self.assertRaises(KeyboardInterrupt):
                agent.chat("original task")
        # The action was attempted once; its result is unknown.
        self.assertEqual(self.backend.commands, ["write once"])
        record = self.snapshot()
        self.assertEqual(record["state"]["pending"], WRITE)
        self.assertEqual(record["state"]["turn_id"], 0)
        self.assertEqual(record["state"]["history"], [])
        # Unknown result must never be executed again: resume refuses.
        with self.assertRaisesRegex(AgentError, "Uncertain"):
            self.agent(FINISH, project=False, resume=True)
        self.assertEqual(self.backend.commands, ["write once"])

    def test_pending_snapshot_refused_even_if_hand_edited(self):
        with self.agent(WRITE, project=False) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("original task")
        record = self.snapshot()
        record["state"]["pending"] = WRITE
        (self.session / "session.json").write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(AgentError, "Uncertain"):
            self.agent(FINISH, project=False, resume=True)
        self.assertEqual(self.backend.commands, ["write once"])

    # -- after saving the result ------------------------------------------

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
        # The snapshot already contains the committed turn.
        self.assertEqual(self.backend.commands, ["write once"])
        record = self.snapshot()
        self.assertIsNone(record["state"]["pending"])
        self.assertEqual(record["state"]["turn_id"], 1)
        self.assertEqual(len(record["state"]["history"]), 1)
        # Resume replays the committed turn; the action is not run again.
        with self.agent(FINISH, project=False, resume=True) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(self.backend.commands, ["write once"])

    # -- damaged snapshot ---------------------------------------------------

    def test_truncated_snapshot_is_refused_and_not_rewritten(self):
        with self.agent(WRITE, project=False) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("original task")
        path = self.session / "session.json"
        damaged = path.read_bytes()[: len(path.read_bytes()) // 2]
        path.write_bytes(damaged)
        with self.assertRaisesRegex(AgentError, "Cannot read session snapshot"):
            self.agent(FINISH, project=False, resume=True)
        self.assertEqual(path.read_bytes(), damaged)
        self.assertEqual(self.backend.commands, ["write once"])

    def test_incomplete_or_disordered_journal_never_reaches_listeners(self):
        with self.agent(WRITE, FINISH, project=False) as agent:
            agent.chat("original task")
        path = self.session / "session.json"
        original = path.read_text()
        for damage in (
            "missing_prefix",
            "duplicate",
            "missing_pending",
            "missing_result",
            "bad_messages",
        ):
            with self.subTest(damage=damage):
                record = json.loads(original)
                state = record["state"]
                turns = state["history"]
                if damage == "missing_prefix":
                    turns.pop(0)
                elif damage == "duplicate":
                    turns[-1]["turn_id"] = 1
                elif damage == "missing_pending":
                    del state["pending"]
                elif damage == "missing_result":
                    del turns[0]["result"]
                else:
                    turns[-1]["messages"] = None
                damaged = json.dumps(record)
                path.write_text(damaged)
                with patch.object(Journal, "publish") as publish, self.assertRaises(AgentError):
                    self.agent(FINISH, project=False, resume=True)
                publish.assert_not_called()
                self.assertEqual(path.read_text(), damaged)
        self.assertEqual(self.backend.commands, ["write once"])

    def test_missing_snapshot_is_not_a_new_session(self):
        with self.assertRaisesRegex(AgentError, "Cannot read session snapshot"):
            self.agent(FINISH, project=False, resume=True)
        self.assertFalse((self.session / "session.json").exists())

    def test_corrupt_window_is_refused(self):
        with self.agent(WRITE, project=False) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("original task")
        path = self.session / "session.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record["window"]["after"] = 100
        path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(AgentError, "Invalid working context"):
            self.agent(FINISH, project=False, resume=True)
        self.assertEqual(self.backend.commands, ["write once"])

    def test_identity_mismatch_is_refused(self):
        with self.agent(WRITE, project=False) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("original task")
        with self.assertRaisesRegex(AgentError, "mismatch"):
            assemble(
                ModelModule(self),
                self.work,
                self.session,
                "other task",
                backend=self.backend,
                resume=True,
                project=False,
            )
        self.assertEqual(self.backend.commands, ["write once"])

    # -- repeated launch ----------------------------------------------------

    def test_second_live_launch_is_refused(self):
        with self.agent(FINISH, project=False) as agent:
            with self.assertRaises((BlockingIOError, OSError)):
                self.agent(FINISH, project=False)
            self.assertEqual(agent.chat("original task"), "done")

    def test_resume_without_flag_on_existing_session_is_refused(self):
        with self.agent(FINISH, project=False) as agent:
            agent.chat("original task")
        with self.assertRaisesRegex(AgentError, "Session exists"):
            self.agent(FINISH, project=False)

    def test_repeated_resume_replays_finished_without_reexecution(self):
        with self.agent(WRITE, FINISH, project=False) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        for _ in range(2):
            with self.agent(FINISH, project=False, resume=True) as agent:
                self.assertEqual(agent.modules["journal"].finished, "done")
        self.assertEqual(self.backend.commands, ["write once"])


class InterruptedResponseTests(unittest.TestCase):
    """An interrupted / partial model response must never become a command."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.session = self.root / "session"
        self.backend = Backend()
        self.steps = iter(())

    def agent(self, *steps, **options):
        self.steps = iter(steps)
        return assemble(
            ModelModule(self), self.work, self.session, "original task", backend=self.backend, **options
        )

    def worker_completion(self, messages, **options):
        step = next(self.steps)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, ProviderTurn):
            return step
        return ProviderTurn(json.dumps(step), "reasoning", "stop")

    def test_length_limited_partial_action_is_discarded(self):
        partial = ProviderTurn(json.dumps(WRITE), "reasoning", "length")
        with self.agent(partial, partial, project=False) as agent:
            with self.assertRaises(OutputLimitReached):
                agent.chat("original task")
            self.assertEqual(agent.session.read_history(), [])
        self.assertEqual(self.backend.commands, [])
        with self.agent(FINISH, project=False, resume=True) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(self.backend.commands, [])

    def test_cancelled_response_with_action_is_never_dispatched(self):
        partial = ProviderTurn(json.dumps(WRITE), "reasoning", "stop")
        with self.agent(WorkerStreamInterrupted(partial), project=False) as agent:
            with self.assertRaises(WorkerStreamInterrupted):
                agent.chat("original task")
            self.assertEqual(agent.session.read_history(), [])
        self.assertEqual(self.backend.commands, [])
        with self.agent(FINISH, project=False, resume=True) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(self.backend.commands, [])

    def test_empty_response_is_not_a_command(self):
        with self.agent(ProviderTurn("", "reasoning", "stop"), project=False) as agent:
            with self.assertRaises(AgentError):
                agent.chat("original task")
        self.assertEqual(self.backend.commands, [])


if __name__ == "__main__":
    unittest.main()
