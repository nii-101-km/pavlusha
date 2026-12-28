import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

from pavcore import ModelModule
from pavcore.model_backend import ProviderContextOverflow
from pavcore.types import ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.services.live import LiveConsoleRenderer
from pavlusha.services.results import ShellResult
from pavlusha.services.sandbox import Capabilities


class DiagnosticsTests(unittest.TestCase):
    capabilities = Capabilities("Example", "workspace")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.directory = self.root / "session"
        self.stderr = io.StringIO()
        self.steps = [dict(action="finish", summary="done")]
        self.calls = []

    def shell(self, command, **options):
        self.assertIn("printf ok", self.stderr.getvalue())
        return ShellResult(command, False, 0, False, "ok\n", "", 0, 3, 0)

    def worker_completion(self, messages, **options):
        self.calls.append(messages)
        if options.get("on_delta"):
            options["on_delta"]("reasoning", "Проверяю.")
            options["on_delta"]("content", "DRAFT ONLY")
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return ProviderTurn(json.dumps(step), "", "stop", prompt_tokens=50, completion_tokens=5)

    def execute(self, observe=None, **options):
        with (
            redirect_stderr(self.stderr),
            assemble(
                ModelModule(self),
                self.work,
                self.directory,
                "PRIVATE TASK",
                backend=Mock(capabilities=self.capabilities, run=self.shell),
                project=False,
                **options,
            ) as agent,
        ):
            return agent.chat("PRIVATE TASK", on_event=observe)

    def records(self, name="events"):
        return [
            json.loads(line) for line in (self.directory / (name + ".jsonl")).read_text().splitlines()
        ]

    def test_live_and_external_observer(self):
        self.steps.insert(0, dict(action="shell", command="printf ok"))
        observed = []
        self.assertEqual(self.execute(lambda e, d: observed.append(e), live=True), "done")
        console = self.stderr.getvalue()
        for text in (
            "modules",
            "STEP 1/",
            "Проверяю.",
            "SHELL",
            "ok\n",
            "FINISH",
            "prompt 50/",
            "COMPLETE",
        ):
            self.assertIn(text, console)
        self.assertNotIn("DRAFT ONLY", console)
        self.assertEqual(observed.count("action_completed"), 2)
        events = self.records()
        self.assertEqual(events[0]["server_trace"], "journal_only")
        self.assertEqual(events[0]["request_id"], self.records("generation")[1]["request_id"])
        self.assertEqual(self.records("generation")[1]["text"], "DRAFT ONLY")
        self.assertNotIn("PRIVATE TASK", str(events))
        self.assertNotIn("printf ok", str(events))
        self.assertNotIn(events[0]["request_id"], str(self.calls))
        self.assertIsNotNone(datetime.fromisoformat(events[0]["timestamp_utc"]).utcoffset())

    def test_error_and_retry(self):
        self.request_trace_marker = Mock()
        self.steps.insert(0, ProviderContextOverflow())
        self.steps.insert(0, dict(action="shell", command="printf ok"))
        self.execute(live=True)
        markers = [call.kwargs for call in self.request_trace_marker.call_args_list]
        self.assertEqual([m["phase"] for m in markers], ["begin", "end"] * 3)
        requests = [r for r in self.records() if r["kind"] == "request"]
        self.assertEqual([r["context_epoch"] for r in requests], [0, 0, 1])
        self.assertEqual([r["turn_id"] for r in requests], [1, 2, 2])
        self.assertEqual(len(set(r["request_id"] for r in requests)), 3)
        for i, marker in enumerate(markers):
            for key in ("request_id", "turn_id", "context_epoch", "session_id"):
                self.assertEqual(marker[key], requests[i // 2][key])
        self.assertEqual(self.records()[-1]["request"]["request_id"], markers[-1]["request_id"])

    def test_unavailable_marker(self):
        self.request_trace_marker = Mock(side_effect=OSError("missing log"))
        self.assertEqual(self.execute(), "done")
        self.assertFalse((self.directory / "generation.jsonl").exists())
        self.assertFalse(self.stderr.getvalue())
        self.assertEqual(
            [r["phase"] for r in self.records() if r["kind"] == "server_trace_unavailable"],
            ["begin", "end"],
        )

    def test_disabled_trace(self):
        self.request_trace_marker = Mock()
        self.live_content_deltas = True
        self.execute(live=True, request_trace=False)
        self.request_trace_marker.assert_not_called()
        self.assertFalse((self.directory / "events.jsonl").exists())
        self.assertIn("RESPONSE DRAFT", self.stderr.getvalue())
        self.assertEqual(self.records("generation")[0]["turn_id"], 1)

    def test_no_replay_after_failure(self):
        self.steps.insert(0, TimeoutError("PRIVATE TASK"))
        self.steps.insert(0, dict(action="shell", command="printf ok"))
        with self.assertRaises(TimeoutError):
            self.execute(live=True)
        before = self.records()
        self.assertEqual(before[-1]["kind"], "request_failed")
        self.assertNotIn("PRIVATE TASK", str(before))
        self.execute(resume=True)
        events = self.records()
        self.assertEqual(len(events), len(before) + 3)
        self.assertEqual(events[-1]["session_id"], before[0]["session_id"])
        self.assertEqual(events[-1]["turn_id"], 2)

    def test_render_errors_and_process(self):
        renderer = LiveConsoleRenderer(stream=self.stderr, color=False)
        renderer.turn_result(1, {}, dict(process_id="P1", state="exited", exit_code=-15))
        self.assertNotIn("✗", self.stderr.getvalue())
        renderer.turn_result(2, {}, dict(exit_code=1, stderr="failed"))
        renderer.turn_result(3, {}, dict(error="denied", detail="no access"))
        self.assertIn("✗", self.stderr.getvalue())
        self.assertIn("denied: no access", self.stderr.getvalue())
