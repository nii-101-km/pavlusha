import unittest
from unittest.mock import MagicMock, Mock, patch

from pavcore.types import ProcessCleanupError
from pavlusha.backends.bubblewrap.gui import GuiError, GuiRuntime
from pavlusha.modules.gui import Gui
from pavlusha.services.gui import GuiService
from pavlusha.services.sandbox import Display


def _runtime(*, alive=True, display=True):
    runtime = GuiRuntime.__new__(GuiRuntime)
    runtime.latest = object()  # stale frame that must be cleared
    runtime.display = MagicMock() if display else None
    runtime.process = MagicMock()
    runtime.process.poll.return_value = None if alive else 0
    runtime.perform = MagicMock(return_value=({"action": "view_gui"}, ("fresh text", "data:image/png;base64,AAA")))
    return runtime


class DexterGuiTests(unittest.TestCase):
    def setUp(self):
        runner = patch("pavlusha.backends.bubblewrap.dexter_runner.run_dexter")
        self.run_dexter = runner.start()
        self.addCleanup(runner.stop)

    def test_no_grant_by_default(self):
        gui = Gui()
        self.assertIsNone(gui.dexter_port)
        gui.service = MagicMock()
        outcome = gui.call("gui_act", {"instruction": "click the button"})
        self.assertEqual(outcome.result, {"error": "gui_act_not_granted"})
        gui.service.perform_dexter.assert_not_called()
        gui.service.perform.assert_not_called()
        self.assertNotIn("gui_act", [t.name for t in gui.tools])
        self.assertEqual([(t.name, t.arguments) for t in gui.tools],
                         [(t.name, t.arguments) for t in Gui(1234).tools if t.name != "gui_act"])

    def test_invalid_port_rejected(self):
        for bad in (True, False, 0, -1, 65536, "1234", 1.5, 1234.0):
            with self.subTest(port=bad), self.assertRaises(ValueError):
                Gui(bad)
        self.assertEqual(Gui(1).dexter_port, 1)
        self.assertEqual(Gui(65535).dexter_port, 65535)

    def test_granted_gui_act_schema_is_instruction_only(self):
        gui = Gui(1234)
        tool, = [t for t in gui.tools if t.name == "gui_act"]
        self.assertEqual(tool.arguments, {
            "type": "object", "required": ["instruction"], "additionalProperties": False,
            "properties": {"instruction": {"type": "string", "minLength": 1, "maxLength": 300}}})

    def test_gui_call_forwards_cancellation_and_preserves_observation(self):
        gui = Gui(4321)
        gui.service = MagicMock()
        gui.service.perform_dexter.return_value = ({"status": "complete"}, ("text", "url"))
        ctx = Mock()
        ctx.should_cancel = lambda: True
        outcome = gui.tools[-1].invoke({"instruction": "click the button"}, ctx)
        gui.service.perform_dexter.assert_called_once_with(4321, "click the button", ctx.should_cancel)
        self.assertEqual(outcome.result, {"status": "complete"})
        observations = getattr(outcome, "observations", ())
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0].lifetime, "next_request")

    def test_service_no_display(self):
        service = GuiService()
        service.display = None
        result, frame = service.perform_dexter(1234, "click", lambda: False)
        self.assertIn("error", result)
        self.assertIsNone(frame)

    def test_service_forwards_to_display(self):
        service = GuiService()
        service.display = MagicMock()
        service.display.perform_dexter.return_value = ({"status": "complete"}, ("t", "u"))
        cancelled = lambda: False
        self.assertEqual(service.perform_dexter(1234, "click", cancelled), ({"status": "complete"}, ("t", "u")))
        service.display.perform_dexter.assert_called_once_with(1234, "click", cancelled)

    def test_display_protocol_has_perform_dexter(self):
        self.assertTrue(hasattr(Display, "perform_dexter"))

    def test_runtime_success_clears_stale_and_fresh_screenshot(self):
        runtime = _runtime()
        seen_latest = []
        def run(display, port, instruction, cancelled=None):
            seen_latest.append(runtime.latest)
            return {"status": "complete", "steps": 1, "seconds": 1.0}
        self.run_dexter.side_effect = run
        result, frame = runtime.perform_dexter(1234, "click the button", lambda: False)
        self.assertEqual(result, {"status": "complete", "steps": 1, "seconds": 1.0})
        self.assertEqual(frame, ("fresh text", "data:image/png;base64,AAA"))
        self.assertEqual(seen_latest, [None])
        self.run_dexter.assert_called_once()
        runtime.perform.assert_called_once_with("view_gui", {"delay": 0.1})

    def test_runtime_no_live_app_does_not_run_dexter(self):
        runtime = _runtime(alive=False)
        result, frame = runtime.perform_dexter(1234, "click")
        self.assertIn("error", result)
        self.assertIsNone(frame)
        self.run_dexter.assert_not_called()
        runtime.perform.assert_not_called()

    def test_runtime_no_display_does_not_run_dexter(self):
        runtime = _runtime(display=False)
        result, frame = runtime.perform_dexter(1234, "click")
        self.assertIn("error", result)
        self.assertIsNone(frame)
        self.run_dexter.assert_not_called()
        runtime.perform.assert_not_called()

    def test_runtime_partial_error_still_takes_fresh_screenshot(self):
        runtime = _runtime()
        self.run_dexter.return_value = {"error": "Dexter timed out. Check the display before retrying."}
        result, frame = runtime.perform_dexter(1234, "click")
        self.assertEqual(result, {"error": "Dexter timed out. Check the display before retrying."})
        self.assertEqual(frame, ("fresh text", "data:image/png;base64,AAA"))
        runtime.perform.assert_called_once_with("view_gui", {"delay": 0.1})

    def test_runtime_capture_failure_preserves_result_without_details_or_replay(self):
        runtime = _runtime()
        self.run_dexter.return_value = {"error": "Dexter timed out. Check the display before retrying."}
        runtime.perform.side_effect = GuiError("secret capture detail")
        result, frame = runtime.perform_dexter(1234, "click")
        self.assertIn("Screenshot unavailable", result.pop("observation"))
        self.assertEqual(result, {"error": "Dexter timed out. Check the display before retrying."})
        self.assertNotIn("secret", str(result))
        self.assertIsNone(frame)
        self.run_dexter.assert_called_once()
        runtime.perform.assert_called_once_with("view_gui", {"delay": 0.1})

    def test_runtime_capture_returning_no_frame_preserves_result(self):
        runtime = _runtime()
        self.run_dexter.return_value = {"status": "complete"}
        runtime.perform.return_value = ({"action": "view_gui"}, None)
        result, frame = runtime.perform_dexter(1234, "click")
        self.assertIn("Screenshot unavailable", result.pop("observation"))
        self.assertEqual(result, {"status": "complete"})
        self.assertIsNone(frame)

    def test_runtime_propagates_process_cleanup_error(self):
        runtime = _runtime()
        self.run_dexter.side_effect = ProcessCleanupError("cleanup")
        with self.assertRaises(ProcessCleanupError):
            runtime.perform_dexter(1234, "click")
        runtime.perform.assert_not_called()

    def test_runtime_invalid_instruction_does_not_run_dexter(self):
        runtime = _runtime()
        for bad in ("", "x" * 301, None, 42):
            with self.subTest(instruction=bad):
                result, frame = runtime.perform_dexter(1234, bad)
                self.assertIn("error", result)
                self.assertIsNone(frame)
        self.run_dexter.assert_not_called()


if __name__ == "__main__":
    unittest.main()
