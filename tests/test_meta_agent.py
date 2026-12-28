import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavcore import ModelModule
from pavcore.types import AgentError, ProviderTurn

from pavlusha.meta import build_meta_agent
from pavlusha.services.memory_store import MemoryStore
from pavlusha.services.note_editor import NoteEditor

SCOPE = "chat:" + "a" * 32
OTHER = "chat:" + "b" * 32


class MetaAgentTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.store = MemoryStore(self.root / "store")
        self.addCleanup(self.store.close)
        self.requests = []

    def make_model(self, steps):
        requests = self.requests

        class Provider:
            def worker_completion(self, messages, **options):
                schema = options["response_format"]["json_schema"]["schema"]
                names = [s["properties"]["action"]["const"]
                         for s in schema.get("anyOf", [schema])]
                requests.append(names)
                return ProviderTurn(json.dumps(next(steps)), "", "stop")

        return ModelModule(Provider())

    def build(self, steps, *, allowlist, store=None, scope=SCOPE, session="session", resume=False):
        return build_meta_agent(
            self.make_model(steps), self.work, self.root / session, "edit",
            store=self.store if store is None else store,
            individual_scope=scope, tool_allowlist=allowlist, resume=resume)

    def test_read_only_selection_cannot_write(self):
        steps = iter([
            {"action": "memory_create", "title": "Nope"},
            {"action": "finish", "summary": "read-only"},
        ])
        with self.build(steps, allowlist=["memory_list", "memory_read", "finish"]) as agent:
            self.assertEqual(agent.chat("edit"), "read-only")
            self.assertEqual(agent.session.read_history()[0]["result"]["value"]["error"], "invalid_action")
        self.assertEqual(self.store.scope(SCOPE).browse(area="all"), [])
        self.assertTrue(self.requests)
        for names in self.requests:
            self.assertEqual(set(names), {"memory_list", "memory_read", "finish"})

    def test_allowed_operations(self):
        entry = self.store.scope(SCOPE).create("Seed", content="old")
        steps = iter([
            {"action": "memory_read", "id": entry["id"]},
            {"action": "memory_update", "id": entry["id"], "expected": 1, "content": "new"},
            {"action": "finish", "summary": "done"},
        ])
        with self.build(steps, allowlist=["memory_read", "memory_update", "finish"]) as agent:
            self.assertEqual(agent.chat("edit"), "done")
        saved = self.store.scope(SCOPE).read(entry["id"])
        self.assertEqual((saved["content"], saved["version"]), ("new", 2))

    def test_single_editor_bound_to_both_modules(self):
        with patch("pavlusha.meta.NoteEditor", wraps=NoteEditor) as editor_cls:
            with self.build(iter([{"action": "finish", "summary": "ok"}]),
                            allowlist=["finish"]) as agent:
                self.assertEqual(agent.chat("edit"), "ok")
        editor_cls.assert_called_once_with(self.store, SCOPE)

    def test_malformed_grants_fail_before_requests(self):
        bad = [None, [], "finish", ["memory_read"], ["memory_create"],
               ["shell", "finish"], ["finish", "finish"], [123, "finish"],
               ["memory_delete", "finish"], {"finish"}, ("finish", "memory_create", "memory_create")]
        for allowlist in bad:
            with self.subTest(allowlist=allowlist):
                with self.assertRaises(ValueError):
                    self.build(iter(()), allowlist=allowlist)
        self.assertEqual(self.requests, [])

    def test_closed_store_fails_before_requests(self):
        self.store.close()
        with self.assertRaisesRegex(ValueError, "closed"):
            self.build(iter(()), allowlist=["finish"])
        self.assertEqual(self.requests, [])
        self.assertFalse((self.root / "session").exists())

    def test_global_scope_fails_before_requests(self):
        for scope in ("global", "GLOBAL", "Global"):
            with self.subTest(scope=scope):
                with self.assertRaises(ValueError):
                    self.build(iter(()), allowlist=["finish"], scope=scope)
        self.assertEqual(self.requests, [])

    def test_context_manager_closes_agent_but_caller_keeps_store(self):
        entry = self.store.scope(SCOPE).create("Kept")
        with self.build(iter([{"action": "finish", "summary": "ok"}]),
                        allowlist=["finish"]) as agent:
            self.assertEqual(agent.chat("edit"), "ok")
        # Caller-owned store is still usable after the agent closes.
        self.assertEqual(self.store.scope(SCOPE).read(entry["id"])["title"], "Kept")
        self.assertEqual([e["id"] for e in self.store.scope(SCOPE).browse()], [entry["id"]])

    def test_resume_same_identity_and_mismatches(self):
        with self.build(iter([{"action": "finish", "summary": "first"}]),
                        allowlist=["finish"]) as agent:
            self.assertEqual(agent.chat("edit"), "first")
        with self.build(iter(()), allowlist=["finish"], resume=True) as restored:
            self.assertEqual(restored.modules["journal"].finished, "first")
        with self.assertRaisesRegex((ValueError, AgentError), "same memory|mismatch"):
            self.build(iter(()), allowlist=["finish"], scope=OTHER, resume=True)
        with self.assertRaises((ValueError, AgentError)):
            self.build(iter(()), allowlist=["finish", "memory_create"], resume=True)
        self.assertEqual(len(self.requests), 1)
        other = MemoryStore(self.root / "other-store")
        self.addCleanup(other.close)
        with self.assertRaisesRegex((ValueError, AgentError), "same memory|mismatch"):
            self.build(iter(()), allowlist=["finish"], store=other, resume=True)


if __name__ == "__main__":
    unittest.main()
