import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from pavlusha.backends.bubblewrap import dexter_runner
from pavlusha.backends.bubblewrap.dexter_runner import run_dexter

SECRET = "s3cr3t-key-123"
GOOD = json.dumps({"status": "complete", "steps": 2, "seconds": 1.5}).encode()


class FakeServer:
    def __init__(self, dead=False):
        self.dead = dead

    def poll(self):
        return 1 if self.dead else None


class FakeDisplay:
    def __init__(self, number=1234, dead=False, action_error=None):
        self.server = FakeServer(dead)
        self.number = number
        self.auth = Path("/tmp/fake-auth")
        self.actions = []
        self.exits = 0
        self.action_error = action_error

    def action(self, action, timeout):
        self.actions.append((action, timeout))
        if self.action_error:
            raise self.action_error
        return b""

    def __exit__(self, *args):
        self.exits += 1


class FakeChild:
    """Scripted communicate(): entries are bytes output or exceptions."""

    def __init__(self, script, returncode=0, wait_timeouts=0):
        self.stdin, self.stdout = mock.Mock(), mock.Mock()
        self.script = list(script)
        self.returncode = returncode
        self._poll = None
        self.calls = []
        self.terminated = self.killed = 0
        self.wait_timeouts = wait_timeouts

    def poll(self):
        return self._poll

    def communicate(self, input=None, timeout=None):
        self.calls.append((input, timeout))
        if not self.script:
            raise AssertionError("unexpected communicate")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        self._poll = self.returncode
        return item, None

    def terminate(self):
        self.terminated += 1
        self._poll = -15

    def kill(self):
        self.killed += 1
        self._poll = -9

    def wait(self, timeout=None):
        if self.wait_timeouts:
            self.wait_timeouts -= 1
            raise subprocess.TimeoutExpired("fake", timeout)
        return self._poll


class DexterRunnerTests(unittest.TestCase):
    def run_with(
        self,
        child,
        display=None,
        port=9000,
        instruction="click",
        cancelled=None,
        env=None,
    ):
        display = display or FakeDisplay()
        popen = mock.Mock(return_value=child)
        with (
            mock.patch.dict(
                os.environ,
                env if env is not None else {"DEXTER_SERVER_KEY": SECRET},
                clear=True,
            ),
            mock.patch.object(dexter_runner.subprocess, "Popen", popen),
        ):
            result = run_dexter(display, port, instruction, cancelled)
        return result, display, popen

    def test_success_after_communicate_timeout_without_replay(self):
        child = FakeChild([subprocess.TimeoutExpired("fake", 0.08), GOOD])
        result, display, popen = self.run_with(child)
        self.assertEqual(result, {"status": "complete", "steps": 2, "seconds": 1.5})
        self.assertEqual(popen.call_count, 1)
        args, kwargs = popen.call_args
        self.assertEqual(args[0][1], "-IB")
        self.assertTrue(args[0][2].endswith("_dexter_client.py"))
        self.assertEqual(
            kwargs["env"], {"DISPLAY": ":1234", "XAUTHORITY": "/tmp/fake-auth"}
        )
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        self.assertTrue(kwargs["start_new_session"])
        self.assertNotIn(SECRET, json.dumps(args[0]) + json.dumps(kwargs["env"]))
        self.assertEqual(len(child.calls), 2)
        self.assertEqual(
            json.loads(child.calls[0][0]),
            {"port": 9000, "instruction": "click", "key": SECRET},
        )
        self.assertIsNone(child.calls[1][0])  # no replay
        self.assertEqual(display.actions, [])

    def test_pre_cancel_no_launch(self):
        result, display, popen = self.run_with(
            FakeChild([GOOD]), cancelled=lambda: True
        )
        self.assertEqual(
            result, {"error": "Dexter interrupted. Check the display before retrying."}
        )
        popen.assert_not_called()

    def test_cancellation_with_hung_child_terminates_and_recovers(self):
        child = FakeChild([subprocess.TimeoutExpired("fake", 0.08)] * 10)
        state = {"n": 0}

        def cancelled():
            state["n"] += 1
            return state["n"] > 1

        result, display, _ = self.run_with(child, cancelled=cancelled)
        self.assertEqual(
            result["error"], "Dexter interrupted. Check the display before retrying."
        )
        self.assertGreaterEqual(child.terminated, 1)
        self.assertEqual(display.actions, [({"action": "release_buttons"}, 1.0)])

    def test_timeout_terminates_then_kills(self):
        child = FakeChild(
            [subprocess.TimeoutExpired("fake", 0.08)] * 10, wait_timeouts=1
        )
        with mock.patch.object(
            dexter_runner.time, "monotonic", side_effect=[0, 0, 9999]
        ):
            result, display, _ = self.run_with(child)
        self.assertEqual(
            result["error"], "Dexter interrupted. Check the display before retrying."
        )
        child.stdin.close.assert_called_once()
        child.stdout.close.assert_called_once()
        self.assertEqual((child.terminated, child.killed), (1, 1))
        self.assertEqual(len(display.actions), 1)

    def test_dead_display_before_launch(self):
        result, _, popen = self.run_with(
            FakeChild([GOOD]), display=FakeDisplay(dead=True)
        )
        self.assertEqual(result, {"error": "Private display unavailable."})
        popen.assert_not_called()

    def test_dead_display_during_run(self):
        display = FakeDisplay()
        child = FakeChild([subprocess.TimeoutExpired("fake", 0.08)] * 10)
        orig = child.communicate

        def comm(input=None, timeout=None):
            display.server.dead = True
            return orig(input=input, timeout=timeout)

        child.communicate = comm
        result, _, _ = self.run_with(child, display=display)
        self.assertEqual(
            result["error"], "Dexter interrupted. Check the display before retrying."
        )
        self.assertGreaterEqual(child.terminated, 1)
        self.assertEqual(len(display.actions), 1)

    def test_cleanup_failure_retires_display(self):
        display = FakeDisplay(action_error=RuntimeError("boom"))
        result, _, _ = self.run_with(FakeChild([GOOD], returncode=1), display=display)
        self.assertEqual(result, {"error": "Dexter helper failed."})
        self.assertEqual(display.exits, 1)
        self.assertNotIn("boom", json.dumps(result))

    def test_no_secret_in_argv_env_or_output(self):
        child = FakeChild([json.dumps({"error": SECRET}).encode()])
        result, _, popen = self.run_with(child)
        self.assertEqual(result, {"error": "Dexter helper failed."})
        args, kwargs = popen.call_args
        self.assertNotIn(SECRET, repr(args) + repr(kwargs["env"]))
        self.assertNotIn(SECRET, json.dumps(result))

    def test_malformed_result(self):
        for bad in [
            b"not json",
            json.dumps({"status": [], "steps": 1, "seconds": 1}).encode(),
            json.dumps({"status": "complete", "steps": 1, "seconds": 10**500}).encode(),
            json.dumps({"status": "complete", "steps": True, "seconds": 1}).encode(),
            json.dumps(
                {"status": "complete", "steps": 1, "seconds": float("inf")}
            ).encode(),
            json.dumps(
                {"status": "complete", "steps": 1, "seconds": 1, "extra": 1}
            ).encode(),
        ]:
            with self.subTest(bad=bad):
                result, display, _ = self.run_with(FakeChild([bad]))
                self.assertEqual(result, {"error": "Dexter helper failed."})
                self.assertEqual(len(display.actions), 1)

    def test_known_client_error_whitelisted(self):
        result, _, _ = self.run_with(
            FakeChild(
                [json.dumps({"error": "Dexter rejected the server key."}).encode()]
            )
        )
        self.assertEqual(result, {"error": "Dexter rejected the server key."})

    def test_invalid_port_and_instruction_no_launch(self):
        for port, instruction in [
            (True, "click"),
            (0, "click"),
            (9000, ""),
            (9000, "  "),
        ]:
            with self.subTest(port=port, instruction=instruction):
                _, _, popen = self.run_with(
                    FakeChild([GOOD]), port=port, instruction=instruction
                )
                popen.assert_not_called()

    def test_overlong_key_no_launch(self):
        _, _, popen = self.run_with(
            FakeChild([GOOD]), env={"DEXTER_SERVER_KEY": "x" * 513}
        )
        popen.assert_not_called()

    def test_base_exception_cleans_up_and_propagates(self):
        child = FakeChild([KeyboardInterrupt()])
        display = FakeDisplay()
        with (
            mock.patch.dict(os.environ, {"DEXTER_SERVER_KEY": SECRET}, clear=True),
            mock.patch.object(
                dexter_runner.subprocess, "Popen", mock.Mock(return_value=child)
            ),
        ):
            with self.assertRaises(KeyboardInterrupt):
                run_dexter(display, 9000, "click")
        self.assertGreaterEqual(child.terminated, 1)
        self.assertEqual(len(display.actions), 1)


if __name__ == "__main__":
    unittest.main()
