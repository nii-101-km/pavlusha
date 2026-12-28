import unittest

from pavcore.model_backend import ProviderContextOverflow

import test_context as fixture


class OverflowRecoveryTests(unittest.TestCase):
    """Narrow overflow-recovery regressions, composed over ContextTests."""

    def setUp(self):
        self.fixture = fixture.ContextTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_overflow_after_checkpoint_restores_plan_and_window_counter(self):
        seen = []
        def observe(event, data):
            if event == "request":
                state = agent.modules["project_state"]
                seen.append(([w["status"] for w in state.project["work"]], state.operations, state.handoff))
        with self.fixture.agent(
                fixture.INIT, fixture.WRITE, fixture.WRITE, fixture.REVIEW,
                fixture.DONE, fixture.WRITE, ProviderContextOverflow(),
                fixture.DONE, fixture.FINISH, review_every=2) as agent:
            agent.chat("original task", on_event=observe)
        self.assertEqual(self.fixture.backend.commands, ["write once"] * 3)
        self.assertEqual(seen[6][:2], (["DONE", "DONE"], 3))
        self.assertEqual(seen[4][:2], (["ACTIVE", "PLANNED"], 2))
        self.assertIn("Already written", self.fixture.requests[7][1])
        self.assertEqual(seen[7], seen[4])

    def test_second_overflow_after_progress_without_new_checkpoint(self):
        with self.fixture.agent(
                fixture.INIT, fixture.WRITE, ProviderContextOverflow(),
                fixture.WRITE, ProviderContextOverflow(), fixture.DONE, fixture.FINISH) as agent:
            with self.assertRaises(ProviderContextOverflow):
                agent.chat("original task")
        self.assertEqual(len(self.fixture.requests), 5)
        self.assertEqual(self.fixture.backend.commands, ["write once"] * 2)

    def test_recovery_is_durable_before_retry_even_without_intervening_work(self):
        with self.fixture.agent(fixture.INIT, ProviderContextOverflow()) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("original task")
        with self.fixture.agent(ProviderContextOverflow(), resume=True) as agent:
            self.assertEqual(agent.session.state["context_epoch"], 1)
            with self.assertRaises(ProviderContextOverflow):
                agent.chat("original task")
        self.assertEqual(len(self.fixture.requests), 4)

    def test_rollback_replays_without_rerunning_tool(self):
        with self.fixture.agent(fixture.INIT, fixture.WRITE, fixture.DONE,
                                ProviderContextOverflow()) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("original task")
        with self.fixture.agent(fixture.DONE, fixture.FINISH, resume=True) as agent:
            project = agent.modules["project_state"]
            self.assertEqual(project.operations, 0)
            self.assertEqual(project.project["work"][0]["status"], "ACTIVE")
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(self.fixture.backend.commands, ["write once"])

    def test_overflow_preserves_files_and_history(self):
        keep = self.fixture.work / "keep.txt"
        run = self.fixture.backend.run
        def write(command, **options):
            keep.write_text("sentinel\n", encoding="utf-8")
            return run(command, **options)
        self.fixture.backend.run = write
        with self.fixture.agent(
                fixture.INIT, fixture.WRITE, ProviderContextOverflow(),
                fixture.DONE, fixture.FINISH) as agent:
            self.assertEqual(agent.chat("original task"), "done")
            self.assertEqual(len(agent.session.read_history()), 5)
        self.assertEqual(keep.read_text(encoding="utf-8"), "sentinel\n")
        self.assertEqual(self.fixture.backend.commands, ["write once"])
        self.assertIn("Last recorded action", self.fixture.requests[3][1])

    def test_second_overflow_at_same_point_stops_without_review(self):
        with self.fixture.agent(
                fixture.INIT, fixture.WRITE, ProviderContextOverflow(),
                ProviderContextOverflow()) as agent:
            with self.assertRaises(ProviderContextOverflow):
                agent.chat("original task")
            self.assertEqual(len(agent.session.read_history()), 2)
        self.assertEqual(len(self.fixture.requests), 4)
        self.assertNotIn(
            "available: project_review_complete.", str(self.fixture.requests))
        self.assertEqual(self.fixture.backend.commands, ["write once"])

    def test_explicit_model_repeat_executes_again(self):
        with self.fixture.agent(
                fixture.WRITE, fixture.WRITE, fixture.FINISH,
                project=False) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(
            self.fixture.backend.commands, ["write once", "write once"])
        self.assertEqual(len(self.fixture.requests), 3)

    def test_periodic_review_does_not_change_window(self):
        with self.fixture.agent(
                fixture.INIT, fixture.WRITE, fixture.REVIEW, fixture.DONE,
                fixture.FINISH, review_every=1) as agent:
            self.assertEqual(
                agent.chat("original task", on_event=self.fixture.observe), "done")
            self.assertIn("available: project_review_complete.", self.fixture.requests[2][1])
            self.assertIn("reason: periodic", self.fixture.requests[2][1])
            context = agent.modules["context"]
            self.assertEqual((context.after, context.boundary), (0, 0))
        self.assertEqual(self.fixture.events, [])
        self.assertEqual(self.fixture.backend.commands, ["write once"])


if __name__ == "__main__":
    unittest.main()
