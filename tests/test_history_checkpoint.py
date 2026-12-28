"""Stdlib tests for per-session history checkpoints (synthetic data only)."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from pavlusha.services.history_window import HistoryCursor
from pavlusha.services.memory_store import Conflict, MemoryStore

SECRET = "SECRET-PRIVATE-TEXT-12345"

def C(session_id, through_turn, offset=0):
    return HistoryCursor(session_id=session_id, through_turn=through_turn, offset=offset)

class HistoryCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.close)
        self.scope = self.store.scope("alice")

    def test_initial_and_basic_advance(self):
        self.assertEqual(self.scope.history_cursor("s1"), C("s1", 0, 0))
        self.scope.advance_history(C("s1", 0, 0), C("s1", 3, 0))
        self.assertEqual(self.scope.history_cursor("s1"), C("s1", 3, 0))
        # Legacy progress untouched / not seeded
        self.assertEqual(self.scope.cursor(), 0)

    def test_partial_to_full_and_inverse_rejected(self):
        self.scope.advance_history(C("s1", 0, 0), C("s1", 5, 3))
        self.scope.advance_history(C("s1", 5, 3), C("s1", 5, 0))  # partial -> full same turn
        self.assertEqual(self.scope.history_cursor("s1"), C("s1", 5, 0))
        # Inverse: full -> partial on same turn is backward
        with self.assertRaises(ValueError):
            self.scope.advance_history(C("s1", 5, 0), C("s1", 5, 3))
        # Partial offset increase allowed, decrease rejected
        self.scope.advance_history(C("s1", 5, 0), C("s1", 6, 2))
        with self.assertRaises(ValueError):
            self.scope.advance_history(C("s1", 6, 2), C("s1", 6, 1))
        with self.assertRaises(ValueError):
            self.scope.advance_history(C("s1", 6, 2), C("s1", 6, 2))  # no progress

    def test_jump_across_invisible_turns(self):
        self.scope.advance_history(C("s1", 0, 0), C("s1", 10, 0))
        self.assertEqual(self.scope.history_cursor("s1"), C("s1", 10, 0))

    def test_stale_expected_conflict(self):
        self.scope.advance_history(C("s1", 0, 0), C("s1", 2, 0))
        with self.assertRaises(Conflict):
            self.scope.advance_history(C("s1", 0, 0), C("s1", 3, 0))
        self.assertEqual(self.scope.history_cursor("s1"), C("s1", 2, 0))

    def test_scope_and_session_isolation(self):
        other_scope = self.store.scope("bob")
        self.scope.advance_history(C("s1", 0, 0), C("s1", 4, 0))
        self.assertEqual(other_scope.history_cursor("s1"), C("s1", 0, 0))
        self.assertEqual(self.scope.history_cursor("s2"), C("s2", 0, 0))
        other_scope.advance_history(C("s1", 0, 0), C("s1", 1, 0))
        self.assertEqual(self.scope.history_cursor("s1"), C("s1", 4, 0))

    def test_cross_session_cursor_rejected(self):
        with self.assertRaises(ValueError):
            self.scope.advance_history(C("s1", 0, 0), C("s2", 1, 0))

    def test_invalid_inputs(self):
        for bad in ["", "  ", "a\x00b", "\ud800", None, 123, True, b"s1"]:
            with self.assertRaises(ValueError):
                self.scope.history_cursor(bad)
        # bool / float / out-of-bounds via bypassing __post_init__
        for tt, off in [(True, 0), (1.0, 0), (-1, 0), (0, 1), (2**63, 0), (1, 2**63), (1, -1)]:
            cur = object.__new__(HistoryCursor)
            object.__setattr__(cur, "session_id", "s1"); object.__setattr__(cur, "through_turn", tt); object.__setattr__(cur, "offset", off)
            with self.assertRaises(ValueError):
                self.scope.advance_history(cur, C("s1", 2, 0))
        # non-exact types
        with self.assertRaises(ValueError):
            self.scope.advance_history(("s1", 0, 0), C("s1", 1, 0))
        class Sub(HistoryCursor): pass
        sub = object.__new__(Sub); object.__setattr__(sub, "session_id", "s1"); object.__setattr__(sub, "through_turn", 0); object.__setattr__(sub, "offset", 0)
        with self.assertRaises(ValueError):
            self.scope.advance_history(sub, C("s1", 1, 0))

    def test_no_private_text_stored(self):
        self.scope.advance_history(C("s1", 0, 0), C("s1", 1, 0))
        rows = self.store._db.execute("SELECT * FROM history_checkpoints").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual([c[1] for c in self.store._db.execute("PRAGMA table_info(history_checkpoints)")], ["scope", "session_id", "through_turn", "offset"])
        self.assertNotIn(SECRET, str([dict(r) for r in rows]))

    def test_rollback_checkpoint_and_note_on_outer_failure(self):
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                self.scope.create("Title", SECRET)
                self.scope.advance_history(C("s1", 0, 0), C("s1", 7, 0))
                raise RuntimeError("boom")
        self.assertEqual(self.scope.history_cursor("s1"), C("s1", 0, 0))
        self.assertEqual(self.scope.browse(), [])

    def test_rollback_checkpoint_and_core_on_outer_failure(self):
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                self.scope.publish(SECRET, 0)
                self.scope.advance_history(C("s1", 0, 0), C("s1", 7, 0))
                raise RuntimeError("boom")
        self.assertEqual(self.scope.core(), {"version": 0, "content": ""})
        self.assertEqual(self.scope.history_cursor("s1"), C("s1", 0, 0))

    def test_ignored_checkpoint_rolls_back_note_and_core(self):
        self.scope.advance_history(C("s1", 0), C("s1", 1, 2))
        self.store._db.execute(
            "CREATE TRIGGER skip BEFORE INSERT ON history_checkpoints "
            "BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store.transaction():
                self.scope.create("test")
                self.scope.publish("test", 0)
                self.scope.advance_history(C("s1", 1, 2), C("s1", 1))
        self.assertEqual(self.scope.history_cursor("s1"), C("s1", 1, 2))
        self.assertEqual(self.scope.core()["version"], 0)
        self.assertEqual(self.scope.browse(), [])

    def test_legacy_progress_not_seeded(self):
        self.scope.advance(0, 9)
        self.assertEqual(self.scope.cursor(), 9)
        self.assertEqual(self.scope.history_cursor("s1"), C("s1", 0, 0))

class ReopenMigrationTwoConnectionTests(unittest.TestCase):
    def test_reopen_persists(self):
        with tempfile.TemporaryDirectory() as d:
            s = MemoryStore(d); s.scope("a").advance_history(C("s1", 0, 0), C("s1", 4, 2)); s.close()
            s2 = MemoryStore(d); self.addCleanup(s2.close)
            self.assertEqual(s2.scope("a").history_cursor("s1"), C("s1", 4, 2))

    def test_additive_migration_existing_db(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / MemoryStore.filename
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600); os.close(fd)
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE progress (scope TEXT PRIMARY KEY, through_turn INTEGER NOT NULL)")
            conn.execute("INSERT INTO progress VALUES ('a', 5)")
            conn.commit(); conn.close()
            s = MemoryStore(d); self.addCleanup(s.close)
            self.assertEqual(s.scope("a").history_cursor("s1"), C("s1", 0, 0))  # not seeded
            s.scope("a").advance_history(C("s1", 0, 0), C("s1", 2, 0))
            self.assertEqual(s.scope("a").history_cursor("s1"), C("s1", 2, 0))

    def test_two_connections_stale_conflict(self):
        with tempfile.TemporaryDirectory() as d:
            a = MemoryStore(d); b = MemoryStore(d)
            self.addCleanup(a.close); self.addCleanup(b.close)
            a.scope("x").advance_history(C("s1", 0, 0), C("s1", 3, 0))
            with self.assertRaises(Conflict):
                b.scope("x").advance_history(C("s1", 0, 0), C("s1", 4, 0))
            b.scope("x").advance_history(C("s1", 3, 0), C("s1", 4, 0))
            self.assertEqual(a.scope("x").history_cursor("s1"), C("s1", 4, 0))

if __name__ == "__main__":
    unittest.main()
