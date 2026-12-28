"""Memory persistence, isolation and session-specific core revisions."""
import tempfile
import unittest
from pathlib import Path

from pavlusha.services.memory_store import Conflict, MemoryStore


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.close)
        self.scope = self.store.scope("global")

    def test_archive_inheritance_and_literal_search(self):
        s = self.scope
        parent = s.create("Раздел")["id"]
        child = s.create("Память", "Сведения 100%_!", parent_id=parent, links=[parent], sources=["turn:4"])["id"]
        other = s.create("Старое", parent_id=child)["id"]
        s.update(other, 1, archived=True)
        s.update(parent, 1, archived=True)
        self.assertEqual(s.browse(), [])
        self.assertEqual(s.browse(query="пАмЯтЬ"), [])
        self.assertEqual(s.browse(query="сведЕНИЯ 100%_", area="archive")[0]["id"], child)
        self.assertEqual(s.browse(query="%", area="all")[0]["id"], child)
        s.update(parent, 2, archived=False)
        self.assertEqual(s.browse(parent_id=parent)[0]["id"], child)
        self.assertFalse(s.browse(parent_id=child))
        self.assertEqual(s.read(child)["sources"], ["turn:4"])
        self.assertEqual(s.read(child)["links"], [parent])

    def test_cycles_and_cross_scope_references(self):
        s = self.scope
        a = s.create("a")["id"]
        b = s.create("b", parent_id=a)["id"]
        with self.assertRaises(ValueError):
            s.update(a, 1, parent_id=b)
        with self.assertRaises(ValueError):
            s.delete(a, 1)
        other = self.store.scope("meta")
        with self.assertRaises(KeyError):
            other.create("child", parent_id=a)
        with self.assertRaises(ValueError):
            other.create("linked", links=[a])
        self.assertEqual(other.browse(), [])
        self.assertEqual(s.read(a)["version"], 1)

    def test_version_conflicts_and_recovery(self):
        s = self.scope
        key = s.create("initial")["id"]
        s.update(key, 1, title="new")
        with self.assertRaises(Conflict):
            s.update(key, 1, title="lost")
        s.delete(key, 2)
        with self.assertRaises(KeyError):
            s.read(key)
        self.assertEqual(s.revert(key, 3, 1)["title"], "initial")
        self.assertEqual(s.read(key, 2)["title"], "new")
        self.assertEqual([v["version"] for v in s.versions(key)], [4, 3, 2, 1])

    def test_progress_and_memory_are_atomic_across_scopes(self):
        s = self.scope
        chat = self.store.scope("chat:test")
        with self.assertRaises(Conflict):
            with self.store.transaction():
                s.create("discard")
                chat.publish("discard", 0)
                chat.advance(0, 7)
                chat.advance(0, 9)
        self.assertEqual(chat.cursor(), 0)
        self.assertEqual(chat.core()["version"], 0)
        self.assertFalse(s.browse())
        with self.store.transaction():
            chat.publish("first", 0)
            chat.advance(0, 7)
        chat.publish("second", 1)
        self.assertEqual(chat.core(1)["content"], "first")
        self.assertEqual(chat.cursor(), 7)

class ReopenAndRollbackTests(unittest.TestCase):
    def test_reopen_sqlite_persists_entries_cores_and_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(tmp)
            scope = store.scope("global")
            entry = scope.create("Persisted", "body")
            scope.publish("core-v1", 0)
            store.scope("chat:reopen").advance(0, 5)
            store.close()
            reopened = MemoryStore(tmp)
            self.addCleanup(reopened.close)
            self.assertEqual(reopened.scope("global").read(entry["id"])["content"], "body")
            self.assertEqual(reopened.scope("global").core(), {"version": 1, "content": "core-v1"})
            self.assertEqual(reopened.scope("chat:reopen").cursor(), 5)

    def test_rollback_on_exception_in_transaction(self):
        store = MemoryStore()
        self.addCleanup(store.close)
        scope = store.scope("global")
        with self.assertRaises(RuntimeError):
            with store.transaction():
                scope.create("discard-me")
                scope.publish("discard-core", 0)
                raise RuntimeError("boom")
        self.assertEqual(scope.browse(), [])
        self.assertEqual(scope.core(), {"version": 0, "content": ""})

    def test_rollback_on_conflict_inside_transaction(self):
        store = MemoryStore()
        self.addCleanup(store.close)
        scope = store.scope("global")
        entry = scope.create("keep")
        with self.assertRaises(Conflict):
            with store.transaction():
                scope.update(entry["id"], 1, title="changed")
                scope.update(entry["id"], 1, title="stale")
        self.assertEqual(scope.read(entry["id"])["title"], "keep")
        self.assertEqual(scope.read(entry["id"])["version"], 1)


class IndependentScopesTests(unittest.TestCase):
    def test_scopes_are_independent(self):
        store = MemoryStore()
        self.addCleanup(store.close)
        a, b = store.scope("global"), store.scope("chat:one")
        ea = a.create("Same title", "A")
        eb = b.create("Same title", "B")
        a.update(ea["id"], 1, content="A2")
        a.publish("core-a", 0)
        self.assertEqual(a.read(ea["id"])["content"], "A2")
        self.assertEqual(b.read(eb["id"])["content"], "B")
        self.assertEqual(b.core(), {"version": 0, "content": ""})
        self.assertEqual(len(a.browse()), 1)
        self.assertEqual(len(b.browse()), 1)


class TwoConnectionConflictTests(unittest.TestCase):
    def test_conflicts_between_two_connections(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = MemoryStore(tmp)
            second = MemoryStore(tmp)
            self.addCleanup(first.close)
            self.addCleanup(second.close)
            entry = first.scope("global").create("shared")
            # Both connections observe version 1; first writes, second is stale.
            self.assertEqual(second.scope("global").read(entry["id"])["version"], 1)
            first.scope("global").update(entry["id"], 1, title="first-wins")
            with self.assertRaises(Conflict):
                second.scope("global").update(entry["id"], 1, title="second-loses")
            # Same for core publication.
            first.scope("global").publish("core-first", 0)
            with self.assertRaises(Conflict):
                second.scope("global").publish("core-second", 0)
            self.assertEqual(second.scope("global").core()["content"], "core-first")


class PinnedCoreTests(unittest.TestCase):
    def test_pinned_cores_survive_restart_and_refresh_next_epoch(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(tmp)
            store.scope("global").publish("global-1", 0)
            store.scope("individual").publish("local-1", 0)
            self.assertEqual(store.scope("individual").pinned_cores("session-a", 0),
                             ({"version": 1, "content": "global-1"}, {"version": 1, "content": "local-1"}))
            store.scope("global").publish("global-2", 1)
            store.scope("individual").publish("local-2", 1)
            store.close()
            reopened = MemoryStore(tmp)
            self.addCleanup(reopened.close)
            # Epoch 0 stays pinned after restart despite newer cores.
            self.assertEqual(reopened.scope("individual").pinned_cores("session-a", 0),
                             ({"version": 1, "content": "global-1"}, {"version": 1, "content": "local-1"}))
            # Next epoch pins the then-current cores.
            self.assertEqual(reopened.scope("individual").pinned_cores("session-a", 1),
                             ({"version": 2, "content": "global-2"}, {"version": 2, "content": "local-2"}))

    def test_initially_empty_core_is_pinned_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(tmp)
            self.assertEqual(store.scope("individual").pinned_cores("session-a", 0),
                             ({"version": 0, "content": ""}, {"version": 0, "content": ""}))
            store.scope("global").publish("global-1", 0)
            store.scope("individual").publish("local-1", 0)
            store.close()
            reopened = MemoryStore(tmp)
            self.addCleanup(reopened.close)
            self.assertEqual(reopened.scope("individual").pinned_cores("session-a", 0),
                             ({"version": 0, "content": ""}, {"version": 0, "content": ""}))
            self.assertEqual(reopened.scope("individual").pinned_cores("session-a", 1),
                             ({"version": 1, "content": "global-1"}, {"version": 1, "content": "local-1"}))

    def test_pinned_cores_rejects_global_and_negative_epoch(self):
        store = MemoryStore()
        self.addCleanup(store.close)
        with self.assertRaises(ValueError):
            store.scope("global").pinned_cores("session-a", 0)
        with self.assertRaises(ValueError):
            store.scope("individual").pinned_cores("session-a", -1)

    def test_epoch_zero_is_independent_between_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(tmp)
            self.addCleanup(store.close)
            shared, local = store.scope("global"), store.scope("individual")
            shared.publish("global-1", 0)
            local.publish("local-1", 0)
            first = local.pinned_cores("session-a", 0)
            shared.publish("global-2", 1)
            local.publish("local-2", 1)
            second = local.pinned_cores("session-b", 0)
            self.assertEqual(second, (shared.core(), local.core()))
            self.assertNotEqual(first, second)
            self.assertEqual(first, (shared.core(1), local.core(1)))
            self.assertEqual(local.pinned_cores("session-a", 0), first)

    def test_invalid_binding(self):
        store = MemoryStore()
        self.addCleanup(store.close)
        for session, epoch in (("", 0), (" ", 0), (None, 0), ("a", True), ("a", 2**63)):
            with self.assertRaises(ValueError):
                store.scope("one").pinned_cores(session, epoch)

    def test_private_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "pavlusha-memory.sqlite3")
            path.symlink_to(Path(tmp, "other"))
            with self.assertRaises(ValueError):
                MemoryStore(tmp)
            path.unlink()
            MemoryStore(tmp).close()
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                MemoryStore(tmp)
