import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavcore import ModelModule
from pavcore.types import AgentError, ProviderTurn

from pavlusha.meta import build_global_meta_agent, build_meta_agent
from pavlusha.services.memory_store import MemoryStore
from pavlusha.services.note_editor import GlobalNoteEditor

PERSONAL = "chat:" + "a" * 32
WRITES = ["memory_create", "memory_update", "memory_move", "memory_link",
          "memory_archive", "memory_restore", "memory_revert"]


def audit_rows(store):
    return [dict(r) for r in store._db.execute(
        "SELECT seq, created_at, action, note_id, revision FROM audit_log ORDER BY seq")]


class GlobalAgentTests(unittest.TestCase):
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

    def build(self, steps, *, allowlist, allow_global_write=False, session="session", resume=False, store=None):
        return build_global_meta_agent(
            self.make_model(steps), self.work, self.root / session, "edit",
            store=self.store if store is None else store,
            tool_allowlist=allowlist, allow_global_write=allow_global_write, resume=resume)

    def test_read_only_selection_cannot_write(self):
        steps = iter([
            {"action": "memory_create", "title": "Nope"},
            {"action": "finish", "summary": "read-only"},
        ])
        with self.build(steps, allowlist=["memory_list", "memory_read", "finish"]) as agent:
            self.assertEqual(agent.chat("edit"), "read-only")
            self.assertEqual(agent.session.read_history()[0]["result"]["value"]["error"], "invalid_action")
        self.assertEqual(self.store.scope("global").browse(area="all"), [])
        self.assertTrue(self.requests)
        for names in self.requests:
            self.assertEqual(set(names), {"memory_list", "memory_read", "finish"})

    def test_write_without_grant_fails_before_requests(self):
        for write in WRITES:
            with self.subTest(write=write):
                with self.assertRaises(ValueError):
                    self.build(iter(()), allowlist=[write, "finish"], allow_global_write=False)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.store.scope("global").browse(area="all"), [])

    def test_malformed_grants_fail_before_requests(self):
        bad = [None, [], "finish", ["memory_read"], ["shell", "finish"],
               ["finish", "finish"], [123, "finish"], ["memory_delete", "finish"], {"finish"}]
        for allowlist in bad:
            with self.subTest(allowlist=allowlist):
                with self.assertRaises(ValueError):
                    self.build(iter(()), allowlist=allowlist, allow_global_write=True)
        for grant in (1, 0, "true", None, [], 1.0):
            with self.subTest(grant=repr(grant)):
                with self.assertRaises(ValueError):
                    self.build(iter(()), allowlist=["finish"], allow_global_write=grant)
        self.assertEqual(self.requests, [])

    def test_true_alone_never_adds_tools(self):
        with self.build(iter([{"action": "finish", "summary": "ok"}]),
                        allowlist=["finish"], allow_global_write=True) as agent:
            self.assertEqual(agent.chat("edit"), "ok")
        self.assertTrue(self.requests)
        for names in self.requests:
            self.assertEqual(set(names), {"finish"})

    def test_granted_allowed_operations_and_privacy(self):
        entry = self.store.scope("global").create("Seed", content="old")
        personal = self.store.scope(PERSONAL).create("Private", content="secret")
        steps = iter([
            {"action": "memory_read", "id": entry["id"]},
            {"action": "memory_update", "id": entry["id"], "expected": 1, "content": "new"},
            {"action": "finish", "summary": "done"},
        ])
        with self.build(steps, allowlist=["memory_read", "memory_update", "finish"],
                        allow_global_write=True) as agent:
            self.assertEqual(agent.chat("edit"), "done")
        saved = self.store.scope("global").read(entry["id"])
        self.assertEqual((saved["content"], saved["version"]), ("new", 2))
        # Personal scope untouched and invisible to the global agent.
        self.assertEqual(self.store.scope(PERSONAL).read(personal["id"])["content"], "secret")
        self.assertEqual([r["action"] for r in audit_rows(self.store)], ["memory_update"])

    def test_single_global_editor_bound_to_both_modules(self):
        with patch("pavlusha.meta.GlobalNoteEditor", wraps=GlobalNoteEditor) as editor_cls:
            with self.build(iter([{"action": "finish", "summary": "ok"}]),
                            allowlist=["finish"], allow_global_write=True) as agent:
                self.assertEqual(agent.chat("edit"), "ok")
        editor_cls.assert_called_once_with(self.store, allow_global_write=True)

    def test_closed_store_fails_before_requests(self):
        self.store.close()
        with self.assertRaisesRegex(ValueError, "closed"):
            self.build(iter(()), allowlist=["finish"], allow_global_write=True)
        self.assertEqual(self.requests, [])
        self.assertFalse((self.root / "session").exists())

    def test_personal_and_global_sessions_are_not_interchangeable(self):
        def personal(steps, session, resume):
            return build_meta_agent(self.make_model(steps), self.work, self.root / session, "edit",
                                    store=self.store, individual_scope=PERSONAL,
                                    tool_allowlist=["finish"], resume=resume)

        def shared(steps, session, resume):
            return self.build(steps, allowlist=["finish"], session=session, resume=resume)

        for session, original, other in [("local", personal, shared), ("shared", shared, personal)]:
            with original(iter([{"action": "finish", "summary": "ok"}]), session, False) as agent:
                self.assertEqual(agent.chat("edit"), "ok")
            with self.assertRaises((ValueError, AgentError)):
                other(iter(()), session, True)
            with original(iter(()), session, True) as restored:
                self.assertEqual(restored.modules["journal"].finished, "ok")
        self.assertEqual(len(self.requests), 2)

    def test_resume_same_identity_and_grant_mismatch(self):
        with self.build(iter([{"action": "finish", "summary": "first"}]),
                        allowlist=["memory_list", "finish"], allow_global_write=False) as agent:
            self.assertEqual(agent.chat("edit"), "first")
        # Same read-only allowlist, same grant: resumes.
        with self.build(iter(()), allowlist=["memory_list", "finish"],
                        allow_global_write=False, resume=True) as restored:
            self.assertEqual(restored.modules["journal"].finished, "first")
        # Same read-only allowlist, flipped grant: must not resume.
        with self.assertRaises((ValueError, AgentError)):
            self.build(iter(()), allowlist=["memory_list", "finish"],
                       allow_global_write=True, resume=True)
        # Write allowlist without grant fails before requests.
        with self.assertRaises(ValueError):
            self.build(iter(()), allowlist=["memory_create", "finish"],
                       allow_global_write=False, resume=True)
        self.assertEqual(len(self.requests), 1)


if __name__ == "__main__":
    unittest.main()
