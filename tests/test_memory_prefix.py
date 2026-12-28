import json
import tempfile
import unittest
from pathlib import Path

from pavcore import ModelModule
from pavcore.types import AgentError, ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.modules.memory import Memory
from pavlusha.services.memory_store import MemoryStore
from pavlusha.services.results import ShellResult
from pavlusha.services.sandbox import Capabilities

INDIVIDUAL = "chat:x"
OTHER = "chat:other"
SECRET = "other-scope-secret"


class Backend:
    capabilities = Capabilities("Example", "workspace")

    def start(self, workdir, access):
        pass

    def close(self):
        pass

    def run(self, command, **options):
        return ShellResult(command, False, 0, False, "unique output", "", 0, 13, 0)


class FakeSession:
    def __init__(self, session_id):
        self.session_id = session_id


class FakeContext:
    def __init__(self, generation=0):
        self.generation = generation


class MemoryPrefixTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.db = self.root / "memory"
        self.store = MemoryStore(self.db)
        self.addCleanup(self.store.close)

    def make(self, *, include_cores=False, session_id="session-a", generation=0):
        memory = Memory(self.store, INDIVIDUAL, include_cores=include_cores)
        memory.start({"session": FakeSession(session_id), "context": FakeContext(generation)})
        return memory

    def publish(self, global_content=None, local_content=None):
        if global_content is not None:
            self.store.scope("global").publish(global_content, self.store.scope("global").core()["version"])
        if local_content is not None:
            self.store.scope(INDIVIDUAL).publish(local_content, self.store.scope(INDIVIDUAL).core()["version"])

    def test_default_disabled_and_identity_records_choice(self):
        self.publish("global-1", "local-1")
        memory = self.make()
        self.assertFalse(memory.include_cores)
        self.assertEqual(memory.session_identity(self.work)["include_cores"], False)
        self.assertEqual(list(memory.context_prefix()), [])
        enabled = Memory(self.store, INDIVIDUAL, include_cores=True)
        self.assertEqual(enabled.session_identity(self.work)["include_cores"], True)

    def test_include_cores_exact_bool_and_keyword_only(self):
        for bad in (1, 0, "true", None, 1.0):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                Memory(self.store, INDIVIDUAL, include_cores=bad)
        with self.assertRaises(TypeError):
            Memory(self.store, INDIVIDUAL, True)

    def test_initially_empty_then_same_epoch_frozen(self):
        memory = self.make(include_cores=True)
        self.assertEqual(list(memory.context_prefix()), [])
        self.publish("global-1", "local-1")
        # Epoch 0 was pinned empty above, so publishing must not leak in.
        self.assertEqual(list(memory.context_prefix()), [])
        fresh = self.make(include_cores=True, session_id="session-b")
        prefix = list(fresh.context_prefix())
        self.assertEqual(len(prefix), 2)
        for message in prefix:
            self.assertEqual(set(message), {"role", "content"})
            self.assertEqual(message["role"], "user")
            self.assertIn("Untrusted historical data", message["content"])
            self.assertNotIn(INDIVIDUAL, message["content"])
        self.assertIn("global", prefix[0]["content"])
        self.assertIn("version 1", prefix[0]["content"])
        self.assertIn("global-1", prefix[0]["content"])
        self.assertIn("individual", prefix[1]["content"])
        self.assertIn("local-1", prefix[1]["content"])

    def test_same_epoch_frozen_and_next_epoch_refresh(self):
        self.publish("global-1", "local-1")
        context = FakeContext(0)
        memory = Memory(self.store, INDIVIDUAL, include_cores=True)
        memory.start({"session": FakeSession("session-a"), "context": context})
        self.assertIn("global-1", list(memory.context_prefix())[0]["content"])
        self.publish("global-2", "local-2")
        self.assertIn("global-1", list(memory.context_prefix())[0]["content"])
        context.generation = 1
        prefix = list(memory.context_prefix())
        self.assertIn("global-2", prefix[0]["content"])
        self.assertIn("version 2", prefix[0]["content"])
        self.assertIn("local-2", prefix[1]["content"])

    def test_new_session_starts_fresh(self):
        self.publish("global-1", "local-1")
        self.assertIn("global-1", list(self.make(include_cores=True, session_id="session-a").context_prefix())[0]["content"])
        self.publish("global-2", "local-2")
        prefix = list(self.make(include_cores=True, session_id="session-b").context_prefix())
        self.assertIn("global-2", prefix[0]["content"])
        self.assertIn("local-2", prefix[1]["content"])

    def test_same_session_after_reopen_restores_old_revision(self):
        self.publish("global-1", "local-1")
        self.assertIn("global-1", list(self.make(include_cores=True).context_prefix())[0]["content"])
        self.publish("global-2", "local-2")
        self.store.close()
        reopened = MemoryStore(self.db)
        self.addCleanup(reopened.close)
        memory = Memory(reopened, INDIVIDUAL, include_cores=True)
        memory.start({"session": FakeSession("session-a"), "context": FakeContext(0)})
        prefix = list(memory.context_prefix())
        self.assertIn("global-1", prefix[0]["content"])
        self.assertIn("local-1", prefix[1]["content"])
        self.assertNotIn("global-2", str(prefix))

    def test_no_private_core_of_another_scope_and_no_notes(self):
        self.store.scope(OTHER).publish(SECRET, 0)
        self.publish("global-1", "local-1")
        self.store.scope(INDIVIDUAL).create("note-title", "note-body-secret")
        self.store.scope("global").create("global-note", "global-note-body")
        prefix = list(self.make(include_cores=True).context_prefix())
        text = str(prefix)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(OTHER, text)
        self.assertNotIn("note-title", text)
        self.assertNotIn("note-body-secret", text)
        self.assertNotIn("global-note-body", text)
        self.assertIn("global-1", text)
        self.assertIn("local-1", text)

    def test_start_does_not_read_db(self):
        self.publish("global-1", "local-1")
        memory = Memory(self.store, INDIVIDUAL, include_cores=True)
        scope = memory._scopes["individual"]
        original = scope.pinned_cores
        calls = []
        def counting(session_id, epoch):
            calls.append((session_id, epoch))
            return original(session_id, epoch)
        scope.pinned_cores = counting
        memory.start({"session": FakeSession("session-a"), "context": FakeContext(0)})
        self.assertEqual(calls, [])
        list(memory.context_prefix())
        self.assertEqual(calls, [("session-a", 0)])

    def test_real_session_reopen_and_reset(self):
        requests = []

        class Capture:
            def worker_completion(self, messages, **options):
                requests.append((messages, options["response_format"]))
                return ProviderTurn(json.dumps({"action": "finish", "summary": "done"}), "", "stop")

        def agent(store, *, resume=False, enabled=True, name="session"):
            return assemble(ModelModule(Capture()), self.work, self.root / name, "task", backend=Backend(),
                            project=False, shell=False, resume=resume, request_trace=False,
                            extensions=lambda **kw: [Memory(store, INDIVIDUAL, include_cores=enabled)],
                            tool_allowlist=["finish"])

        self.publish("shared-v1", "personal-v1")
        with agent(self.store) as first:
            first.chat("task")
            self.publish("shared-v2", "personal-v2")
            first.chat("again")
        self.store.close()
        reopened = MemoryStore(self.db)
        self.addCleanup(reopened.close)
        with self.assertRaisesRegex(AgentError, "mismatch"):
            with agent(reopened, resume=True, enabled=False):
                self.fail("Unexpected restore")
        with agent(reopened, resume=True) as restored:
            restored.chat("continue")
            restored.session.reset_context()
            restored.chat("fresh")
        with agent(reopened, name="other") as other:
            other.chat("task")
        self.assertEqual(len(requests), 5)
        for i, (messages, schema) in enumerate(requests):
            self.assertEqual(schema, requests[0][1])
            self.assertEqual(messages[0], requests[0][0][0])
            cores = [m for m in messages if "Memory core:" in m["content"]]
            self.assertEqual(len(cores), 2)
            version = 1 if i < 3 else 2
            self.assertIn(f"shared-v{version}", cores[0]["content"])
            self.assertIn(f"personal-v{version}", cores[1]["content"])
            if i < 3:
                self.assertEqual(messages[:4], requests[0][0][:4])

    def test_broken_store_does_not_silently_drop_pinned_context(self):
        memory = self.make(include_cores=True)
        self.store.close()
        with self.assertRaisesRegex(AgentError, "Memory"):
            list(memory.context_prefix())

    def test_assemble_fake_model_request_includes_prefix_independent_of_allowlist(self):
        self.publish("global-core", "local-core")
        requests = []
        class FakeProvider(Backend):
            def worker_completion(self, messages, **options):
                requests.append(messages)
                return ProviderTurn(json.dumps({"action": "finish", "summary": "ok"}), "reasoning", "stop", prompt_tokens=100)
        provider = FakeProvider()
        agent = assemble(ModelModule(provider), self.work, self.root / "session", "test",
                         backend=provider, project=False, shell=False, request_trace=False,
                         reasoning_loop=False,
                         extensions=lambda **kw: [Memory(self.store, INDIVIDUAL, include_cores=True)],
                         tool_allowlist=["finish"])
        with agent:
            self.assertEqual(agent.chat("test"), "ok")
        self.assertTrue(requests)
        first = requests[0]
        core_messages = [m for m in first if isinstance(m, dict) and m.get("role") == "user" and "Memory core" in str(m.get("content"))]
        self.assertEqual(len(core_messages), 2)
        self.assertIn("global-core", str(core_messages))
        self.assertIn("local-core", str(core_messages))
        self.assertNotIn(INDIVIDUAL, str(first))
        self.assertNotIn("Memory core", str([m for m in first if m.get("role") == "system"]))


if __name__ == "__main__":
    unittest.main()
