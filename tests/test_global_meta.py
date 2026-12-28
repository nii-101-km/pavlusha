import unittest
from pathlib import Path

from pavlusha.services.memory_store import MemoryStore
from pavlusha.services.note_editor import GlobalNoteEditor, NoteEditor

PERSONAL = "chat:" + "a" * 32
WRITES = [
    ("memory_create", {"title": "X"}),
    ("memory_update", {"id": "x", "expected": 1, "title": "Y"}),
    ("memory_move", {"id": "x", "expected": 1, "parent_id": None}),
    ("memory_link", {"id": "x", "expected": 1, "links": []}),
    ("memory_archive", {"id": "x", "expected": 1}),
    ("memory_restore", {"id": "x", "expected": 1}),
    ("memory_revert", {"id": "x", "expected": 1, "version": 1}),
]


def audit_rows(store):
    return [dict(r) for r in store._db.execute(
        "SELECT seq, created_at, action, note_id, revision FROM audit_log ORDER BY seq")]


class GlobalNoteEditorTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.close)
        self.global_scope = self.store.scope("global")
        self.personal_scope = self.store.scope(PERSONAL)

    def test_bound_only_to_literal_global(self):
        editor = GlobalNoteEditor(self.store, allow_global_write=True)
        self.assertEqual(editor._scope.name, "global")
        # Personal editor still rejects global in any case form.
        for bad in ("global", "GLOBAL", "Global"):
            with self.assertRaises(ValueError):
                NoteEditor(self.store, bad)

    def test_malformed_grants_rejected(self):
        for bad in (1, 0, "true", "True", None, [], [True], 1.0):
            with self.subTest(grant=repr(bad)):
                with self.assertRaises(ValueError):
                    GlobalNoteEditor(self.store, allow_global_write=bad)
        # Keyword-only: positional grant is a TypeError.
        with self.assertRaises(TypeError):
            GlobalNoteEditor(self.store, True)

    def test_default_denies_all_writes_but_allows_reads(self):
        editor = GlobalNoteEditor(self.store)  # default False
        seed = self.global_scope.create("Seed", content="hello")
        for name, args in WRITES:
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    editor.invoke(name, args)
        # Reads still work: versions via invoke, inspect via inspect.
        self.assertEqual(editor.invoke("memory_versions", {"id": seed["id"]})["versions"][0]["version"], 1)
        self.assertEqual(editor.inspect("memory_read", {"id": seed["id"]})["content"], "hello")
        self.assertEqual(len(editor.inspect("memory_list", {})["entries"]), 1)
        self.assertEqual(len(editor.inspect("memory_search", {"query": "Seed"})["entries"]), 1)
        # No mutation, no audit.
        self.assertEqual(self.global_scope.read(seed["id"])["version"], 1)
        self.assertEqual(audit_rows(self.store), [])

    def test_granted_writes_reuse_handlers_and_audit(self):
        editor = GlobalNoteEditor(self.store, allow_global_write=True)
        note = editor.invoke("memory_create", {"title": "A", "content": "one"})
        upd = editor.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "B"})
        self.assertEqual((upd["title"], upd["version"]), ("B", 2))
        arch = editor.invoke("memory_archive", {"id": note["id"], "expected": 2})
        self.assertTrue(arch["archived"])
        rows = audit_rows(self.store)
        self.assertEqual([r["action"] for r in rows], ["memory_create", "memory_update", "memory_archive"])
        self.assertEqual([r["revision"] for r in rows], [1, 2, 3])
        self.assertTrue(all(r["note_id"] == note["id"] for r in rows))
        # Reads create no audit.
        editor.invoke("memory_versions", {"id": note["id"]})
        editor.inspect("memory_read", {"id": note["id"]})
        self.assertEqual(len(audit_rows(self.store)), 3)

    def test_privacy_between_personal_and_global(self):
        personal = NoteEditor(self.store, PERSONAL)
        granted = GlobalNoteEditor(self.store, allow_global_write=True)
        denied = GlobalNoteEditor(self.store, allow_global_write=False)
        mine = personal.invoke("memory_create", {"title": "Private"})
        shared = granted.invoke("memory_create", {"title": "Shared"})
        # Each editor sees only its own scope.
        self.assertEqual([e["id"] for e in personal.inspect("memory_list", {})["entries"]], [mine["id"]])
        self.assertEqual([e["id"] for e in granted.inspect("memory_list", {})["entries"]], [shared["id"]])
        # Cross-scope access is unavailable, not leaked.
        with self.assertRaises(ValueError):
            granted.invoke("memory_update", {"id": mine["id"], "expected": 1, "title": "stolen"})
        with self.assertRaises(ValueError):
            personal.invoke("memory_update", {"id": shared["id"], "expected": 1, "title": "stolen"})
        with self.assertRaises(ValueError):
            denied.invoke("memory_versions", {"id": mine["id"]})
        # Scope cannot be selected via tool args.
        with self.assertRaises(ValueError):
            granted.invoke("memory_create", {"title": "bad", "scope": "global"})
        with self.assertRaises(ValueError):
            granted.invoke("memory_create", {"title": "bad", "scope": PERSONAL})
        self.assertEqual(self.personal_scope.read(mine["id"])["title"], "Private")
        self.assertEqual(self.global_scope.read(shared["id"])["title"], "Shared")

    def test_session_identity_includes_grant(self):
        work, session = Path("work"), Path("session")
        denied = GlobalNoteEditor(self.store, allow_global_write=False)
        granted = GlobalNoteEditor(self.store, allow_global_write=True)
        personal = NoteEditor(self.store, PERSONAL)
        self.assertEqual(denied.session_identity(work, session)["scope"], "global")
        self.assertFalse(denied.session_identity(work, session)["allow_global_write"])
        self.assertTrue(granted.session_identity(work, session)["allow_global_write"])
        self.assertNotEqual(denied.session_identity(work, session), granted.session_identity(work, session))
        # Personal identity is unchanged (no grant key).
        self.assertEqual(personal.session_identity(work, session), {"store_id": self.store.store_id, "scope": PERSONAL})

    def test_denied_write_after_granted_seed_leaves_state(self):
        granted = GlobalNoteEditor(self.store, allow_global_write=True)
        note = granted.invoke("memory_create", {"title": "Keep"})
        denied = GlobalNoteEditor(self.store, allow_global_write=False)
        with self.assertRaises(ValueError):
            denied.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "changed"})
        self.assertEqual(self.global_scope.read(note["id"])["title"], "Keep")
        self.assertEqual(len(audit_rows(self.store)), 1)


if __name__ == "__main__":
    unittest.main()
