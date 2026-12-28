import json
import subprocess
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from pavlusha.services import orchestration as orch

JOB = "a" * 32


def _which(*names):
    return lambda name: "/usr/bin/" + name if name in names else None


class GuiTerminalTests(unittest.TestCase):
    def test_linux_with_display_and_terminal(self):
        self.assertEqual(
            orch.gui_terminal({"DISPLAY": ":0"}, platform="linux", which=_which("xterm")), "xterm"
        )
        self.assertEqual(
            orch.gui_terminal(
                {"WAYLAND_DISPLAY": "wayland-1"}, platform="linux", which=_which("gnome-terminal")
            ),
            "gnome-terminal",
        )

    def test_no_gui_cases(self):
        self.assertIsNone(orch.gui_terminal({}, platform="linux", which=_which("xterm")))
        self.assertIsNone(orch.gui_terminal({"DISPLAY": ":0"}, platform="darwin", which=_which("xterm")))
        self.assertIsNone(orch.gui_terminal({"DISPLAY": ":0"}, platform="linux", which=_which()))

    def test_command_is_argv_without_task_or_shell(self):
        cmd = orch.build_window_command("xterm", Path("/tmp/root"), JOB)
        self.assertEqual(cmd[:2], ["xterm", "-e"])
        self.assertEqual(
            cmd[2:],
            [sys.executable, "-I", "-m", "pavlusha.orchestrator", "--jobs", "/tmp/root", "--watch", JOB],
        )
        self.assertNotIn("SECRET_TASK", " ".join(cmd))
        with self.assertRaises(ValueError):
            orch.build_window_command("xterm", Path("/tmp"), "../bad")
        with self.assertRaises(ValueError):
            orch.build_window_command("evil", Path("/tmp"), JOB)

    def test_open_window_detached_no_stdin_no_wait(self):
        popen = Mock()
        ok = orch.open_child_window(
            Path("/tmp/root"),
            JOB,
            env={"DISPLAY": ":0"},
            platform="linux",
            which=_which("xterm"),
            popen=popen,
        )
        self.assertTrue(ok)
        args, kwargs = popen.call_args
        self.assertEqual(args[0][0], "xterm")
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        self.assertTrue(kwargs["start_new_session"])

    def test_open_window_failures_are_silent(self):
        self.assertFalse(
            orch.open_child_window(Path("/tmp"), JOB, env={}, platform="linux", which=_which("xterm"))
        )
        self.assertFalse(
            orch.open_child_window(
                Path("/tmp"),
                JOB,
                env={"DISPLAY": ":0"},
                platform="linux",
                which=_which("xterm"),
                popen=Mock(side_effect=OSError("nope")),
            )
        )


class DelegationWindowTests(unittest.TestCase):
    def _service(self, child_window=True):
        svc = object.__new__(orch.Delegation)
        svc.child_window = child_window
        svc.work = Path("/tmp/work")
        svc.root = Path("/tmp/session/children")
        svc.shared = False
        svc.server = None
        svc.pool = Mock()
        svc.pool.prepare.return_value = (Path("/tmp/session/children") / JOB, {"worker": "child"})
        svc.pool.specs = {"child": "child=profile.json"}
        return svc

    def _reserve(self):
        @contextmanager
        def reserve(root, worker):
            yield Mock()

        return reserve

    def test_detach_opens_window_after_launch(self):
        svc = self._service()
        with (
            patch.object(orch.background, "reserve", self._reserve()),
            patch.object(orch.transfer, "prepare"),
            patch.object(orch.background, "launch") as launch,
            patch.object(orch.Delegation, "_open_window", return_value=True) as window,
        ):
            result = svc.run("SECRET_TASK", detach=True)
        self.assertEqual(result, {"child_id": JOB, "status": "started"})
        launch.assert_called_once()
        window.assert_called_once_with(Path("/tmp/session/children") / JOB)

    def test_window_failure_does_not_break_sync_run(self):
        svc = self._service()
        svc.sequential = Mock(return_value={"child_id": JOB, "status": "finished"})
        with (
            patch.object(orch.background, "reserve", self._reserve()),
            patch.object(orch.transfer, "prepare"),
            patch.object(orch.background, "save"),
            patch.object(orch, "open_child_window", side_effect=OSError("no gui")),
        ):
            self.assertEqual(svc.run("task")["status"], "finished")
        svc.sequential.assert_called_once()

    def test_disabled_window_never_opens(self):
        svc = self._service(child_window=False)
        with patch.object(orch, "open_child_window") as opener:
            self.assertFalse(svc._open_window(Path("/tmp") / JOB))
        opener.assert_not_called()

    def test_child_profile_strips_child_window(self):
        settings = {"child_window": True}
        model = Mock()
        model.to_dict.return_value = {}
        profile = orch.child_profile(settings, Path("/tmp/work"), model, [], 100, 80, "K")
        self.assertNotIn("child_window", json.dumps(profile))
        self.assertEqual(settings, {"child_window": True})  # caller dict untouched
