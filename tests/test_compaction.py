import json
import tempfile
import unittest
from pathlib import Path

from pavcore import ModelModule
from pavcore.types import ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.services.results import ShellResult
from pavlusha.services.sandbox import Capabilities

FINISH = dict(action="finish", summary="done")


class Backend:
    capabilities = Capabilities("Example", "workspace")

    def __init__(self):
        self.commands = []

    def start(self, workdir, access):
        pass

    def close(self):
        pass

    def run(self, command, **options):
        self.commands.append(command)
        return ShellResult(command, False, 1, False, "", "SAME FAILURE", 0, 13, 0)


class CompactionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.backend = Backend()
        self.requests = []

    def agent(self, *steps, **options):
        self.steps = iter(steps)
        return assemble(
            ModelModule(self),
            self.work,
            self.root / "session",
            "original task",
            backend=self.backend,
            **options,
        )

    def worker_completion(self, messages, **options):
        self.requests.append(str(messages))
        step = next(self.steps)
        return ProviderTurn(json.dumps(step), f"REASON {len(self.requests)}", "stop", prompt_tokens=100)

    def test_length_one_keeps_last_cycle_and_notice(self):
        action = dict(action="shell", command="check")
        with self.agent(action, action, action, FINISH, project=False) as agent:
            self.assertEqual(agent.chat("original task"), "done")
            self.assertEqual(
                sum(
                    t["action"] is not None and t["action"]["action"] == "shell"
                    for t in agent.session.read_history()
                ),
                3,
            )
        last = self.requests[-1]
        # One kept result plus one factual mention in the notice.
        self.assertEqual(last.count("SAME FAILURE"), 2)
        self.assertIn("REASON 3", last)
        self.assertNotIn("REASON 1", last)
        self.assertNotIn("REASON 2", last)
        self.assertIn("Repeated action/result cycle detected (1 actions, repeated three times)", last)
        self.assertIn("Exit code: 1", last)
        self.assertIn("Last observed output or error: SAME FAILURE", last)
        self.assertIn("file state has not been checked by the detector", last)
        self.assertEqual(self.backend.commands, ["check"] * 3)

    def test_length_two_keeps_last_cycle(self):
        a = dict(action="shell", command="alpha")
        b = dict(action="shell", command="beta")
        with self.agent(a, b, a, b, a, b, FINISH, project=False) as agent:
            self.assertEqual(agent.chat("original task"), "done")
            self.assertEqual(
                sum(
                    t["action"] is not None and t["action"]["action"] == "shell"
                    for t in agent.session.read_history()
                ),
                6,
            )
        last = self.requests[-1]
        # Two kept results plus one factual mention in the notice.
        self.assertEqual(last.count("SAME FAILURE"), 3)
        self.assertIn("REASON 5", last)
        self.assertIn("REASON 6", last)
        self.assertNotIn("REASON 1", last)
        self.assertNotIn("REASON 4", last)
        self.assertIn("Repeated action/result cycle detected (2 actions, repeated three times)", last)
        self.assertIn("file state has not been checked by the detector", last)
        self.assertEqual(self.backend.commands, ["alpha", "beta"] * 3)

    def test_pause_breaks_cycle_and_keeps_correction(self):
        from unittest.mock import Mock

        from pavlusha.services.signals import PauseController

        controller = PauseController(Mock())
        controller.terminal.read_message.return_value = "new instruction"

        def pause(command):
            if len(self.backend.commands) == 2:
                controller.request_soft()

        original = self.backend.run

        def run(command, **options):
            result = original(command, **options)
            pause(command)
            return result

        self.backend.run = run
        action = dict(action="shell", command="check")
        with self.agent(*([action] * 5), FINISH, project=False) as agent:
            agent.session.pause_controller = controller
            agent.chat("original task")
        self.assertNotIn("repeated three times", self.requests[3])
        self.assertIn("new instruction", self.requests[-1])
        self.assertIn("original task", self.requests[-1])
        self.assertIn("repeated three times", self.requests[-1])

    def test_negative_two_repeats_not_compacted(self):
        action = dict(action="shell", command="check")
        other = dict(action="shell", command="other")
        with self.agent(action, action, other, FINISH, project=False) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        last = self.requests[-1]
        self.assertEqual(last.count("SAME FAILURE"), 3)
        self.assertNotIn("Repeated action/result cycle detected", last)

    def test_history_and_resume_rebuild_compaction(self):
        action = dict(action="shell", command="check")
        with self.agent(action, action, action, project=False) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("original task")
            self.assertEqual(
                sum(
                    t["action"] is not None and t["action"]["action"] == "shell"
                    for t in agent.session.read_history()
                ),
                3,
            )
        with self.agent(FINISH, project=False, resume=True) as agent:
            self.assertEqual(agent.chat("original task"), "done")
            self.assertEqual(
                sum(
                    t["action"] is not None and t["action"]["action"] == "shell"
                    for t in agent.session.read_history()
                ),
                3,
            )
        last = self.requests[-1]
        self.assertEqual(last.count("SAME FAILURE"), 2)
        self.assertIn("Repeated action/result cycle detected", last)
        self.assertEqual(self.backend.commands, ["check"] * 3)


if __name__ == "__main__":
    unittest.main()
