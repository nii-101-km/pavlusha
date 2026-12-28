import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pavcore import ModelConfig, ModelModule
from pavcore.types import ProviderTurn

from pavlusha.orchestrator import Workers
from pavlusha.services.sandbox import Capabilities


class Backend:
    capabilities = Capabilities("test", "/work", workspace_tools=True)

    def start(self, workdir, access):
        pass

    def close(self):
        pass


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        profile = Path(__file__).resolve().parents[1] / "examples/worker.config.json"
        self.names = ["a=" + str(profile), "b=" + str(profile)]
        self.pool = Workers(self.root, self.names)
        self.steps = iter(
            [
                dict(action="ask_user", question="price?"),
                dict(action="finish", summary="42"),
                dict(action="finish", summary="ok"),
            ]
        )
        for mock in (
            patch.object(ModelConfig, "build", return_value=ModelModule(self)),
            patch("pavlusha.assembly.select_backend", return_value=Backend()),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def worker_completion(self, messages, **options):
        return ProviderTurn(json.dumps(next(self.steps)), "", "stop")

    def test_roundtrip(self):
        question = self.pool.ask("a", "check", {"input.txt": "hello"})
        self.assertEqual(question["status"], "question")
        job = question["job_id"]
        other = Workers(self.root, self.names)
        with self.assertRaises(ValueError):
            other.ask("b", "42", job_id=job)
        with self.assertRaises(ValueError):
            other.ask("a", "42", {"new": "bad"}, job)
        result = other.ask("a", "42", job_id=job)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(result["message"], "42")
        self.assertGreater(result["turns"], question["turns"])
        self.assertEqual(result["workspace"], question["workspace"])
        self.assertEqual((Path(result["workspace"]) / "input.txt").read_text(), "hello")
        with self.assertRaisesRegex(ValueError, "outstanding"):
            other.ask("a", "again", job_id=job)
        second = other.ask("b", "other")
        self.assertNotEqual(second["workspace"], result["workspace"])
        self.assertFalse((Path(second["workspace"]) / "input.txt").exists())

    def test_reject(self):
        for files in [{"../bad": "x"}, {"/tmp/test": "x"}, {"a": 1}, {"x": "a" * 1048577}]:
            with self.assertRaises(ValueError):
                self.pool.ask("a", "check", files)
        for args in [("other", "check"), ("a", ""), ("a", "answer", None, "../bad")]:
            with self.assertRaises(ValueError):
                self.pool.ask(*args)
        with self.pool.lock, self.assertRaises(RuntimeError):
            self.pool.ask("a", "check")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_submit_question_resume_and_delivery(self):
        from pavlusha import background

        thread = "00000000-0000-0000-0000-000000000001"
        pool = Workers(self.root, self.names, thread)
        requests = []

        def start(*args, **kwargs):
            self.assertTrue(kwargs["start_new_session"])
            self.assertTrue(kwargs["pass_fds"])
            requests.append(json.load(kwargs["stdin"]))
            return type("Child", (), {"wait": lambda self: 0})()

        with patch("subprocess.Popen", side_effect=start):
            pending = pool.submit("a", "secret", {"test.txt": "private"})
        self.assertEqual(pending["status"], "queued")
        job = pending["job_id"]
        with patch("subprocess.run") as send:
            send.return_value.returncode = 0
            send.return_value.stderr = b""
            background.run(**requests.pop())
            cmd = send.call_args.args[0]
            self.assertEqual(cmd[:5], ["codex", "queue", "--thread", thread, "--message"])
            self.assertIn(job, cmd[5])
            self.assertNotIn("price?", cmd[5])
            self.assertNotIn("secret", cmd[5])
            self.assertEqual(cmd[-1], "--resume")
        result = background.status(self.root, job)
        self.assertEqual(result["status"], "question")
        self.assertEqual(result["notification"], "queued")
        with patch("subprocess.Popen", side_effect=OSError("bad")), self.assertRaises(OSError):
            pool.submit("a", "42", job_id=job)
        self.assertEqual(background.status(self.root, job), result)
        with patch("subprocess.Popen", side_effect=start):
            pool.submit("a", "42", job_id=job)
        with patch("subprocess.run") as send:
            send.return_value.returncode = 1
            background.run(**requests.pop())
        result = background.status(self.root, job)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(result["message"], "42")
        self.assertEqual(result["notification"], "failed")

    def test_locks_and_abrupt_exit(self):
        from pavlusha import background

        with background.reserve(self.root, "a"):
            with self.assertRaisesRegex(RuntimeError, "busy"):
                self.pool.submit("a", "duplicate")
            with background.reserve(self.root, "b"):
                pass
            directory = self.root / ("a" * 32)
            directory.mkdir()
            background.save(directory, dict(worker="a", job_id=directory.name, status="running"))
            self.assertEqual(background.status(self.root, directory.name)["status"], "running")
        self.assertEqual(background.status(self.root, directory.name)["status"], "failed")
        with self.assertRaises(ValueError):
            background.status(self.root, "../bad")
        with self.assertRaises(ValueError):
            Workers(self.root, self.names, "not-a-thread")

    def test_failure_notification_disabled(self):
        from pavlusha import background

        directory = self.root / ("b" * 32)
        directory.mkdir()
        with patch("subprocess.run") as send:
            background.run(directory, {"worker": "b"}, "b=/missing/pavlusha-profile.json", None)
            send.assert_not_called()
        result = background.status(self.root, directory.name)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["notification"], "disabled")

    def test_unlimited_worker(self):
        profile = self.root / "unlimited.json"
        data = json.loads(Path(self.names[0].split("=", 1)[1]).read_text())
        data["runtime"]["max_steps"] = 0
        profile.write_text(json.dumps(data))
        pool = Workers(self.root / "jobs", [f"web={profile}"])
        self.assertEqual(pool.profiles["web"][1]["max_steps"], 0)
        self.steps = iter(
            [dict(action="read_file", path=f"{i}.txt") for i in range(81)]
            + [dict(action="finish", summary="done")]
        )
        with patch("pavlusha.services.sandbox.SandboxService.workspace", return_value={"text": "ok"}):
            result = pool.ask("web", "check")
        self.assertEqual(result["status"], "finished")
        self.assertGreater(result["turns"], 80)
