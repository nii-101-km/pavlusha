import copy
import unittest

from pavlusha.services.memory_store import Conflict, MemoryStore
from pavlusha_web.dialog_cores import DialogCores, dialog_scope

A = "a" * 32
B = "b" * 32


def list_req(**over):
    req = {"op": "list", "scope": "individual", "area": "active", "query": "", "parent_id": None, "offset": 0}
    req.update(over)
    return req


def read_req(note_id, **over):
    req = {"op": "read", "scope": "individual", "id": note_id, "offset": 0, "version": 1}
    req.update(over)
    return req


class DialogNotesTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.close)
        self.scope_a = self.store.scope(dialog_scope(A))
        self.scope_b = self.store.scope(dialog_scope(B))
        self.note_a = self.scope_a.create("A note", "alpha body")
        self.note_b = self.scope_b.create("B note", "beta body")
        self.global_note = self.store.scope("global").create("G note", "global body")
        self.meta_note = self.store.scope("meta").create("M note", "meta body")

    def row(self, dialog_id=A, *, archived=False, store_id=None, settings=None):
        if settings is None:
            settings = {"core_store_id": self.store.store_id if store_id is None else store_id}
        return {"id": dialog_id, "settings": settings, "archived": archived}

    def cores(self, **kw):
        return DialogCores(self.store, **kw)

    def notes(self, cores, row, request, dialog_id=None):
        return cores.query(row, {"op": "notes", "id": row["id"] if dialog_id is None else dialog_id, "request": request})

    # -- constructor / grants -------------------------------------
    def test_constructor_strict_bools_and_edit_requires_notes(self):
        for bad in (1, 0, "true", None):
            with self.assertRaises(TypeError):
                self.cores(allow_notes=bad)
            with self.assertRaises(TypeError):
                self.cores(allow_notes=True, allow_note_edit=bad)
        with self.assertRaises(ValueError):
            self.cores(allow_note_edit=True)
        self.assertFalse(self.cores().notes_enabled)
        self.assertTrue(self.cores(allow_notes=True).notes_enabled)
        self.assertTrue(self.cores(allow_notes=True, allow_note_edit=True).notes_enabled)

    def test_notes_enabled_is_read_only(self):
        cores = self.cores(allow_notes=True)
        with self.assertRaises(AttributeError):
            cores.notes_enabled = False
        self.assertTrue(cores.notes_enabled)

    def test_grants_independent_of_core_editing(self):
        # Core editing alone does not enable notes.
        cores = self.cores(allow_edit=True)
        with self.assertRaises(ValueError):
            self.notes(cores, self.row(), {"op": "scopes"})
        # Notes alone do not enable core saving.
        cores = self.cores(allow_notes=True)
        self.assertEqual(self.notes(cores, self.row(), {"op": "scopes"}), {"scopes": ["individual"]})
        with self.assertRaises(ValueError):
            cores.query(self.row(), {"op": "save_core", "id": A, "expected": 0, "content": "x"})
        # Core editing still works when notes are enabled.
        cores = self.cores(allow_edit=True, allow_notes=True)
        out = cores.query(self.row(), {"op": "save_core", "id": A, "expected": 0, "content": "core"})
        self.assertEqual(out["individual"]["content"], "core")

    # -- envelope / binding ---------------------------------------
    def test_notes_disabled_rejects_all(self):
        cores = self.cores()
        for req in ({"op": "scopes"}, list_req(), read_req(self.note_a["id"])):
            with self.assertRaises(ValueError):
                self.notes(cores, self.row(), req)

    def test_exact_envelope_and_request_type(self):
        cores = self.cores(allow_notes=True)
        row = self.row()
        with self.assertRaises(ValueError):
            cores.query(row, {"op": "notes", "id": A})  # missing request
        with self.assertRaises(ValueError):
            cores.query(row, {"op": "notes", "id": A, "request": {"op": "scopes"}, "extra": 1})
        with self.assertRaises(ValueError):
            cores.query(row, {"op": "notes", "id": A, "request": "scopes"})
        with self.assertRaises(ValueError):
            cores.query(row, {"op": "notes", "id": A, "request": None})

    def test_binding_mismatch_and_malformed(self):
        cores = self.cores(allow_notes=True)
        req = {"op": "scopes"}
        with self.assertRaises(ValueError):
            self.notes(cores, self.row(), req, dialog_id=B)  # row A vs id B
        with self.assertRaises(ValueError):
            self.notes(cores, self.row(store_id="0" * 32), req)
        with self.assertRaises(ValueError):
            self.notes(cores, self.row(settings={}), req)
        with self.assertRaises(ValueError):
            self.notes(cores, self.row(settings="nope"), req)
        with self.assertRaises(ValueError):
            cores.query(self.row(), {"op": "notes", "id": "not-hex", "request": req})
        with self.assertRaises(ValueError):
            cores.query(self.row(), {"op": "notes", "id": "A" * 32, "request": req})

    def test_archived_must_be_strict_bool(self):
        cores = self.cores(allow_notes=True, allow_note_edit=True)
        for bad in (1, 0, "false", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.notes(cores, self.row(archived=bad), {"op": "scopes"})
        row = self.row()
        del row["archived"]
        with self.assertRaises(ValueError):
            self.notes(cores, row, {"op": "scopes"})

    # -- isolation --------------------------------------------------
    def test_scopes_and_list_isolation(self):
        cores = self.cores(allow_notes=True)
        self.assertEqual(self.notes(cores, self.row(), {"op": "scopes"}), {"scopes": ["individual"]})
        out = self.notes(cores, self.row(), list_req())
        self.assertEqual([i["id"] for i in out["items"]], [self.note_a["id"]])
        out_b = self.notes(cores, self.row(B), list_req())
        self.assertEqual([i["id"] for i in out_b["items"]], [self.note_b["id"]])

    def test_cross_note_ids_and_other_scopes_rejected(self):
        cores = self.cores(allow_notes=True, allow_note_edit=True)
        for nid in (self.note_b["id"], self.global_note["id"], self.meta_note["id"]):
            with self.assertRaises(ValueError, msg=nid):
                self.notes(cores, self.row(), read_req(nid))
            with self.assertRaises(ValueError, msg=nid):
                self.notes(cores, self.row(), {"op": "edit", "scope": "individual", "id": nid, "expected": 1})
            with self.assertRaises(ValueError, msg=nid):
                self.notes(cores, self.row(), {"op": "update", "scope": "individual", "id": nid, "expected": 1, "title": "X", "content": "y"})
        for scope in ("global", "meta", "chat:" + B, "individual "):
            with self.assertRaises(ValueError, msg=scope):
                self.notes(cores, self.row(), list_req(scope=scope))
            with self.assertRaises(ValueError, msg=scope):
                self.notes(cores, self.row(), read_req(self.note_a["id"], scope=scope))
        # Own note is readable.
        out = self.notes(cores, self.row(), read_req(self.note_a["id"]))
        self.assertEqual(out["content"], "alpha body")

    def test_nested_key_injection_rejected_and_request_unmodified(self):
        cores = self.cores(allow_notes=True, allow_note_edit=True)
        req = list_req()
        req["path"] = "/etc/passwd"
        req["scope"] = "global"
        snapshot = copy.deepcopy(req)
        with self.assertRaises(ValueError):
            self.notes(cores, self.row(), req)
        self.assertEqual(req, snapshot)
        req2 = read_req(self.note_a["id"])
        req2["extra"] = True
        with self.assertRaises(ValueError):
            self.notes(cores, self.row(), req2)
        # A valid request is passed through unchanged.
        req3 = read_req(self.note_a["id"])
        snapshot3 = copy.deepcopy(req3)
        self.assertEqual(self.notes(cores, self.row(), req3)["id"], self.note_a["id"])
        self.assertEqual(req3, snapshot3)

    # -- editing permissions ----------------------------------------
    def test_read_only_without_note_edit(self):
        cores = self.cores(allow_notes=True)
        self.assertEqual(self.notes(cores, self.row(), {"op": "scopes"}), {"scopes": ["individual"]})
        nid = self.note_a["id"]
        for req in ({"op": "edit", "scope": "individual", "id": nid, "expected": 1},
                    {"op": "update", "scope": "individual", "id": nid, "expected": 1, "title": "X", "content": "y"},
                    {"op": "archive", "scope": "individual", "id": nid, "expected": 1, "archived": True},
                    {"op": "versions", "scope": "individual", "id": nid, "expected": 1, "offset": 0},
                    {"op": "revision", "scope": "individual", "id": nid, "expected": 1, "version": 1, "offset": 0}):
            with self.assertRaises(ValueError, msg=repr(req)):
                self.notes(cores, self.row(), req)
        self.assertEqual(self.scope_a.read(nid)["version"], 1)

    def test_edit_allowed_when_granted(self):
        cores = self.cores(allow_notes=True, allow_note_edit=True)
        self.assertEqual(self.notes(cores, self.row(), {"op": "scopes"}),
                         {"scopes": ["individual"], "editable": ["individual"]})
        nid = self.note_a["id"]
        out = self.notes(cores, self.row(), {"op": "edit", "scope": "individual", "id": nid, "expected": 1})
        self.assertEqual(out["content"], "alpha body")
        out = self.notes(cores, self.row(), {"op": "update", "scope": "individual", "id": nid, "expected": 1, "title": "A2", "content": "alpha v2"})
        self.assertEqual(out, {"id": nid, "version": 2, "archived": False})
        self.assertEqual(self.scope_a.read(nid)["content"], "alpha v2")
        self.assertEqual(self.scope_b.read(self.note_b["id"])["content"], "beta body")

    def test_archived_dialog_is_read_only(self):
        cores = self.cores(allow_notes=True, allow_note_edit=True)
        row = self.row(archived=True)
        self.assertEqual(self.notes(cores, row, {"op": "scopes"}), {"scopes": ["individual"]})
        self.assertEqual(self.notes(cores, row, read_req(self.note_a["id"]))["content"], "alpha body")
        nid = self.note_a["id"]
        for req in ({"op": "edit", "scope": "individual", "id": nid, "expected": 1},
                    {"op": "update", "scope": "individual", "id": nid, "expected": 1, "title": "X", "content": "y"},
                    {"op": "archive", "scope": "individual", "id": nid, "expected": 1, "archived": True}):
            with self.assertRaises(ValueError, msg=repr(req)):
                self.notes(cores, row, req)
        self.assertEqual(self.scope_a.read(nid)["version"], 1)

    # -- conflicts ----------------------------------------------------
    def test_stale_version_conflict(self):
        cores = self.cores(allow_notes=True, allow_note_edit=True)
        nid = self.note_a["id"]
        with self.assertRaises(Conflict):
            self.notes(cores, self.row(), {"op": "update", "scope": "individual", "id": nid, "expected": 99, "title": "X", "content": "y"})
        self.notes(cores, self.row(), {"op": "update", "scope": "individual", "id": nid, "expected": 1, "title": "A2", "content": "v2"})
        with self.assertRaises(Conflict):
            self.notes(cores, self.row(), {"op": "update", "scope": "individual", "id": nid, "expected": 1, "title": "X", "content": "y"})
        with self.assertRaises(Conflict):
            self.notes(cores, self.row(), {"op": "versions", "scope": "individual", "id": nid, "expected": 1, "offset": 0})
        self.assertEqual(self.scope_a.read(nid)["version"], 2)

    def test_existing_cores_op_preserved(self):
        cores = self.cores(allow_notes=True, allow_note_edit=True)
        out = cores.query(self.row(), {"op": "cores", "id": A})
        self.assertEqual(out["limit"], 8192)
        self.assertFalse(out["editable"])
        self.assertEqual(out["individual"]["version"], 0)


if __name__ == "__main__":
    unittest.main()
