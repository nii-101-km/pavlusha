import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavcore import ModelModule
from pavcore.model_backend import ProviderContextOverflow
from pavcore.types import ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.services.results import ShellResult
from pavlusha.services.retention import TokenWindow
from pavlusha.services.sandbox import Capabilities

INIT = dict(action="project_init", work=[dict(objective="create", status="ACTIVE"),
                                        dict(objective="verify", status="PLANNED")])
WRITE = dict(action="shell", command="write once")
REVIEW = dict(action="project_review_complete", handoff="Already written. Check output.")
DONE = dict(action="project_update", changes=[
    dict(op="update_work", id=i, status="DONE", evidence=["output"]) for i in ("W001", "W002")])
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
        return ShellResult(command, False, 0, False, "unique output", "", 0, 13, 0)


class ContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.backend = Backend()
        self.requests = []
        self.events = []

    def agent(self, *steps, **options):
        self.steps = iter(steps)
        return assemble(ModelModule(self), self.work, self.root / "session", "original task",
                        backend=self.backend, **options)

    def worker_completion(self, messages, **options):
        schema = options["response_format"]["json_schema"]["schema"]
        names = [s["properties"]["action"]["const"] for s in schema.get("anyOf", [schema])]
        self.requests.append((names, str(messages)))
        step = next(self.steps)
        if isinstance(step, Exception):
            raise step
        action, tokens = step if isinstance(step, tuple) else (step, 100)
        return ProviderTurn(json.dumps(action), "reasoning", "stop", prompt_tokens=tokens)

    def observe(self, event, data):
        if event == "context_compacted":
            self.events.append(data)

    def test_project_prefix_stays_frozen_until_compaction(self):
        path = self.work / "first.py"
        path.write_text("def old_symbol(): pass\n")
        seen = []

        def observe(event, data):
            if event == "request":
                seen.append([m["content"] for m in data["messages"]])
                if len(seen) == 1:
                    path.write_text("def new_symbol(): pass\n")

        with self.agent(INIT, WRITE, REVIEW, DONE, FINISH, history_high=2) as agent:
            self.assertEqual(agent.chat("original task", on_event=observe), "done")
        first, normal, review, reset, last = seen
        self.assertEqual(first[1:4], normal[1:4])
        self.assertEqual(first[1:4], review[1:4])
        self.assertIn("No plan was present", first[2])
        self.assertIn("old_symbol", first[3])
        self.assertIn("INITIAL PROJECT PLAN REQUIRED", first[-2])
        self.assertNotIn("INITIAL PROJECT PLAN REQUIRED", str(normal))
        self.assertIn("W001", normal[-1])
        self.assertIn("PROJECT CHECKPOINT REQUIRED", review[-2])
        self.assertNotIn("PROJECT CHECKPOINT REQUIRED", str(reset[1:]))
        self.assertIn("W001", reset[2])
        self.assertIn("Already written", reset[3])
        self.assertIn("new_symbol", reset[4])
        self.assertEqual(reset[1:5], last[1:5])
        self.assertTrue(last[-1].startswith("RESULT:"))

    def test_periodic_review_does_not_replace_prefix(self):
        requests = []
        def observe(event, data):
            if event == "request":
                requests.append([m["content"] for m in data["messages"]])
        with self.agent(INIT, WRITE, REVIEW, DONE, FINISH, review_every=1) as agent:
            agent.chat("original task", on_event=observe)
        self.assertIn("reason: periodic", requests[2][-2])
        self.assertIn("Already written", requests[3][-1])
        self.assertTrue(all(r[1:3] == requests[0][1:3] for r in requests))
        self.assertNotIn("CHECKPOINT HANDOFF", str(requests[3]))

    def test_external_prefix_and_tail_across_retry_and_manual_reset(self):
        from pavcore import Module

        class Notes(Module):
            name = "notes"
            snapshots = 0
            turns = 0

            def context_prefix(self):
                self.snapshots += 1
                yield dict(role="user", content=f"snapshot {self.snapshots}")

            def prepare_turn(self, tools, messages):
                self.turns += 1
                messages.append(dict(role="user", content=f"current {self.turns}"))
                return tools

        notes = Notes()
        captured = []
        def observe(event, data):
            if event == "request":
                captured.append([m["content"] for m in data["messages"]])
        with self.agent({"action": "missing"}, WRITE, FINISH, FINISH, FINISH,
                        project=False, extensions=lambda **kw: [notes]) as agent:
            agent.chat("original task", on_event=observe)
            agent.chat("follow-up", on_event=observe)
            agent.session.reset_context()
            agent.chat("new task", on_event=observe)
        self.assertEqual(notes.snapshots, 2)
        for i, messages in enumerate(captured, 1):
            self.assertEqual(messages[2], "snapshot 1" if i < 5 else "snapshot 2")
            self.assertEqual(messages[-1], f"current {i}")
            self.assertNotIn(f"current {i-1}", messages)
        self.assertEqual(captured[3][-2], "follow-up")

    def test_prefix_rejects_system_messages(self):
        from pavcore import Module

        class Bad(Module):
            name = "bad"
            def context_prefix(self):
                yield dict(role="system", content="external data")
        with self.agent(FINISH, project=False, extensions=lambda **kw: [Bad()]) as agent:
            with self.assertRaisesRegex(TypeError, "context_prefix"):
                agent.chat("original task")
        self.assertFalse(self.requests)

    def test_review_keeps_schema_and_system_and_restricts_only_the_tail(self):
        from unittest.mock import patch
        captured = []
        def observe(event, data):
            if event == "request":
                captured.append(data["messages"])
        with patch.object(self, "worker_completion", wraps=self.worker_completion) as worker:
            with self.agent(INIT, WRITE, REVIEW, DONE, FINISH, review_every=1) as agent:
                agent.chat("original task", on_event=observe)
        schemas = [call.kwargs["response_format"] for call in worker.call_args_list]
        self.assertEqual(len(schemas), 5)
        self.assertTrue(all(schema == schemas[0] for schema in schemas))
        self.assertTrue(all(m[0] == captured[0][0] for m in captured))
        self.assertIn("available: project_init.", captured[0][-1]["content"])
        self.assertIn("available: project_review_complete.", captured[2][-1]["content"])
        self.assertIn("unique output", str(captured[2][:-2]))
        for i in (1, 3, 4):
            self.assertNotIn("RESTRICTED MODE:", str(captured[i]))

    def test_review_cannot_dispatch_advertised_shell(self):
        with self.agent(INIT, WRITE, WRITE, REVIEW, DONE, FINISH, review_every=1) as agent:
            self.assertEqual(agent.chat("original task"), "done")
            rejected = agent.session.read_history()[2]["result"]["value"]
        self.assertEqual(rejected["error"], "invalid_action")
        self.assertIn("available: project_review_complete.", self.requests[3][1])
        self.assertEqual(self.backend.commands, ["write once"])

    def test_usage_review_resume(self):
        with self.agent(INIT, (WRITE, 850), REVIEW, context_tokens=1000, review_every=0) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("original task", on_event=self.observe)
            self.assertIn("available: project_review_complete.", self.requests[2][1])
            self.assertIn("unique output", self.requests[2][1])
            self.assertEqual(self.events[0]["reason"], "context_high")
            self.assertEqual(len(agent.session.read_history()), 3)
        with self.agent(DONE, FINISH, resume=True, context_tokens=1000, review_every=0) as agent:
            self.assertEqual(agent.chat("original task"), "done")
            self.assertIn("Already written", self.requests[-1][1])
            self.assertIn("original task", self.requests[-1][1])
            self.assertIn("W001", self.requests[-1][1])
            self.assertEqual(agent.session.read_history()[1]["action"], WRITE)
        self.assertEqual(self.backend.commands, ["write once"])

    def test_confirmed_overflow_no_reexecution(self):
        with self.agent(INIT, WRITE, ProviderContextOverflow(), DONE, FINISH) as agent:
            self.assertEqual(agent.chat("original task", on_event=self.observe), "done")
            self.assertEqual(self.events, [dict(reason="provider_overflow", through=2, retained=0)])
            self.assertIn("unique output", self.requests[2][1])
            retry = self.requests[3][1]
            self.assertNotIn("unique output", retry)
            self.assertNotIn("PROJECT MAP", retry)
            self.assertIn("original task", retry)
            self.assertIn("W001", retry)
            self.assertIn("Last recorded action", retry)
            self.assertEqual(self.backend.commands, ["write once"])

    def test_stop_after_second_rejection(self):
        with self.agent(WRITE, ProviderContextOverflow(), ProviderContextOverflow(), project=False) as agent:
            with self.assertRaises(ProviderContextOverflow):
                agent.chat("original task")
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(len(agent.session.read_history()), 1)

    def test_other_failures_never_retried(self):
        with self.agent(WRITE, TimeoutError(), project=False) as agent:
            with self.assertRaises(TimeoutError):
                agent.chat("original task")
            self.assertEqual(len(self.requests), 2)

    def test_interactive_answer_survives(self):
        ask = dict(action="ask_user", question="Which format?")
        with self.agent(ask, WRITE, FINISH, project=False, ask=True, history_high=1) as agent:
            self.assertEqual(agent.chat("original task"), "Which format?")
            self.assertEqual(agent.chat("plain text"), "done")
            for text in ("original task", "Which format?", "plain text"):
                self.assertIn(text, self.requests[-1][1])

    def test_long_simple_task(self):
        commands = [dict(action="shell", command=f"step {i}") for i in range(60)]
        with self.agent(*commands, FINISH, project=False, history_high=8, max_steps=150) as agent:
            agent.chat("original task", on_event=self.observe)
            self.assertEqual(len(self.events), 7)
            self.assertEqual(len(agent.session.read_history()), 62)
            self.assertNotIn("step 0", self.requests[-1][1])
            self.assertIn("step 59", self.requests[-1][1])
            self.assertIn("original task", self.requests[-1][1])
            self.assertEqual(self.backend.commands, [step["command"] for step in commands])

    def test_review_waits_for_acceptance_across_restart(self):
        rejected = dict(action="project_review_complete", handoff="  ")
        with self.agent(INIT, WRITE, rejected, history_high=2) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("original task")
            self.assertEqual(agent.modules["context"].after, 0)
        with self.agent(REVIEW, DONE, FINISH, resume=True, history_high=2) as agent:
            self.assertEqual(agent.chat("original task"), "done")
            self.assertIn("available: project_review_complete.", self.requests[-3][1])
            self.assertIn("unique output", self.requests[-3][1])
            self.assertNotIn("unique output", self.requests[-2][1])
            self.assertEqual(self.backend.commands, ["write once"])

    def test_emergency_restart(self):
        with self.agent(WRITE, ProviderContextOverflow(), dict(action="shell", command="verify"),
                        project=False) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("original task")
        with self.agent(FINISH, project=False, resume=True) as agent:
            agent.chat("original task")
            self.assertNotIn("write once", self.requests[-1][1])
            self.assertIn("verify", self.requests[-1][1])
            self.assertEqual(self.backend.commands, ["write once", "verify"])

    def test_corrupt_window(self):
        with self.agent(WRITE, project=False) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("original task")
        path = self.root / "session/session.json"
        record = json.loads(path.read_text())
        record["window"]["after"] = 100
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(RuntimeError, "Invalid working context"):
            self.agent(FINISH, project=False, resume=True)

    def test_small_usage_does_not_trigger_review(self):
        with self.agent(INIT, (WRITE, 849), DONE, FINISH, context_tokens=1000) as agent:
            self.assertEqual(agent.chat("original task", on_event=self.observe), "done")
            self.assertEqual(self.events, [])

    def test_recent_three_complete_turns(self):
        commands = [dict(action="shell", command=f"step {i}") for i in range(4)]
        with self.agent(*commands, FINISH, project=False, history_high=4, recent_messages=True) as agent:
            agent.chat("original task", on_event=self.observe)
            self.assertEqual(self.events[0]["retained"], 3)
            self.assertNotIn("step 0", self.requests[-1][1])
            for i in range(1, 4):
                self.assertIn(f"step {i}", self.requests[-1][1])

    def test_tokenizer_failure_resume_and_partial_turn(self):
        options = dict(project=False, history_high=1, context_tokens=1000,
                       token_window={"tokenizer_url": "http://localhost:9000"})
        with patch("pavlusha.services.retention.urlopen", side_effect=OSError("offline")):
            with self.agent(WRITE, **options) as agent:
                with self.assertRaisesRegex(RuntimeError, "tokenizer failed"):
                    agent.chat("original task")
        with patch.object(TokenWindow, "count", return_value=300) as count:
            with self.agent(resume=True, **options) as agent:
                with self.assertRaises(StopIteration):
                    agent.chat("original task", on_event=self.observe)
                self.assertEqual(self.events[-1]["content_tokens"], 300)
                count.assert_called_once()
            with self.agent(FINISH, resume=True, **options) as agent:
                self.assertEqual(agent.chat("original task"), "done")
                count.assert_called_once()
                self.assertIn("unique output", self.requests[-1][1])
                self.assertNotIn("'role': 'assistant'", self.requests[-1][1])
                self.assertIn("original task", self.requests[-1][1])
        self.assertEqual(self.backend.commands, ["write once"])

    def test_token_threshold_and_overflow(self):
        with patch.object(TokenWindow, "count", return_value=50) as count:
            with self.agent((WRITE, 500), ProviderContextOverflow(), FINISH,
                            project=False, context_tokens=1000, history_context_high=0.5,
                            token_window={"tokenizer_url": "http://localhost"}) as agent:
                agent.chat("original task", on_event=self.observe)
                self.assertEqual(self.events[0]["reason"], "context_high")
                self.assertEqual(count.call_count, 3)
                self.assertIn("unique output", self.requests[1][1])
                self.assertNotIn("unique output", self.requests[2][1])
                self.assertEqual(self.backend.commands, ["write once"])

    def test_message_limits(self):
        policy = TokenWindow("http://localhost:9000/v1/", 100, {})
        self.assertEqual(policy.endpoint, "http://localhost:9000")
        history = [dict(turn_id=i, messages=[{}, {}]) for i in (1, 2)]
        for sizes, expected in [
            ([10, 15, 1], (1, 0, 25)),
            ([26], (1, 1, 26)),
            ([5, 41], (2, 0, 0)),
            ([5, 26], (1, 1, 5)),
        ]:
            with patch.object(policy, "count", side_effect=sizes):
                self.assertEqual(policy.choose(history, 0), expected)
        for settings in (dict(retain_fraction=True), dict(single_fraction=0.1),
                         dict(context_tokens=99), dict(tokenizer_url="file:///tmp"), dict(other=True)):
            with self.assertRaises(ValueError):
                TokenWindow("http://localhost", 100, settings)
