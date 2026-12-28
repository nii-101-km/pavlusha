import unittest
from pavlusha.services.memory_store import Conflict, MemoryStore
from pavlusha.services.note_editor import NoteEditor

KEYS = {"id", "title", "version", "archived", "deleted"}

class NoteEditorTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.close)
        self.editor = NoteEditor(self.store, "chat:" + "a" * 32)
        self.scope = self.store.scope("chat:" + "a" * 32)

    def test_lifecycle(self):
        parent = self.editor.invoke("memory_create", {"title": "Parent"})
        self.assertEqual(set(parent), KEYS)
        note = self.editor.invoke("memory_create", {"title": "A", "content": "one", "parent_id": parent["id"], "sources": ["turn:1"]})
        self.assertEqual(note["version"], 1)
        upd = self.editor.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "B", "content": "changed"})
        self.assertEqual((upd["title"], upd["version"]), ("B", 2))
        moved = self.editor.invoke("memory_move", {"id": note["id"], "expected": 2, "parent_id": None})
        self.assertEqual(moved["version"], 3)
        linked = self.editor.invoke("memory_link", {"id": note["id"], "expected": 3, "links": [parent["id"]]})
        self.assertEqual(linked["version"], 4)
        self.assertEqual(self.scope.read(note["id"])["links"], [parent["id"]])
        arch = self.editor.invoke("memory_archive", {"id": note["id"], "expected": 4})
        self.assertTrue(arch["archived"])
        rest = self.editor.invoke("memory_restore", {"id": note["id"], "expected": 5})
        self.assertFalse(rest["archived"])
        versions = self.editor.invoke("memory_versions", {"id": note["id"]})["versions"]
        self.assertEqual([v["version"] for v in versions], [6, 5, 4, 3, 2, 1])
        self.assertTrue(all(set(v) == {"version", "updated_at", "deleted"} for v in versions))
        page = self.editor.invoke("memory_versions", {"id": note["id"], "offset": 5})["versions"]
        self.assertEqual([v["version"] for v in page], [1])

    def test_stale_conflicts_propagate_and_no_retry(self):
        note = self.editor.invoke("memory_create", {"title": "A"})
        self.editor.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "B"})
        with self.assertRaises(Conflict):
            self.editor.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "lost"})
        with self.assertRaises(Conflict):
            self.editor.invoke("memory_archive", {"id": note["id"], "expected": 1})
        self.assertEqual(self.scope.read(note["id"])["title"], "B")

    def test_cycle_rejected(self):
        parent = self.editor.invoke("memory_create", {"title": "P"})
        child = self.editor.invoke("memory_create", {"title": "C", "parent_id": parent["id"]})
        with self.assertRaises(ValueError):
            self.editor.invoke("memory_move", {"id": parent["id"], "expected": 1, "parent_id": child["id"]})
        self.assertEqual(self.scope.read(parent["id"])["version"], 1)

    def test_archive_restore_subtree_inheritance(self):
        parent = self.editor.invoke("memory_create", {"title": "P"})
        child = self.editor.invoke("memory_create", {"title": "C", "parent_id": parent["id"]})
        self.editor.invoke("memory_archive", {"id": parent["id"], "expected": 1})
        self.assertEqual(self.scope.browse(), [])
        self.assertEqual(len(self.scope.browse(area="archive")), 1)
        self.assertEqual(len(self.scope.browse(parent_id=parent["id"], area="archive")), 1)
        self.editor.invoke("memory_restore", {"id": parent["id"], "expected": 2})
        self.assertEqual(len(self.scope.browse()), 1)
        self.assertEqual(len(self.scope.browse(parent_id=parent["id"])), 1)

    def test_revert_creates_new_revision(self):
        note = self.editor.invoke("memory_create", {"title": "A", "content": "one"})
        self.editor.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "B", "content": "two"})
        reverted = self.editor.invoke("memory_revert", {"id": note["id"], "expected": 2, "version": 1})
        self.assertEqual((reverted["title"], reverted["version"]), ("A", 3))
        self.assertEqual(self.scope.read(note["id"], 2)["title"], "B")
        with self.assertRaises(ValueError):
            self.editor.invoke("memory_revert", {"id": note["id"], "expected": 3, "version": 99})

    def test_malformed_inputs(self):
        bad = [
            ("memory_create", {"title": ""}), ("memory_create", {"title": "x" * 257}),
            ("memory_create", {"title": "ok", "content": "x" * 32001}),
            ("memory_create", {"title": "ok", "expected": 1}),
            ("memory_create", {"title": "ok", "links": ["a", "a"]}),
            ("memory_create", {"title": "ok", "links": ["x"] * 65}),
            ("memory_create", {"title": "ok", "scope": "global"}),
            ("memory_delete", {"id": "x", "expected": 1}),
            ("memory_update", {"id": "x", "expected": True, "title": "t"}),
            ("memory_update", {"id": "x", "expected": 0, "title": "t"}),
            ("memory_update", {"id": "x", "expected": 1}),
            ("memory_update", {"id": "x", "expected": 1, "archived": True}),
            ("memory_versions", {"id": "x", "offset": -1}),
            ("memory_versions", {"id": "x", "offset": True}),
            ("memory_revert", {"id": "x", "expected": 1, "version": 0}),
            ("unknown", {}),
        ]
        for name, args in bad:
            with self.subTest(name=name, args=str(args)[:60]):
                with self.assertRaises(ValueError):
                    self.editor.invoke(name, args)
        with self.assertRaises(ValueError):
            self.editor.invoke("memory_create", "not-a-dict")
        self.assertEqual(self.scope.browse(area="all"), [])

    def test_scope_binding_and_isolation(self):
        for bad_scope in ["global", "GLOBAL", " Global", "", "  ", "x" * 129, "a\nb", 123, None]:
            with self.subTest(scope=repr(bad_scope)):
                with self.assertRaises(ValueError):
                    NoteEditor(self.store, bad_scope)
        note = self.editor.invoke("memory_create", {"title": "Mine"})
        other = NoteEditor(self.store, "chat:" + "b" * 32)
        with self.assertRaises(ValueError):
            other.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "stolen"})
        with self.assertRaises(ValueError):
            other.invoke("memory_versions", {"id": note["id"]})
        with self.assertRaises(ValueError):
            self.editor.invoke("memory_create", {"title": "bad", "parent_id": "no-such-id"})
        self.assertEqual(self.store.scope("global").browse(area="all"), [])
        self.assertEqual(self.store.scope("global").core(), {"version": 0, "content": ""})
        self.assertEqual(self.scope.core(), {"version": 0, "content": ""})

    def test_transaction_rollback(self):
        note = self.editor.invoke("memory_create", {"title": "keep"})
        with self.assertRaises(Conflict):
            with self.store.transaction():
                self.editor.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "changed"})
                self.editor.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "stale"})
        self.assertEqual(self.scope.read(note["id"])["title"], "keep")
        self.assertEqual(self.scope.read(note["id"])["version"], 1)

    def test_strict_version_bounds_and_unicode(self):
        for scope in ("a\u200bb", "a\x85b"):
            with self.assertRaises(ValueError):
                NoteEditor(self.store, scope)
        key = self.editor.invoke("memory_create", {"title": "Original"})["id"]
        for name, args in (
            ("memory_revert", dict(id=key, expected=1, version=2**80)),
            ("memory_update", dict(id=key, expected=2**31, title="changed")),
            ("memory_versions", dict(id=key, offset=2**31)),
            ("memory_link", dict(id=key, expected=1, links=["ab\u200b"])),
            ("memory_create", dict(title="bad", sources=["\ud800"])),
            ("memory_create", dict(title="bad", content="\ud800")),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.editor.invoke(name, args)
        self.assertEqual(self.scope.read(key)["version"], 1)
        self.assertEqual(len(self.scope.browse()), 1)

    def test_version_page_boundaries(self):
        key = self.editor.invoke("memory_create", {"title": "A"})["id"]
        for version in range(1, 53):
            self.editor.invoke("memory_update", dict(id=key, expected=version, content=str(version)))
        for offset, expected in ((0, range(53, 3, -1)), (50, [3, 2, 1]), (53, [])):
            page = self.editor.invoke("memory_versions", dict(id=key, offset=offset))
            self.assertEqual([v["version"] for v in page["versions"]], list(expected))

    def test_foreign_references_and_revert_do_not_modify_scopes(self):
        key = self.editor.invoke("memory_create", {"title": "Mine"})["id"]
        for label in ("other", "global"):
            scope = self.store.scope(label)
            foreign = scope.create("Private")["id"]
            for name, args in (
                ("memory_move", dict(id=key, expected=1, parent_id=foreign)),
                ("memory_link", dict(id=key, expected=1, links=[foreign])),
                ("memory_revert", dict(id=foreign, expected=1, version=1)),
                ("memory_versions", dict(id=foreign, offset=50)),
            ):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    self.editor.invoke(name, args)
            self.assertEqual(scope.read(foreign)["version"], 1)
        self.assertEqual(self.scope.read(key)["version"], 1)
