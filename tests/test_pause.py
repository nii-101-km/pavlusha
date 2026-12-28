"""Pause / urgent-interrupt tests on a stub model and stub tool backend."""

import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from pavcore import ModelModule
from pavcore.model_backend import WorkerStreamInterrupted
from pavcore.types import ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.services.results import ShellResult
from pavlusha.services.sandbox import Capabilities
from pavlusha.services.signals import PauseController, PauseExit
from pavlusha.services.terminal_input import TerminalInput, termios

FINISH = dict(action="finish", summary="done")
WRITE = dict(action="shell", command="write once")


class Backend:
    capabilities = Capabilities("Example", "workspace")

    def __init__(self):
        self.commands = []
        self.on_run = None

    def start(self, workdir, access):
        pass

    def close(self):
        pass

    def run(self, command, **options):
        self.commands.append(command)
        if self.on_run:
            self.on_run(command)
        return ShellResult(command, False, 0, False, "unique output", "", 0, 13, 0)


class StubTerminal:
    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    def read_message(self, prompt, *, require_message=False):
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else ""


class PauseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.backend = Backend()
        self.requests = []
        self.steps = []
        self.controller = None
        self.terminal = None

    def agent(self, *steps, **options):
        self.steps = iter(steps)
        options.setdefault("project", False)
        agent = assemble(
            ModelModule(self),
            self.work,
            self.root / "session",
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
        action, tokens = step if isinstance(step, tuple) else (step, 100)
        return ProviderTurn(json.dumps(action), "reasoning", "stop", prompt_tokens=tokens)

    def chat(self, agent, message="original task"):
        return agent.chat(message)

    def test_soft_pause_after_generation_continues_empty(self):
        self.terminal = StubTerminal([""])
        self.controller = PauseController(self.terminal)

        def first(options):
            self.controller.request_soft()
            return FINISH

        with self.agent(first) as agent:
            self.assertEqual(self.chat(agent), "done")
        self.assertEqual(self.terminal.prompts, [])

    def test_soft_pause_during_generation_prompts_before_next_generation(self):
        self.terminal = StubTerminal([""])
        self.controller = PauseController(self.terminal)

        def first(options):
            self.controller.request_soft()
            return WRITE

        with self.agent(first, FINISH) as agent:
            self.assertEqual(self.chat(agent), "done")
        self.assertEqual(self.backend.commands, ["write once"])
        self.assertEqual(len(self.terminal.prompts), 1)

    def test_urgent_during_generation_discards_response_no_dispatch(self):
        self.terminal = StubTerminal([""])
        self.controller = PauseController(self.terminal)

        def first(options):
            self.controller.request_urgent()
            return WRITE

        with self.agent(first, FINISH) as agent:
            self.assertEqual(self.chat(agent), "done")
            self.assertEqual(self.backend.commands, [])
            self.assertEqual(
                [t["action"] for t in agent.session.read_history() if t["action"]], [FINISH]
            )
            self.assertEqual(len(self.terminal.prompts), 1)

    def test_urgent_before_dispatch_via_on_delta(self):
        self.terminal = StubTerminal([""])
        self.controller = PauseController(self.terminal)

        def first(options):
            on_delta = options.get("on_delta")
            if on_delta is not None:
                self.controller.request_urgent()
                if on_delta("content", "partial") is False:
                    raise WorkerStreamInterrupted(None)
            return WRITE

        with self.agent(first, FINISH) as agent:
            self.assertEqual(self.chat(agent), "done")
            self.assertEqual(self.backend.commands, [])

    def test_pause_during_tool_executes_once(self):
        self.terminal = StubTerminal([""])
        self.controller = PauseController(self.terminal)
        self.backend.on_run = lambda cmd: self.controller.request_soft()
        with self.agent(WRITE, FINISH) as agent:
            self.assertEqual(self.chat(agent), "done")
        self.assertEqual(self.backend.commands, ["write once"])
        self.assertEqual(len(self.terminal.prompts), 1)

    def test_correction_appended_and_saved_in_history(self):
        self.terminal = StubTerminal(["use the blue file"])
        self.controller = PauseController(self.terminal)

        def first(options):
            self.controller.request_soft()
            return WRITE

        with self.agent(first, FINISH) as agent:
            self.assertEqual(self.chat(agent), "done")
            history = agent.session.read_history()
            self.assertIn("use the blue file", history[1]["user"])
            self.assertEqual(history[1]["user"], "use the blue file")
        self.assertIn("use the blue file", self.requests[-1])
        self.assertIn("original task", self.requests[-1])

    def test_pause_quit_leaves_resumable_journal(self):
        self.terminal = StubTerminal([None, "updated"])
        self.controller = PauseController(self.terminal)

        def first(options):
            self.controller.request_soft()
            return WRITE

        with self.agent(first, FINISH) as agent:
            with self.assertRaises(PauseExit):
                self.chat(agent)
            self.assertEqual(len(agent.session.read_history()), 1)
            self.assertTrue((self.root / "session" / "session.json").exists())
        with self.agent(FINISH, resume=True) as agent:
            self.assertEqual(self.chat(agent), "done")

        self.assertIn("updated", self.requests[-1])
        self.assertEqual(self.backend.commands, ["write once"])

    def test_urgent_before_dispatch(self):
        self.controller = PauseController(StubTerminal(["change"]))

        def observe(event, data):
            if event == "usage" and len(self.requests) == 1:
                self.controller.request_urgent()

        with self.agent(WRITE, FINISH) as agent:
            self.assertEqual(agent.chat("original task", on_event=observe), "done")
            self.assertEqual(agent.session.read_history()[0]["user"], "original task\n\nchange")
        self.assertEqual(self.backend.commands, [])

    def test_urgent_during_tool(self):
        self.controller = PauseController(StubTerminal(["changed"]))
        self.backend.on_run = lambda cmd: self.controller.request_urgent()
        with self.agent(WRITE, FINISH) as agent:
            self.assertEqual(self.chat(agent), "done")
            self.assertIn("changed", self.requests[-1])
        self.assertEqual(self.backend.commands, ["write once"])

    def test_crash_after_correction_keeps_pending_answer(self):
        self.controller = PauseController(StubTerminal(["keep formatting"]))
        with self.agent(
            dict(action="ask_user", question="Which file?"), RuntimeError("offline"), ask=True
        ) as agent:
            self.assertEqual(self.chat(agent), "Which file?")
            self.controller.request_soft()
            with self.assertRaisesRegex(RuntimeError, "offline"):
                self.chat(agent, "blue")
        with self.agent(FINISH, resume=True, ask=True) as agent:
            self.assertEqual(self.chat(agent), "done")
            self.assertEqual(agent.session.read_history()[2]["user"], "blue\n\nkeep formatting")
            self.assertIsNone(agent.modules["journal"].pause)

    def test_urgent_after_authorization(self):
        self.controller = PauseController(StubTerminal([""]))
        with self.agent(WRITE, FINISH) as agent:
            actions = agent.modules["actions"]
            authorize = actions._authorize

            def check(view, action):
                tool = authorize(view, action)
                if action == WRITE:
                    self.controller.request_urgent()
                return tool

            with mock.patch.object(actions, "_authorize", check):
                self.assertEqual(self.chat(agent), "done")
        self.assertEqual(self.backend.commands, [])

    def test_non_tty_controller_disabled(self):
        controller = PauseController(TerminalInput(stream=io.StringIO(""), output=io.StringIO()))
        self.assertFalse(controller.install())
        self.assertFalse(controller.enabled)
        self.assertFalse(controller.should_cancel())

    def test_signal_handlers_set_flags(self):
        import signal

        controller = PauseController()
        if not hasattr(signal, "SIGTSTP"):
            self.skipTest("no SIGTSTP")
        with mock.patch.object(controller.terminal, "is_available", return_value=True):
            self.assertTrue(controller.install())
            try:
                os.kill(os.getpid(), signal.SIGTSTP)
                self.assertTrue(controller.take_pending())
                os.kill(os.getpid(), signal.SIGQUIT)
                self.assertTrue(controller.should_cancel())
                self.assertTrue(controller.take_pending())
            finally:
                controller.uninstall()


@unittest.skipIf(termios is None, "requires POSIX terminal")
class PtyPauseTests(unittest.TestCase):
    def test_pause_prompt_via_pty_restores_terminal(self):
        import pty
        import select
        import time

        master, slave = pty.openpty()
        self.addCleanup(lambda: os.close(master))
        self.addCleanup(lambda: os.close(slave))
        stream = os.fdopen(os.dup(slave), "rb", buffering=0)
        output = io.TextIOWrapper(
            os.fdopen(os.dup(slave), "wb", buffering=0), encoding="utf-8", write_through=True
        )
        self.addCleanup(stream.close)
        self.addCleanup(output.close)
        before = termios.tcgetattr(slave)
        controller = PauseController(TerminalInput(stream=stream, output=output))
        result = {}

        def run():
            result["value"] = controller.prompt_pause()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 2
        data = b""
        while b"> " not in data and time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    data += os.read(master, 4096)
                except OSError:
                    break
        os.write(master, "correction\r".encode())
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["value"], "correction")
        self.assertEqual(termios.tcgetattr(slave), before)


if __name__ == "__main__":
    unittest.main()
