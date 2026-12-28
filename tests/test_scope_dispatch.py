import unittest
from unittest.mock import patch

from pavcore.types import AgentError
from pavlusha.backends.bubblewrap import Bubblewrap
from pavlusha.services.sandbox import Capabilities
import test_context as context
from test_context import INIT, DONE, FINISH, WRITE, REVIEW


class ScopeDispatchTests(unittest.TestCase):
    setUp = context.ContextTests.setUp
    worker_completion = context.ContextTests.worker_completion
    agent = context.ContextTests.agent

    def test_denied_action_recoverable_without_execution(self):
        with self.agent(WRITE, FINISH, project=False, tool_allowlist=["finish"]) as agent:
            self.assertEqual(agent.chat("original task"), "done")
            result = agent.session.read_history()[0]["result"]["value"]
            self.assertEqual(result["error"], "invalid_action")
        self.assertEqual(self.backend.commands, [])
        self.assertEqual([names for names, _ in self.requests], [["finish"], ["finish"]])
        self.assertNotIn("ACTION shell:", self.requests[0][1])

    def test_project_schema_stable_across_review(self):
        allowed = ["project_init", "project_update", "project_review_complete", "finish", "shell"]
        with patch.object(self, "worker_completion", wraps=self.worker_completion) as worker:
            with self.agent(INIT, WRITE, REVIEW, DONE, FINISH, review_every=1, ask=True,
                            tool_allowlist=allowed) as agent:
                self.assertEqual(agent.chat("original task"), "done")
        schemas = [c.kwargs["response_format"] for c in worker.call_args_list]
        self.assertEqual(len(schemas), 5)
        self.assertTrue(all(schema == schemas[0] for schema in schemas))
        self.assertEqual(set(self.requests[0][0]), set(allowed))
        self.assertIn("available: project_review_complete.", self.requests[2][1])
        self.assertEqual(self.backend.commands, ["write once"])

    def test_resume_requires_same_rights(self):
        with self.agent(FINISH, project=False, tool_allowlist=["shell", "finish"]) as agent:
            agent.chat("original task")
            history = agent.session.read_history()
        with self.agent(project=False, resume=True, tool_allowlist=["finish", "shell"]) as agent:
            self.assertEqual(agent.modules["journal"].finished, "done")
            self.assertEqual(agent.session.read_history(), history)
            self.assertEqual(len(self.requests), 1)
        for changed in (None, ["finish"]):
            with self.assertRaisesRegex(AgentError, "mismatch"):
                with self.agent(project=False, resume=True, tool_allowlist=changed) as agent:
                    agent.chat("original task")

    def test_ods_arguments_filtered_without_mutation(self):
        self.backend.capabilities = Capabilities("Example", "/work", office=True)
        invalid = dict(action="ods_create", output_path="test.ods", edits=[])
        with patch.object(self, "worker_completion", wraps=self.worker_completion) as worker:
            with self.agent(invalid, FINISH, project=False, office=True,
                            tool_allowlist=["finish", "ods_create"]) as agent:
                self.assertEqual(agent.chat("original task"), "done")
                original = next(t for t in agent.modules["office"].tools if t.name == "ods_create")
                self.assertIn("edits", original.arguments["properties"])
                self.assertEqual(agent.session.read_history()[0]["result"]["value"]["error"], "invalid_arguments")
        schema = worker.call_args_list[0].kwargs["response_format"]["json_schema"]["schema"]
        branch = next(b for b in schema["anyOf"] if b["properties"]["action"]["const"] == "ods_create")
        self.assertNotIn("edits", branch["properties"])

    def test_nested_conflict_rejected(self):
        self.backend = Bubblewrap()
        with self.assertRaisesRegex(ValueError, "nested"):
            self.agent(project=False, programmatic={"allowed_tools": ["shell"]},
                       tool_allowlist=["execute_program", "finish"])

    def test_nested_real_dispatch(self):
        self.backend = Bubblewrap()
        code = """from pavlusha_tools import call
print(call('shell', command='printf scoped')['stdout'])
try:
    call('write_file', path='forbidden', text='x')
except RuntimeError:
    print('denied')
"""
        with self.agent(dict(action="execute_program", code=code), FINISH, project=False,
                        programmatic={"allowed_tools": ["shell"]}, filesystem=True,
                        tool_allowlist=["shell", "execute_program", "finish"]) as agent:
            self.assertEqual(agent.chat("original task"), "done")
            result = agent.session.read_history()[0]["result"]["value"]
            self.assertEqual(result["output"], "scoped\ndenied\n", result)
            self.assertFalse((self.work / "forbidden").exists())
        self.assertNotIn("write_file", self.requests[0][0])
