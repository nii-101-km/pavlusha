import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pavlusha import computer

FAKE = """
import json, sys, time, pathlib
mode, state, work = sys.argv[1], pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3])
if mode == "hang":
    state.mkdir(exist_ok=True)
    (state / "session.json").write_text(json.dumps({"state": {"history": []}}))
    time.sleep(60)
state.mkdir(exist_ok=True)
(work / "a.txt").write_text("new\\n")
turns = [
    {"action": {"action": "shell", "command": "false"}, "result": {"value": {"exit_code": 1}}},
    {"action": {"action": "finish"}, "result": {"finished": True, "paused": False, "summary": "done"}},
    {"action": None, "result": None, "reply": "done"},
]
(state / "session.json").write_text(json.dumps({"state": {"history": turns}}))
"""


class ComputerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir=Path.home(), prefix=".pavlusha-test-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.work = root / "work"
        self.work.mkdir()
        (self.work / "a.txt").write_text("old\n")
        profile = root / "profile.json"
        profile.write_text(
            json.dumps({"runtime": {"preset": "glimmer-task"}, "modules": [{"factory": "shell"}]})
        )
        self.mode = "ok"
        env = {
            "PAVLUSHA_COMPUTER_HOME": str(root / "home"),
            "PAVLUSHA_COMPUTER_PROFILE": str(profile),
        }
        for mock in (
            patch.dict(os.environ, env),
            patch.object(computer, "spawn"),
            patch.object(computer, "agent_command", self.command),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        os.environ.pop(computer.MARKER, None)

    def command(self, directory, job, resume):
        return [sys.executable, "-c", FAKE, self.mode, str(directory / "state"), job["workdir"]]

    def run_job(self, job_id):
        computer.supervise(computer.job_dir(job_id))
        return computer.report(job_id, diff=True)

    def test_report_and_continue(self):
        job = computer.submit("fix", self.work, key="one")["job_id"]
        result = self.run_job(job)
        self.assertEqual((result["status"], result["summary"]), ("finished", "done"))
        self.assertEqual(result["files"]["modified"], ["a.txt"])
        self.assertEqual(result["failed_commands"], 1)
        self.assertIn("+new", result["diff"])
        self.assertTrue(computer.submit("fix", self.work, key="one")["duplicate"])
        again = computer.submit("more", previous=job)["job_id"]
        self.assertIn("done", computer.read(computer.job_dir(again) / "job.json")["prompt"])

    def test_timeout_then_explicit_resume(self):
        self.mode = "hang"
        job = computer.submit("wait", self.work, timeout=1)["job_id"]
        self.assertEqual(self.run_job(job)["status"], "timed_out")
        self.assertTrue(computer.resume(job)["resumed"])
        (computer.job_dir(job) / "cancel").touch()
        self.assertEqual(self.run_job(job)["status"], "cancelled")

    def test_lost_and_live_states(self):
        job = computer.submit("x", self.work)["job_id"]
        self.assertEqual(computer.state(computer.job_dir(job))["status"], "lost")
        with computer.locked(computer.job_dir(job) / "alive.lock"):
            self.assertEqual(computer.state(computer.job_dir(job))["status"], "queued")
            self.assertTrue(computer.submit("x", self.work)["duplicate"])

    def test_workdir_replaced_while_queued(self):
        job = computer.submit("work", self.work)["job_id"]
        directory = computer.job_dir(job)
        self.work.rename(self.work.with_name("saved"))
        other = self.work.with_name("other")
        other.mkdir()
        self.work.symlink_to(other)
        with patch.object(computer, "snapshot") as scan, patch.object(computer.subprocess, "Popen") as run:
            self.assertEqual(self.run_job(job)["status"], "failed")
            scan.assert_not_called()
            run.assert_not_called()
        self.work.unlink()
        self.work.mkdir()
        with self.assertRaises(computer.Refused):
            computer.checked_workspace(computer.read(directory / "job.json"))

    def test_workdir_replaced_before_report(self):
        job = computer.submit("work", self.work)["job_id"]
        directory = computer.job_dir(job)
        def swap(*args):
            self.work.rename(self.work.with_name("saved"))
            self.work.mkdir()
            return [sys.executable, "-c", "pass"]
        with patch.object(computer, "agent_command", swap):
            self.assertEqual(self.run_job(job)["status"], "failed")
        self.assertFalse((directory / "changes.patch").exists())
        self.assertIn("report_failed", computer.state(directory)["reason"])

    def test_no_fresh_start_when_snapshot_lost(self):
        job = computer.submit("work", self.work)["job_id"]
        directory = computer.job_dir(job)
        (directory / "started").touch()
        with self.assertRaisesRegex(computer.Refused, "missing_session"):
            computer.resume(job)
        self.assertFalse(computer.read(directory / "job.json").get("resume"))

    def test_managed_port_uses_resolved_url(self):
        for key in ("llama_server", "llama_server_config"):
            computer.write(computer.profile_path(), {"runtime": {key: "server"}})
            with patch.object(computer.socket, "create_connection") as connect:
                self.assertTrue(computer.port_busy(computer.profile_path(), "http://localhost:9000/v1"))
                connect.assert_called_once_with(("localhost", 9000), timeout=2)

    def test_refusals(self):
        for bad in (Path.home(), "/", "/tmp"):
            with self.assertRaises(computer.Refused):
                computer.submit("x", bad)
        with self.assertRaises(computer.Refused):
            computer.job_dir("../x")
        with patch.dict(os.environ, {computer.MARKER: "1"}), self.assertRaises(computer.Refused):
            computer.submit("x", self.work)


if __name__ == "__main__":
    unittest.main()
