import unittest

import test_context as fixture

OLD = dict(action="shell", command="old-marker")
REPEAT = dict(action="shell", command="repeat-me")
FINISH = dict(action="finish", summary="done")
NEW_TASK = "new task"


class WindowResetTests(unittest.TestCase):
    """Narrow regression tests for automatic compact + manual reset.

    The fixture is composed, not inherited, so only its setUp/agent helpers
    are reused; none of ContextTests' own tests run here.
    """

    def setUp(self):
        self.fixture = fixture.ContextTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def _capture(self):
        captured = []

        def observe(event, data):
            if event == "request":
                captured.append([m["content"] for m in data["messages"]])

        return captured, observe

    def _compact_then_reset(self):
        captured, observe = self._capture()
        with self.fixture.agent(OLD, OLD, FINISH, FINISH, project=False, history_high=2) as agent:
            self.assertEqual(agent.chat("original task", on_event=observe), "done")
            agent.session.reset_context()
            self.assertEqual(agent.chat(NEW_TASK, on_event=observe), "done")
            history = agent.session.read_history()
        return captured, history

    def test_manual_reset_after_compact_shows_new_task_without_old_turns(self):
        captured, _ = self._compact_then_reset()
        last = str(captured[-1])
        self.assertIn(NEW_TASK, last)
        self.assertNotIn("original task", last)
        self.assertNotIn("old-marker", last)
        self.assertNotIn("unique output", last)

    def test_history_is_carried_over_across_compact_and_manual_reset(self):
        _, history = self._compact_then_reset()
        self.assertEqual([turn["turn_id"] for turn in history], [1, 2, 3, 4, 5, 6])
        self.assertEqual(history[0]["action"]["command"], "old-marker")
        self.assertEqual(history[4]["user"], NEW_TASK)
        self.assertEqual(self.fixture.backend.commands, ["old-marker", "old-marker"])

    def test_manual_task_survives_next_compaction_and_restart(self):
        with self.fixture.agent(FINISH, OLD, OLD, project=False, history_high=2) as agent:
            agent.chat("original task")
            agent.session.reset_context()
            with self.assertRaises(StopIteration):
                agent.chat(NEW_TASK)
        with self.fixture.agent(FINISH, project=False, history_high=2, resume=True) as agent:
            self.assertEqual(agent.session.state["context_epoch"], 2)
            agent.chat("continue")
        last = self.fixture.requests[-1][1]
        self.assertIn(NEW_TASK, last)
        self.assertNotIn("original task", last)

    def test_auto_compact_changes_epoch(self):
        with self.fixture.agent(OLD, OLD, FINISH, project=False, history_high=2) as agent:
            agent.chat("original task", on_event=self.fixture.observe)
            self.assertTrue(self.fixture.events)
            self.assertEqual(agent.session.state["context_epoch"], len(self.fixture.events))
            self.assertGreaterEqual(agent.modules["context"].generation, 1)

    def test_no_false_repetition_warning_across_compact_boundary(self):
        with self.fixture.agent(REPEAT, REPEAT, REPEAT, FINISH, project=False,
                                history_high=2) as agent:
            agent.chat("original task", on_event=self.fixture.observe)
        self.assertTrue(self.fixture.events)
        self.assertNotIn("Repeated action/result cycle", self.fixture.requests[-1][1])

    def test_repetition_warning_positive_control_within_one_window(self):
        with self.fixture.agent(REPEAT, REPEAT, REPEAT, FINISH, project=False) as agent:
            agent.chat("original task")
        self.assertIn("Repeated action/result cycle", self.fixture.requests[-1][1])


if __name__ == "__main__":
    unittest.main()
