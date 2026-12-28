import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from pavlusha.job_watch import job_directory, sanitize, validate_job_id, watch_job

JOB = "a" * 32


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, (dict, list)):
        path.write_text(json.dumps(data), encoding="utf-8")
    else:
        path.write_text(data, encoding="utf-8")


class JobWatchTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.job = self.root / JOB
        self.out = io.StringIO()
        self.clock = iter([1000.0, 1001.0, 1002.0, 1003.0, 1004.0, 1005.0, 1006.0, 1007.0])

    def _now(self):
        return next(self.clock, 1008.0)

    def _watch(self, **kwargs):
        kwargs.setdefault("sleep", lambda _seconds: None)
        kwargs.setdefault("now", self._now)
        kwargs.setdefault("out", self.out)
        return watch_job(self.root, JOB, **kwargs)

    def test_invalid_id_rejected_before_access(self):
        for bad in ("../bad", "A" * 32, "a" * 31, "", None, 123):
            with self.assertRaises(ValueError):
                validate_job_id(bad)
            with self.assertRaises(ValueError):
                job_directory(self.root, bad)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_files_then_finished_without_leaking_task(self):
        _write(self.job / "job.json", {"worker": "w", "task": "SECRET_TASK"})
        _write(self.job / "result.json", {"status": "running"})
        calls = {"n": 0}

        def sleep(_seconds):
            calls["n"] += 1
            if calls["n"] == 1:
                _write(self.job / "result.json", {"status": "finished", "message": "done\x1b[31m ok"})

        self.assertEqual(self._watch(sleep=sleep), "finished")
        text = self.out.getvalue()
        self.assertIn("status=running", text)
        self.assertIn("result (finished): done ok", text)
        self.assertNotIn("SECRET_TASK", text)
        self.assertNotIn("\x1b", text)

    def test_actions_speed_and_question(self):
        _write(self.job / "result.json", {"status": "running"})
        _write(
            self.job / "session" / "session.json",
            {
                "state": {
                    "history": [
                        {
                            "turn_id": 1,
                            "action": {"action": "read_file", "path": "/secret/path"},
                            "result": {"value": {"text": "FILE_CONTENT"}},
                        },
                        {
                            "turn_id": 2,
                            "action": {"action": "write_file"},
                            "result": {"value": {"error": "boom\x07"}},
                        },
                    ]
                }
            },
        )
        _write(self.job / "session" / "llama-server.log", "PAVLUSHA_REQUEST x n_gen = 42, tg = 12.5\n")
        calls = {"n": 0}

        def sleep(_seconds):
            calls["n"] += 1
            if calls["n"] == 1:
                _write(self.job / "result.json", {"status": "question", "message": "price?"})

        self.assertEqual(self._watch(sleep=sleep), "question")
        text = self.out.getvalue()
        self.assertIn("turn 1: read_file", text)
        self.assertIn("turn 2: write_file  error: boom", text)
        self.assertIn("generation=42 tokens, 12.5 tok/s", text)
        self.assertIn("result (question): price?", text)
        self.assertNotIn("/secret/path", text)
        self.assertNotIn("FILE_CONTENT", text)

    def test_log_is_incremental_and_replacement_resets(self):
        _write(self.job / "result.json", {"status": "running"})
        log = self.job / "session" / "llama-server.log"
        _write(log, "n_gen = 10, tg = 5.0\n")
        calls = {"n": 0}

        def sleep(_seconds):
            calls["n"] += 1
            if calls["n"] == 1:
                with log.open("a", encoding="utf-8") as handle:
                    handle.write("n_gen = 20, tg = 7.5\n")
            elif calls["n"] == 2:
                _write(log, "n_gen = 3, tg = 1.5\n")  # replaced/truncated
            elif calls["n"] == 3:
                _write(self.job / "result.json", {"status": "failed", "message": "bad"})

        self.assertEqual(self._watch(sleep=sleep), "failed")
        text = self.out.getvalue()
        self.assertIn("generation=20 tokens, 7.5 tok/s", text)
        self.assertIn("generation=3 tokens, 1.5 tok/s", text)
        self.assertIn("result (failed): bad", text)

    def test_ctrl_c_stops_only_observation(self):
        _write(self.job / "result.json", {"status": "running"})

        def interrupt(_seconds):
            raise KeyboardInterrupt

        self.assertEqual(self._watch(sleep=interrupt), "interrupted")
        self.assertIn("Observation stopped", self.out.getvalue())
        self.assertEqual(json.loads((self.job / "result.json").read_text())["status"], "running")

    def test_sanitize_strips_controls_and_truncates(self):
        self.assertEqual(sanitize("a\x1b[31mb\x00c"), "abc")
        self.assertTrue(sanitize("x" * 10, limit=3).endswith("..."))


if __name__ == "__main__":
    unittest.main()
