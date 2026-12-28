import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pavcore import ModelModule
from pavcore.types import AgentError, ProviderTurn

from pavlusha.assembly import assemble


class Script:
    def __init__(self, *steps):
        self.steps = iter(steps)
        self.requests = []

    def worker_completion(self, messages, **options):
        schema = options["response_format"]["json_schema"]["schema"]
        self.requests.append(([s["properties"]["action"]["const"] for s in schema.get("anyOf", [schema])], messages))
        return ProviderTurn(json.dumps(next(self.steps)), "", "stop")


INIT = dict(action="project_init", work=[dict(objective="create", status="ACTIVE"),
                                        dict(objective="verify", status="PLANNED")])
SHELL = dict(action="shell", command="echo ok >> result")
FINISH = dict(action="finish", summary="done")
DONE = [dict(op="update_work", id=i, status="DONE", evidence=["result"]) for i in ("W001", "W002")]


class ClassicTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name) / "work"
        self.work.mkdir()
        self.session = Path(tmp.name) / "session"

    def agent(self, model, **options):
        return assemble(ModelModule(model), self.work, self.session, "test", **options)

    def test_resume_review_and_real_shell(self):
        first = Script(INIT, FINISH, SHELL)
        with self.agent(first, review_every=1) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("test")
            self.assertIn("available: project_init.", first.requests[0][1][-1]["content"])
            self.assertEqual(agent.session.read_history()[1]["result"]["value"]["error"], "unfinished_work")
        self.assertEqual((self.work / "result").read_text(), "ok\n")
        second = Script(dict(action="project_review_complete", handoff="verified", changes=DONE), FINISH)
        with self.agent(second, resume=True, review_every=1) as agent:
            self.assertEqual(agent.chat("test"), "done")
            self.assertIn("available: project_review_complete.", second.requests[0][1][-1]["content"])
        self.assertEqual((self.work / "result").read_text(), "ok\n")

    def test_cannot_bypass_plan(self):
        with self.agent(Script(SHELL)) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("test")
            value = agent.session.read_history()[0]["result"]["value"]
            self.assertEqual(value["error"], "invalid_action")
        self.assertFalse((self.work / "result").exists())

    def test_pending_refused(self):
        with patch("pavlusha.backends.bubblewrap.run_shell", side_effect=KeyboardInterrupt):
            with self.agent(Script(SHELL), project=False) as agent:
                with self.assertRaises(KeyboardInterrupt):
                    agent.chat("test")
        with self.assertRaisesRegex(AgentError, "Uncertain"):
            self.agent(Script(), resume=True, project=False)

    def test_lock_and_identity(self):
        with self.agent(Script(FINISH), project=False) as agent:
            with self.assertRaises(BlockingIOError):
                self.agent(Script())
            agent.chat("test")
        with self.assertRaisesRegex(AgentError, "mismatch"):
            self.agent(Script(), resume=True)
        with self.agent(Script(), resume=True, project=False) as agent:
            self.assertEqual(agent.modules["journal"].finished, "done")

    def test_repetition(self):
        script = Script(INIT, *([FINISH] * 3), dict(action="project_update", changes=DONE), FINISH)
        with self.agent(script) as agent:
            self.assertEqual(agent.chat("test"), "done")
        self.assertIn("repeated three times", str(script.requests[4][1]))

    def test_nested_directory(self):
        self.session = self.work / "nested"
        with self.assertRaises(ValueError):
            self.agent(Script())

    def test_interactive_pause_resume(self):
        script = Script(dict(action="ask_user", question="Which file?"))
        with self.agent(script, project=False, ask=True) as agent:
            self.assertEqual(agent.chat("test"), "Which file?")
        with self.agent(Script(FINISH), project=False, ask=True, resume=True) as agent:
            journal = agent.modules["journal"]
            self.assertEqual(journal.question, "Which file?")
            self.assertEqual(agent.chat("file.txt"), "done")
            self.assertIsNone(journal.question)

    def test_process_cleanup(self):
        script = Script(INIT, dict(action="process_start", command="exec sleep 60"))
        with self.agent(script) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("test")
            manager = agent.modules["sandbox"].backend.manager
            process = next(iter(manager.entries.values()))["process"]
            self.assertIsNone(process.poll())
        self.assertIsNotNone(process.poll())
        self.assertFalse(manager.monitor.is_alive())

    def test_network_permission(self):
        script = Script(INIT, dict(action="process_start", command="true", network=True))
        with self.agent(script) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("test")
            result = agent.session.read_history()[-1]["result"]["value"]
            self.assertIn("not_granted", result["error"])

    def test_sandbox_helper(self):
        (self.work / "input").write_text("ok\n")
        script = Script(dict(action="shell", command="pavlusha-tools read input"), FINISH)
        with self.agent(script, project=False) as agent:
            agent.chat("test")
            result = agent.session.read_history()[0]["result"]["value"]
            self.assertEqual(result["exit_code"], 0, result["stderr"])
            self.assertEqual(result["stdout"], "1: ok\n")
            helper = agent.modules["sandbox"].backend.helper
        self.assertFalse(helper.exists())
