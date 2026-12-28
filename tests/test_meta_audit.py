import sqlite3
import tempfile
import unittest

from pavlusha.services.memory_store import Conflict, MemoryStore
from pavlusha.services.note_editor import NoteEditor

SCOPE = "chat:" + "b" * 32
SECRET_TITLE = "SECRET-TITLE-9f3"
SECRET_CONTENT = "SECRET-CONTENT-7e1"


def audit_rows(store):
    return [dict(r) for r in store._db.execute(
        "SELECT seq, created_at, action, note_id, revision FROM audit_log ORDER BY seq")]


def is_canonical(note_id):
    return (isinstance(note_id, str) and len(note_id) == 32
            and all(c in "0123456789abcdef" for c in note_id))


class MetaAuditTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.close)
        self.editor = NoteEditor(self.store, SCOPE)
        self.scope = self.store.scope(SCOPE)

    def test_schema_is_minimal_and_additive(self):
        cols = [r[1] for r in self.store._db.execute("PRAGMA table_info(audit_log)")]
        self.assertEqual(cols, ["seq", "created_at", "action", "note_id", "revision"])
        pk = [r[1] for r in self.store._db.execute("PRAGMA table_info(audit_log)") if r[5]]
        self.assertEqual(pk, ["seq"])

    def test_exactly_one_row_per_mutation_all_actions(self):
        parent = self.editor.invoke("memory_create", {"title": "Parent"})
        note = self.editor.invoke("memory_create", {"title": "A", "content": "one", "parent_id": parent["id"]})
        self.editor.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "B"})
        self.editor.invoke("memory_move", {"id": note["id"], "expected": 2, "parent_id": None})
        self.editor.invoke("memory_link", {"id": note["id"], "expected": 3, "links": [parent["id"]]})
        self.editor.invoke("memory_archive", {"id": note["id"], "expected": 4})
        self.editor.invoke("memory_restore", {"id": note["id"], "expected": 5})
        self.editor.invoke("memory_revert", {"id": note["id"], "expected": 6, "version": 1})
        rows = audit_rows(self.store)
        self.assertEqual([r["action"] for r in rows], [
            "memory_create", "memory_create", "memory_update", "memory_move",
            "memory_link", "memory_archive", "memory_restore", "memory_revert"])
        self.assertEqual([r["revision"] for r in rows], [1, 1, 2, 3, 4, 5, 6, 7])
        self.assertEqual([r["note_id"] for r in rows],
                         [parent["id"], note["id"], note["id"], note["id"], note["id"], note["id"], note["id"], note["id"]])
        seqs = [r["seq"] for r in rows]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(set(seqs)), len(seqs))
        self.assertTrue(all(type(r["created_at"]) is int and r["created_at"] > 0 for r in rows))
        self.assertTrue(all(is_canonical(r["note_id"]) for r in rows))

    def test_reads_and_versions_create_no_audit(self):
        note = self.editor.invoke("memory_create", {"title": "A", "content": "one"})
        before = audit_rows(self.store)
        self.editor.invoke("memory_versions", {"id": note["id"]})
        self.editor.inspect("memory_list", {})
        self.editor.inspect("memory_search", {"query": "A"})
        self.editor.inspect("memory_read", {"id": note["id"]})
        self.assertEqual(audit_rows(self.store), before)

    def test_invalid_calls_and_conflicts_create_no_audit(self):
        note = self.editor.invoke("memory_create", {"title": "A"})
        before = audit_rows(self.store)
        with self.assertRaises(ValueError):
            self.editor.invoke("memory_create", {"title": ""})
        with self.assertRaises(ValueError):
            self.editor.invoke("memory_create", {"title": "ok", "scope": "global"})
        with self.assertRaises(ValueError):
            self.editor.invoke("memory_unknown", {})
        with self.assertRaises(ValueError):
            self.editor.invoke("memory_update", {"id": "A" * 32, "expected": 1, "title": "x"})
        with self.assertRaises(Conflict):
            self.editor.invoke("memory_update", {"id": note["id"], "expected": 99, "title": "x"})
        self.assertEqual(audit_rows(self.store), before)
        self.assertEqual(self.scope.read(note["id"])["version"], 1)

    def test_direct_scope_apis_create_no_audit(self):
        item = self.scope.create("Direct")
        self.scope.update(item["id"], 1, title="Direct2")
        self.assertEqual(audit_rows(self.store), [])

    def test_privacy_no_content_scope_or_args_in_audit(self):
        note = self.editor.invoke("memory_create", {"title": SECRET_TITLE, "content": SECRET_CONTENT})
        self.editor.invoke("memory_update", {"id": note["id"], "expected": 1, "title": SECRET_TITLE, "content": SECRET_CONTENT})
        dump = repr(audit_rows(self.store))
        for secret in (SECRET_TITLE, SECRET_CONTENT, SCOPE, "global"):
            self.assertNotIn(secret, dump)
        self.assertEqual(set(audit_rows(self.store)[0]), {"seq", "created_at", "action", "note_id", "revision"})

    def test_no_model_visible_audit_api(self):
        self.assertFalse(any("audit" in name.lower() for name in dir(self.editor)))
        with self.assertRaises(ValueError):
            self.editor.invoke("memory_audit", {})
        with self.assertRaises(ValueError):
            self.editor.inspect("memory_audit", {})

    def test_audit_failure_trigger_rolls_back_revision(self):
        self.store._db.execute(
            "CREATE TRIGGER block_audit BEFORE INSERT ON audit_log "
            "BEGIN SELECT RAISE(ABORT, 'audit blocked'); END")
        try:
            with self.assertRaises(sqlite3.Error):
                self.editor.invoke("memory_create", {"title": "Doomed"})
        finally:
            self.store._db.execute("DROP TRIGGER block_audit")
        self.assertEqual(self.scope.browse(area="all"), [])
        self.assertEqual(audit_rows(self.store), [])
        ok = self.editor.invoke("memory_create", {"title": "Alive"})
        self.assertEqual(len(audit_rows(self.store)), 1)
        self.assertEqual(audit_rows(self.store)[0]["note_id"], ok["id"])

    def test_silently_skipped_audit_rolls_back_only_nested_change(self):
        with self.store.transaction():
            note = self.editor.invoke("memory_create", {"title": "Original"})
            self.store._db.execute(
                "CREATE TRIGGER skip_audit BEFORE INSERT ON audit_log "
                "BEGIN SELECT RAISE(IGNORE); END")
            with self.assertRaises(sqlite3.IntegrityError):
                self.editor.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "Lost"})
        self.assertEqual(self.scope.read(note["id"])["title"], "Original")
        self.assertEqual(len(self.scope.versions(note["id"])), 1)
        self.assertEqual([r["revision"] for r in audit_rows(self.store)], [1])

    def test_outer_rollback_rolls_back_revision_and_audit(self):
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                self.editor.invoke("memory_create", {"title": "Nested"})
                raise RuntimeError("outer rollback")
        self.assertEqual(self.scope.browse(area="all"), [])
        self.assertEqual(audit_rows(self.store), [])

    def test_nested_success_commits_exactly_one_row(self):
        with self.store.transaction():
            note = self.editor.invoke("memory_create", {"title": "Nested"})
            self.editor.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "Nested2"})
        rows = audit_rows(self.store)
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["revision"] for r in rows], [1, 2])

    def test_noncanonical_ids_rejected_for_audit(self):
        bad_ids = ["A" * 32, "a" * 31, "a" * 33, "g" * 32, "", 123, None]
        for bad in bad_ids:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                with self.store.transaction():
                    self.store._record_audit("memory_create", bad, 1)
        with self.assertRaises(ValueError):
            with self.store.transaction():
                self.store._record_audit("memory_delete", "a" * 32, 1)
        with self.assertRaises(ValueError):
            with self.store.transaction():
                self.store._record_audit("memory_create", "a" * 32, True)
        with self.assertRaises(ValueError):  # outside a transaction
            self.store._record_audit("memory_create", "a" * 32, 1)
        self.assertEqual(audit_rows(self.store), [])

    def test_reopen_persists_audit_and_seq_stays_monotonic(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(tmp)
            editor = NoteEditor(store, SCOPE)
            note = editor.invoke("memory_create", {"title": "Persist"})
            first_seq = audit_rows(store)[0]["seq"]
            store.close()
            store2 = MemoryStore(tmp)
            self.addCleanup(store2.close)
            editor2 = NoteEditor(store2, SCOPE)
            self.assertEqual(len(audit_rows(store2)), 1)
            editor2.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "Persist2"})
            rows = audit_rows(store2)
            self.assertEqual(len(rows), 2)
            self.assertGreater(rows[1]["seq"], first_seq)

    def test_existing_store_migration_adds_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(tmp)
            editor = NoteEditor(store, SCOPE)
            note = editor.invoke("memory_create", {"title": "Before"})
            store._db.execute("DROP TABLE audit_log")  # simulate pre-audit database
            store.close()
            store2 = MemoryStore(tmp)  # _SCHEMA CREATE IF NOT EXISTS recreates it
            self.addCleanup(store2.close)
            self.assertEqual(audit_rows(store2), [])
            self.assertEqual(store2.scope(SCOPE).read(note["id"])["title"], "Before")
            editor2 = NoteEditor(store2, SCOPE)
            editor2.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "After"})
            self.assertEqual(len(audit_rows(store2)), 1)


if __name__ == "__main__":
    unittest.main()
