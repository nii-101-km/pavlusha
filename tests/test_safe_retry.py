"""Safe pre-dispatch retry: one extra model request, never a re-execution.

Model calls are counted via ``self.requests``; tool executions via
``Backend.commands``.
"""

import json
import tempfile
import unittest
from pathlib import Path

from pavcore import ModelModule
from pavcore.model_backend import WorkerStreamInterrupted
from pavcore.types import AgentError, OutputLimitReached, ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.services.results import ShellResult
from pavlusha.services.sandbox import Capabilities


WRITE = dict(action="shell", command="write once")
FINISH = dict(action="finish", summary="done")
DRAFT = "SYNTH_DRAFT_MARKER_7f3a"


class Backend:
    capabilities = Capabilities("Example", "workspace")

    def __init__(self):
        self.commands = []
        self.fail_with = None

    def start(self, workdir, access):
        pass

    def close(self):
        pass

    def run(self, command, **options):
        self.commands.append(command)
        if self.fail_with is not None:
            raise self.fail_with
        return ShellResult(command, False, 0, False, "unique output", "", 0, 13, 0)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.session = self.root / "session"
        self.backend = Backend()
        self.steps = iter(())
        self.requests = []

    def agent(self, *steps, **options):
        self.steps = iter(steps)
        options.setdefault("project", False)
        agent = assemble(ModelModule(self), self.work, self.session,
                         "original task", backend=self.backend, **options)
        return agent

    def worker_completion(self, messages, **options):
        self.requests.append(str(messages))
        step = next(self.steps)
        if callable(step):
            step = step(options)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, ProviderTurn):
            return step
        return ProviderTurn(json.dumps(step), "reasoning", "stop")

    def snapshot(self):
        return json.loads((self.session / "session.json").read_text(encoding="utf-8"))


class SafeRetrySuccessTests(Base):
    def test_broken_json_retried_once_without_feeding_draft_back(self):
        with self.agent(ProviderTurn("{broken", DRAFT, "stop"), FINISH) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.backend.commands, [])
        self.assertNotIn(DRAFT, self.requests[-1])
        self.assertNotIn(DRAFT, (self.session / "session.json").read_bytes().decode())

    def test_unknown_action_retried_once(self):
        with self.agent(dict(action="no_such_tool"), FINISH) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.backend.commands, [])

    def test_length_with_valid_json_retried_once(self):
        with self.agent(ProviderTurn(json.dumps(WRITE), DRAFT, "length"), FINISH) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.backend.commands, [])

    def test_length_with_tool_calls_never_executes_partial(self):
        partial = ProviderTurn("", "", "length", tool_calls=[{"function": {"name": "shell"}}])
        with self.agent(partial, FINISH) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.backend.commands, [])

    def test_unambiguous_stream_break_retried_once(self):
        with self.agent(AgentError("provider stream ended before [DONE]; incomplete response discarded"), FINISH) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.backend.commands, [])

    def test_budget_counts_decisions_and_finish(self):
        from pavcore.types import StepLimitReached

        actions = [dict(action="shell", command=f"example {i}") for i in range(10)]
        with self.agent(*actions, FINISH, max_steps=20) as agent:
            with self.assertRaises(StepLimitReached):
                agent.chat("original task")
        self.assertEqual(self.backend.commands, [a["command"] for a in actions])
        self.assertEqual(len(self.requests), 10)

    def test_budget_includes_final_reply(self):
        actions = [dict(action="shell", command=f"example {i}") for i in range(10)]
        with self.agent(*actions, FINISH, max_steps=23) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(self.backend.commands, [a["command"] for a in actions])
        self.assertEqual(len(self.requests), 11)

    def test_discarded_attempt_does_not_consume_step_limit(self):
        with self.agent("{broken", FINISH, max_steps=3) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(len(self.requests), 2)

    def test_second_broken_json_gives_up_after_one_extra(self):
        with self.agent("{broken", "{still broken") as agent:
            with self.assertRaises(AgentError):
                agent.chat("original task")
            self.assertEqual(agent.session.read_history(), [])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.backend.commands, [])
        self.assertIsNone(self.snapshot()["state"]["pending"])

    def test_second_length_gives_up(self):
        with self.agent(ProviderTurn(json.dumps(WRITE), "", "length"),
                        ProviderTurn(json.dumps(WRITE), "", "length")) as agent:
            with self.assertRaises(OutputLimitReached):
                agent.chat("original task")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.backend.commands, [])


class SafeRetryNegativeTests(Base):
    def test_interrupted_with_partial_response_not_retried(self):
        with self.agent(WorkerStreamInterrupted(ProviderTurn(json.dumps(WRITE), "", "stop"))) as agent:
            with self.assertRaises(WorkerStreamInterrupted):
                agent.chat("original task")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.backend.commands, [])

    def test_cancelled_stream_break_not_retried(self):
        flag = {"on": False}

        def first(options):
            flag["on"] = True  # cancellation becomes visible after the break
            raise WorkerStreamInterrupted(None)

        with self.agent(first, FINISH) as agent:
            with self.assertRaises(WorkerStreamInterrupted):
                agent.chat("original task", should_cancel=lambda: flag["on"])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.backend.commands, [])

    def test_arbitrary_model_exception_not_retried(self):
        with self.agent(TimeoutError("model timeout")) as agent:
            with self.assertRaises(TimeoutError):
                agent.chat("original task")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.backend.commands, [])

    def test_schema_invalid_action_commits_and_recovers(self):
        # Known tool, invalid arguments: with recover_invalid_actions=True
        # (assembly) the rejection is committed and the model is re-asked.
        with self.agent(dict(action="shell"), WRITE, FINISH) as agent:
            self.assertEqual(agent.chat("original task"), "done")
            history = agent.session.read_history()
            self.assertEqual(history[0]["result"]["value"]["error"], "invalid_arguments")
            self.assertIsNone(agent.session.state["pending"])
        self.assertEqual(len(self.requests), 3)  # rejected, WRITE, FINISH
        self.assertEqual(self.backend.commands, ["write once"])

    def test_failure_during_action_not_retried_and_pending_kept(self):
        self.backend.fail_with = RuntimeError("tool crashed")
        with self.agent(WRITE) as agent:
            with self.assertRaisesRegex(RuntimeError, "tool crashed"):
                agent.chat("original task")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.backend.commands, ["write once"])
        self.assertEqual(self.snapshot()["state"]["pending"], WRITE)

    def test_pending_snapshot_refused_without_model_call(self):
        with self.agent(WRITE, FINISH) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        record = self.snapshot()
        record["state"]["pending"] = WRITE
        (self.session / "session.json").write_text(json.dumps(record), encoding="utf-8")
        calls = len(self.requests)
        with self.assertRaisesRegex(AgentError, "Uncertain"):
            self.agent(FINISH, resume=True)
        self.assertEqual(len(self.requests), calls)
        self.assertEqual(self.backend.commands, ["write once"])

    def test_false_finish_then_real_action(self):
        fake = ProviderTurn(json.dumps(FINISH), 'Check output.shell<|message|>{"command":"SECRET"}', "stop")
        with self.agent(fake, WRITE, FINISH) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(self.backend.commands, ["write once"])
        self.assertIn("simulated_tool_call", self.requests[1])
        self.assertNotIn("SECRET", self.requests[1])

    def test_repeated_simulation_stops(self):
        fake = ProviderTurn(json.dumps(FINISH), 'Check output.shell<|message|>{}', "stop")
        with self.agent(fake, fake, WRITE) as agent:
            with self.assertRaisesRegex(AgentError, "simulated_tool_call"):
                agent.chat("original task")
            self.assertEqual(agent.session.read_history(), [])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.backend.commands, [])

    def test_mixed_errors_share_one_retry(self):
        with self.agent(dict(action="unknown"), ProviderTurn("{}", "", "length"), WRITE) as agent:
            with self.assertRaises(OutputLimitReached):
                agent.chat("original task")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.backend.commands, [])

    def test_continuation_and_false_finish_share_budget(self):
        self.supports_reasoning_continuation = True
        partial = ProviderTurn("{}", "partial", "length")
        fake = ProviderTurn(json.dumps(FINISH), 'output.shell<|message|>{}', "stop")
        with self.agent(partial, fake, WRITE) as agent:
            with self.assertRaisesRegex(AgentError, "simulated_tool_call"):
                agent.chat("original task")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.backend.commands, [])

    def test_code_discussion_allowed(self):
        text = 'Example:\n```text\nshell<|message|>{}\n```\n{"action":"shell"}'
        with self.agent(ProviderTurn(json.dumps(FINISH), text, "stop")) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(len(self.requests), 1)

    def test_stream_reset_with_cause(self):
        error = AgentError("provider stream error: ConnectionResetError: reset")
        error.__cause__ = ConnectionResetError()
        with self.agent(error, FINISH) as agent:
            self.assertEqual(agent.chat("original task"), "done")
        self.assertEqual(len(self.requests), 2)

    def test_permission_error_is_final(self):
        error = AgentError("provider stream error: PermissionError: denied")
        error.__cause__ = PermissionError()
        with self.agent(error, WRITE) as agent:
            with self.assertRaisesRegex(AgentError, "denied"):
                agent.chat("original task")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.backend.commands, [])
