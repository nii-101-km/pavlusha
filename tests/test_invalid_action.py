"""A function forbidden in the current phase is rejected, not executed, and can be corrected."""
import inspect
import json
import unittest
from types import SimpleNamespace

from pavcore.kernel import KernelError
from pavcore.model_backend import WorkerStreamInterrupted
from pavcore.types import ProviderTurn

from pavcore.loops import Generate, Invoke

import test_context as context
from pavlusha.services.turns import ClassicActions
from test_context import DONE, FINISH, INIT, REVIEW, WRITE


class InvalidActionTests(unittest.TestCase):
    setUp = context.ContextTests.setUp
    agent = context.ContextTests.agent
    worker_completion = context.ContextTests.worker_completion

    def run_task(self, *steps, **options):
        captured = []

        def observe(event, data):
            if event == "request":
                captured.append(data["messages"])

        with self.agent(*steps, **options) as agent:
            summary = agent.chat("original task", on_event=observe)
            return summary, agent.session.read_history(), captured, agent.modules

    def test_review_outside_review_is_recoverable(self):
        summary, history, requests, modules = self.run_task(INIT, WRITE, DONE, REVIEW, FINISH)
        self.assertEqual(summary, "done")
        rejected = history[3]["result"]
        self.assertEqual(rejected["value"]["error"], "invalid_action")
        self.assertFalse(rejected["finished"])
        self.assertIn("finish", rejected["value"]["detail"])
        # Not replaced by finish, no handoff, no checkpoint or new epoch.
        self.assertEqual(history[3]["action"], REVIEW)
        self.assertEqual(modules["project_state"].handoff, "")
        self.assertEqual(modules["context"].generation, 0)
        self.assertEqual(self.backend.commands, ["write once"])
        # The system prompt is static and the next request only appends.
        self.assertTrue(all(r[0] == requests[0][0] for r in requests))
        self.assertEqual(requests[4][: len(requests[3])], requests[3])
        self.assertIn("invalid_action", requests[4][-1]["content"])

    def test_forbidden_shell_is_not_executed_or_counted(self):
        summary, history, _, modules = self.run_task(WRITE, INIT, DONE, FINISH)
        self.assertEqual(summary, "done")
        self.assertEqual(history[0]["result"]["value"]["error"], "invalid_action")
        self.assertEqual(self.backend.commands, [])
        self.assertEqual(modules["project_state"].operations, 0)

    def test_rejection_survives_resume(self):
        with self.agent(INIT, DONE, REVIEW) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("original task")
        with self.agent(FINISH, resume=True) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertIn("invalid_action", self.requests[-1][1])

    def test_repeated_rejections_reach_the_loop_notice(self):
        _, _, requests, _ = self.run_task(INIT, DONE, REVIEW, REVIEW, REVIEW, FINISH)
        self.assertIn("Repeated action/result cycle", str(requests[-1]))


    def test_reject_uses_no_private_session_api(self):
        source = inspect.getsource(ClassicActions)
        for forbidden in ("session._commit", "session._publish", "session._state"):
            self.assertNotIn(forbidden, source)

    def test_reject_leaves_no_pending(self):
        with self.agent(INIT, WRITE, DONE, REVIEW, FINISH) as agent:
            self.assertEqual(agent.chat("original task"), "done")
            self.assertIsNone(agent.session.state["pending"])
            self.assertEqual(agent.session.read_history()[3]["result"]["value"]["error"], "invalid_action")

    def test_classic_reject_cancelled(self):
        # Directly drive ClassicActions._reject (not on_event/pause):
        # session.cancelled must abort the rejection itself, with no commit.
        with self.agent() as agent:
            session = agent.session
            session.incoming = "original task"
            session.response = ProviderTurn(json.dumps(REVIEW), "", "stop")
            session.view = SimpleNamespace(tools=())
            session.cancelled = lambda: True
            with self.assertRaises(WorkerStreamInterrupted):
                agent.modules["actions"]._reject(REVIEW)
            self.assertEqual(session.state["turn_id"], 0)
            self.assertEqual(session._history.snapshot(), [])
            self.assertIsNone(session.state["pending"])

    def test_classic_reject_view_none_is_kernel_error(self):
        with self.agent() as agent:
            session = agent.session
            session.incoming = "original task"
            session.response = ProviderTurn(json.dumps(REVIEW), "", "stop")
            session.view = None
            session.cancelled = None
            with self.assertRaises(KernelError):
                agent.modules["actions"]._reject(REVIEW)
            self.assertEqual(session.state["turn_id"], 0)

    def test_pause_discard_returns_last_generation(self):
        class Cancelled:
            def should_cancel(self):
                return True
        with self.agent() as agent:
            agent.session.pause_controller = Cancelled()
            generation = Generate(structured=True, instruction="go")
            agent.session.last_generation = generation
            result = agent.modules["actions"].on_event(Invoke(REVIEW))
            self.assertIs(result, generation)
            self.assertEqual(agent.session.state["history"], [])
            self.assertIsNone(agent.session.state["pending"])

if __name__ == "__main__":
    unittest.main()
