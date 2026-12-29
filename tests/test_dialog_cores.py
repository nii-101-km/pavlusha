import tempfile
import unittest
from pathlib import Path

from pavcore.types import AgentError

from pavlusha.services.memory_store import Conflict, MemoryStore
from pavlusha_web.dialog_cores import DialogCores, DialogPrefix, dialog_scope

A = "a" * 32
B = "b" * 32
C = "c" * 32


def row(dialog_id, store_id, *, archived=False, title="Dialog"):
    return {"id": dialog_id, "title": title,
            "settings": {"core_store_id": store_id}, "archived": archived}


class FakeSession:
    def __init__(self, session_id):
        self.session_id = session_id


class FakeContext:
    def __init__(self, generation=0):
        self.generation = generation


class DialogCoresTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "store"
        self.store = MemoryStore(self.db)
        self.addCleanup(self.store.close)
        self.cores = DialogCores(self.store, allow_edit=True)

    def r(self, dialog_id=A, **kw):
        return row(dialog_id, self.store.store_id, **kw)

    def read(self, dialog_id=A, cores=None):
        return (cores or self.cores).query(self.r(dialog_id), {"op": "cores", "id": dialog_id})

    def save(self, dialog_id, expected, content, cores=None):
        return (cores or self.cores).query(
            self.r(dialog_id), {"op": "save_core", "id": dialog_id, "expected": expected, "content": content})

    def test_dialog_scope_validation(self):
        self.assertEqual(dialog_scope(A), "chat:" + A)
        for bad in ("A" * 32, "g" * 32, "a" * 31, "a" * 33, "", 123, None, b"a" * 32, "a" * 32 + " "):
            with self.assertRaises(ValueError):
                dialog_scope(bad)

    def test_constructor_strict(self):
        for bad in (1, 0, "yes", None):
            with self.assertRaises(TypeError):
                DialogCores(self.store, allow_edit=bad)
        for bad in (True, 1.5, "8192", None):
            with self.assertRaises(TypeError):
                DialogCores(self.store, limit=bad)
        for bad in (0, -1):
            with self.assertRaises(ValueError):
                DialogCores(self.store, limit=bad)
        with self.assertRaises(TypeError):
            DialogCores(object())

    def test_initial_version_zero_and_empty_save(self):
        out = self.read()
        self.assertEqual(out, {"global": {"version": 0, "content": ""},
                               "individual": {"version": 0, "content": ""},
                               "editable": True, "limit": 8192})
        out = self.save(A, 0, "")
        self.assertEqual(out["individual"], {"version": 1, "content": ""})

    def test_two_dialogs_isolated_and_global_shared(self):
        self.store.scope("global").publish("shared", 0)
        self.save(A, 0, "for-a")
        self.save(B, 0, "for-b")
        self.assertEqual(self.read(A)["individual"], {"version": 1, "content": "for-a"})
        self.assertEqual(self.read(B)["individual"], {"version": 1, "content": "for-b"})
        self.assertEqual(self.read(A)["global"], {"version": 1, "content": "shared"})
        self.assertEqual(self.read(B)["global"], {"version": 1, "content": "shared"})

    def test_rename_keeps_id_binding(self):
        self.save(A, 0, "kept")
        out = self.cores.query(self.r(A, title="Renamed"), {"op": "cores", "id": A})
        self.assertEqual(out["individual"]["content"], "kept")

    def test_restart_persistence(self):
        self.save(A, 0, "persisted")
        self.store.close()
        self.store = MemoryStore(self.db)
        self.addCleanup(self.store.close)
        out = DialogCores(self.store, allow_edit=True).query(
            self.r(A), {"op": "cores", "id": A})
        self.assertEqual(out["individual"], {"version": 1, "content": "persisted"})

    def test_archive_blocks_write_not_read(self):
        self.save(A, 0, "before")
        with self.assertRaises(ValueError):
            self.cores.query(self.r(A, archived=True),
                             {"op": "save_core", "id": A, "expected": 1, "content": "no"})
        self.assertEqual(self.store.scope(dialog_scope(A)).core(), {"version": 1, "content": "before"})
        self.assertEqual(self.read(A)["individual"]["content"], "before")

    def test_stale_and_double_write_conflict(self):
        self.save(A, 0, "one")
        with self.assertRaises(Conflict):
            self.save(A, 0, "stale")
        with self.assertRaises(Conflict):
            self.save(A, 0, "double")
        self.assertEqual(self.read(A)["individual"], {"version": 1, "content": "one"})

    def test_malformed_and_cross_dialog_no_write(self):
        bad = [
            (self.r(A), {"op": "cores", "id": B}),
            (self.r(B), {"op": "cores", "id": A}),
            (self.r(A), {"op": "cores", "id": A, "scope": "chat:" + B}),
            (self.r(A), {"op": "cores", "id": A, "extra": 1}),
            (self.r(A), {"op": "cores"}),
            (self.r(A), {"op": "unknown", "id": A}),
            (self.r(A), {"op": "save_core", "id": A, "expected": True, "content": "x"}),
            (self.r(A), {"op": "save_core", "id": A, "expected": -1, "content": "x"}),
            (self.r(A), {"op": "save_core", "id": A, "expected": 0, "content": "a\x00b"}),
            (self.r(A), {"op": "save_core", "id": A, "expected": 0, "content": 42}),
            (self.r(A), {"op": "save_core", "id": A, "expected": 0}),
            (self.r(A), {"op": "save_core", "id": A, "expected": 0, "content": "x", "path": "/tmp"}),
            ({"id": A, "settings": {}, "archived": False}, {"op": "cores", "id": A}),
            ({"id": A, "archived": False}, {"op": "cores", "id": A}),
            (None, {"op": "cores", "id": A}),
            (self.r(A), None),
            (self.r(A), {"op": "cores", "id": "A" * 32}),
        ]
        for r, d in bad:
            with self.assertRaises(ValueError, msg=repr((r, d))):
                self.cores.query(r, d)
        self.assertEqual(self.store.scope(dialog_scope(A)).core(), {"version": 0, "content": ""})
        self.assertEqual(self.store.scope(dialog_scope(B)).core(), {"version": 0, "content": ""})

    def test_wrong_store_binding(self):
        with self.assertRaises(ValueError):
            self.cores.query(row(A, "0" * 32), {"op": "cores", "id": A})
        with self.assertRaises(ValueError):
            self.cores.query(row(A, "0" * 32),
                             {"op": "save_core", "id": A, "expected": 0, "content": "x"})
        self.assertEqual(self.store.scope(dialog_scope(A)).core()["version"], 0)

    def test_disabled_edit(self):
        cores = DialogCores(self.store, allow_edit=False)
        self.assertFalse(self.read(cores=cores)["editable"])
        with self.assertRaises(ValueError):
            self.save(A, 0, "x", cores=cores)
        self.assertEqual(self.store.scope(dialog_scope(A)).core()["version"], 0)

    def test_utf8_byte_limits(self):
        cores = DialogCores(self.store, allow_edit=True, limit=4)
        self.assertEqual(self.save(A, 0, "\u00e9\u00e9", cores=cores)["individual"]["content"], "\u00e9\u00e9")
        with self.assertRaises(ValueError):
            self.save(A, 1, "\u00e9\u00e9\u00e9", cores=cores)  # 6 bytes
        with self.assertRaises(ValueError):
            self.save(A, 1, "abcde", cores=cores)
        self.assertEqual(self.store.scope(dialog_scope(A)).core()["version"], 1)

    def test_oversize_existing_individual_rejected_global_up_to_64000(self):
        self.store.scope(dialog_scope(A)).publish("12345", 0)  # > limit 4
        cores = DialogCores(self.store, allow_edit=True, limit=4)
        with self.assertRaises(ValueError):
            cores.query(self.r(A), {"op": "cores", "id": A})
        self.store.scope("global").publish("x" * 64000, 0)
        # Global at cap is fine for a dialog whose individual core is empty.
        self.assertEqual(self.read(B)["global"]["content"], "x" * 64000)
        self.store.scope("global").publish("x" * 64001, 1)
        with self.assertRaises(ValueError):
            self.read(B)

    def test_read_without_pinning_and_no_global_meta_change(self):
        self.store.scope("meta").publish("meta-1", 0)
        self.read()
        self.save(A, 0, "v1")
        self.assertEqual(self.read()["individual"]["content"], "v1")
        self.assertEqual(self.store.scope("global").core(), {"version": 0, "content": ""})
        self.assertEqual(self.store.scope("meta").core(), {"version": 1, "content": "meta-1"})
        self.store.ensure_open()  # caller store not closed

    def test_prefix_identity_and_pinning_across_epochs(self):
        prefix = DialogPrefix(self.store, A)
        self.assertEqual(prefix.name, "dialog_prefix")
        self.assertEqual(prefix.session_identity(),
                         {"store_id": self.store.store_id, "scope": "chat:" + A})
        prefix.start({"session": FakeSession("s1"), "context": FakeContext(0)})
        self.assertEqual(list(prefix.context_prefix()), [])
        self.store.scope("global").publish("g1", 0)
        self.store.scope(dialog_scope(A)).publish("a1", 0)
        self.assertEqual(list(prefix.context_prefix()), [])  # epoch 0 frozen empty
        prefix.start({"session": FakeSession("s1"), "context": FakeContext(1)})
        out = list(prefix.context_prefix())
        self.assertEqual([m["role"] for m in out], ["user", "user"])
        self.assertIn("[Memory core: global, version 1]", out[0]["content"])
        self.assertIn("g1", out[0]["content"])
        self.assertIn("[Memory core: individual, version 1]", out[1]["content"])
        self.assertIn("a1", out[1]["content"])
        self.assertNotIn("meta", out[0]["content"] + out[1]["content"])
        self.store.scope(dialog_scope(A)).publish("a2", 1)
        self.assertIn("a1", list(prefix.context_prefix())[1]["content"])  # same epoch frozen
        prefix.start({"session": FakeSession("s1"), "context": FakeContext(2)})
        self.assertIn("a2", list(prefix.context_prefix())[1]["content"])

    def test_prefix_isolated_and_fails_closed(self):
        self.store.scope(dialog_scope(B)).publish("other", 0)
        prefix = DialogPrefix(self.store, A)
        prefix.start({"session": FakeSession("s"), "context": FakeContext(0)})
        self.assertEqual(list(prefix.context_prefix()), [])
        with self.assertRaises(ValueError):
            DialogPrefix(self.store, "bad")
        self.store.close()
        with self.assertRaises(AgentError) as cm:
            list(prefix.context_prefix())
        self.assertNotIn(str(self.db), str(cm.exception))


if __name__ == "__main__":
    unittest.main()
