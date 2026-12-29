import unittest
from pavlusha.services.memory_store import Conflict, MemoryStore
from pavlusha_web.memory_view import MemoryView

def make(allow_edit=False):
    store = MemoryStore()
    view = MemoryView({"individual": store.scope("individual"), "global": store.scope("global")}, allow_edit=allow_edit)
    return store, view

class MemoryEditTests(unittest.TestCase):
    def setUp(self):
        self.store, self.view = make(allow_edit=True)
        self.ind = self.store.scope("individual")
        self.glob = self.store.scope("global")
    def tearDown(self): self.store.close()
    def q(self, **kw): return self.view.query(kw)
    def test_denied_default_and_scopes_flag(self):
        ro_store, ro = make()
        self.addCleanup(ro_store.close)
        self.assertEqual(ro.query({"op":"scopes"}), {"scopes":["individual","global"]})
        rec = ro_store.scope("individual").create("T","body")
        for req in [{"op":"versions","scope":"individual","id":rec["id"],"expected":1,"offset":0},
                    {"op":"revision","scope":"individual","id":rec["id"],"expected":1,"version":1,"offset":0},
                    {"op":"edit","scope":"individual","id":rec["id"],"expected":1},
                    {"op":"update","scope":"individual","id":rec["id"],"expected":1,"title":"X","content":"y"},
                    {"op":"archive","scope":"individual","id":rec["id"],"expected":1,"archived":True}]:
            with self.assertRaises(ValueError, msg=repr(req)): ro.query(req)
        self.assertEqual(self.view.query({"op":"scopes"}), {"scopes":["individual","global"],"editable":["individual"]})
        self.assertEqual(ro_store.scope("individual").read(rec["id"])["version"], 1)
    def test_constructor_allow_edit_strict_and_requires_individual(self):
        for bad in [1, "true", None]:
            with self.assertRaises(ValueError): MemoryView({"individual": self.ind}, allow_edit=bad)
        with self.assertRaises(ValueError): MemoryView({"global": self.glob}, allow_edit=True)
    def test_global_isolation(self):
        g = self.glob.create("G","global body")
        i = self.ind.create("I","ind body")
        for req in [{"op":"versions","scope":"global","id":g["id"],"expected":1,"offset":0},
                    {"op":"edit","scope":"global","id":g["id"],"expected":1},
                    {"op":"update","scope":"global","id":g["id"],"expected":1,"title":"X","content":"y"},
                    {"op":"archive","scope":"global","id":g["id"],"expected":1,"archived":True},
                    {"op":"versions","scope":"individual","id":g["id"],"expected":1,"offset":0},
                    {"op":"edit","scope":"individual","id":g["id"],"expected":1}]:
            with self.assertRaises(ValueError, msg=repr(req)): self.view.query(req)
        self.assertEqual(self.glob.read(g["id"])["content"], "global body")
        self.assertEqual(self.ind.read(i["id"])["content"], "ind body")
    def test_versions_pagination_and_revision_chunks(self):
        rec = self.ind.create("V1", "x"*9000, sources=["s1"])
        self.ind.update(rec["id"], 1, title="V2", content="y"*9000)
        self.ind.update(rec["id"], 2, content="z")
        out = self.q(op="versions", scope="individual", id=rec["id"], expected=3, offset=0)
        self.assertEqual(out["title"], "V2"); self.assertFalse(out["more"])
        self.assertEqual([x["version"] for x in out["items"]], [3,2,1])
        self.assertTrue(all(x["deleted"] is False and isinstance(x["updated_ms"], int) for x in out["items"]))
        self.assertEqual(self.q(op="versions", scope="individual", id=rec["id"], expected=3, offset=2)["items"][0]["version"], 1)
        rev = self.q(op="revision", scope="individual", id=rec["id"], expected=3, version=1, offset=0)
        self.assertEqual(rev["content"], "x"*8000); self.assertTrue(rev["more"]); self.assertEqual(rev["sources"], ["s1"])
        self.assertEqual(self.q(op="revision", scope="individual", id=rec["id"], expected=3, version=1, offset=8000)["content"], "x"*1000)
        with self.assertRaises(ValueError): self.q(op="revision", scope="individual", id=rec["id"], expected=3, version=3, offset=0)
        with self.assertRaises(ValueError): self.q(op="revision", scope="individual", id=rec["id"], expected=3, version=99, offset=0)
    def test_versions_pagination_more(self):
        rec = self.ind.create("P","0")
        for v in range(1, 25): self.ind.update(rec["id"], v, content=str(v))
        out = self.q(op="versions", scope="individual", id=rec["id"], expected=25, offset=0)
        self.assertEqual(len(out["items"]), 20); self.assertTrue(out["more"])
        out2 = self.q(op="versions", scope="individual", id=rec["id"], expected=25, offset=20)
        self.assertEqual(len(out2["items"]), 5); self.assertFalse(out2["more"])
    def test_changed_deleted_and_stale_conflict(self):
        rec = self.ind.create("T","one")
        self.ind.update(rec["id"], 1, content="two")
        with self.assertRaises(Conflict): self.q(op="edit", scope="individual", id=rec["id"], expected=1)
        with self.assertRaises(Conflict): self.q(op="update", scope="individual", id=rec["id"], expected=1, title="X", content="y")
        with self.assertRaises(Conflict): self.q(op="archive", scope="individual", id=rec["id"], expected=1, archived=True)
        with self.assertRaises(Conflict): self.q(op="versions", scope="individual", id=rec["id"], expected=1, offset=0)
        leaf = self.ind.create("Leaf","")
        self.ind.delete(leaf["id"], 1)
        with self.assertRaises(ValueError): self.q(op="edit", scope="individual", id=leaf["id"], expected=2)
        with self.assertRaises(ValueError): self.q(op="versions", scope="individual", id=leaf["id"], expected=2, offset=0)
        # deleted revision content must not leak via revision (current is deleted -> generic)
        with self.assertRaises(ValueError): self.q(op="revision", scope="individual", id=leaf["id"], expected=2, version=1, offset=0)
    def test_edit_update_archive_and_metadata_preservation(self):
        parent = self.ind.create("Parent","p")
        rec = self.ind.create("Orig","body", parent_id=parent["id"], sources=["src"], links=[])
        self.assertEqual(self.q(op="edit", scope="individual", id=rec["id"], expected=1), {"id":rec["id"],"title":"Orig","content":"body","version":1,"archived":False})
        out = self.q(op="update", scope="individual", id=rec["id"], expected=1, title="New", content="new body")
        self.assertEqual(out, {"id":rec["id"],"version":2,"archived":False})
        after = self.ind.read(rec["id"])
        self.assertEqual((after["title"], after["content"], after["parent_id"], after["sources"]), ("New","new body",parent["id"],["src"]))
        out = self.q(op="archive", scope="individual", id=rec["id"], expected=2, archived=True)
        self.assertEqual(out, {"id":rec["id"],"version":3,"archived":True})
        self.assertEqual(self.ind.read(rec["id"])["title"], "New")
        out = self.q(op="archive", scope="individual", id=rec["id"], expected=3, archived=False)
        self.assertEqual(out["archived"], False)
    def test_malformed(self):
        rec = self.ind.create("T","body")
        bad = [
            {"op":"edit","scope":"individual","id":rec["id"],"expected":1,"extra":1},
            {"op":"edit","scope":"individual","id":"A"*32,"expected":1},
            {"op":"edit","scope":"individual","id":"0"*31,"expected":1},
            {"op":"edit","scope":"individual","id":"g"*32,"expected":1},
            {"op":"edit","scope":"individual","id":rec["id"],"expected":True},
            {"op":"edit","scope":"individual","id":rec["id"],"expected":0},
            {"op":"edit","scope":"individual","id":rec["id"],"expected":1.0},
            {"op":"versions","scope":"individual","id":rec["id"],"expected":1,"offset":-1},
            {"op":"versions","scope":"individual","id":rec["id"],"expected":1,"offset":True},
            {"op":"update","scope":"individual","id":rec["id"],"expected":1,"title":"  ","content":"x"},
            {"op":"update","scope":"individual","id":rec["id"],"expected":1,"title":"x"*257,"content":"x"},
            {"op":"update","scope":"individual","id":rec["id"],"expected":1,"title":"ok","content":"a\x00b"},
            {"op":"update","scope":"individual","id":rec["id"],"expected":1,"title":"ok","content":"\ud800"},
            {"op":"update","scope":"individual","id":rec["id"],"expected":1,"title":"ok","content":"x","archived":True},
            {"op":"archive","scope":"individual","id":rec["id"],"expected":1,"archived":1},
            {"op":"archive","scope":"individual","id":rec["id"],"expected":1,"archived":"true"},
            {"op":"delete","scope":"individual","id":rec["id"],"expected":1},
            {"op":"create","scope":"individual","title":"x","content":"y"},
        ]
        for req in bad:
            with self.assertRaises(ValueError, msg=repr(req)): self.view.query(req)
        self.assertEqual(self.ind.read(rec["id"])["version"], 1)
    def test_oversize(self):
        rec = self.ind.create("T","body")
        with self.assertRaises(ValueError): self.q(op="update", scope="individual", id=rec["id"], expected=1, title="ok", content="x"*64001)
        self.assertEqual(self.q(op="update", scope="individual", id=rec["id"], expected=1, title="ok", content="x"*64000)["version"], 2)
        big = self.ind.create("Big", "x"*64001)
        with self.assertRaises(ValueError): self.q(op="edit", scope="individual", id=big["id"], expected=1)
        with self.assertRaises(ValueError): self.q(op="update", scope="individual", id=big["id"], expected=1, title="ok", content="small")
    def test_concurrent_stale_and_duplicate(self):
        rec = self.ind.create("T","one")
        # two editors both saw v1; first wins, second conflicts, no retry
        self.assertEqual(self.q(op="update", scope="individual", id=rec["id"], expected=1, title="A", content="first")["version"], 2)
        with self.assertRaises(Conflict): self.q(op="update", scope="individual", id=rec["id"], expected=1, title="B", content="second")
        self.assertEqual(self.ind.read(rec["id"])["content"], "first")
        # duplicate submission of same successful request conflicts
        with self.assertRaises(Conflict): self.q(op="update", scope="individual", id=rec["id"], expected=1, title="A", content="first")
        # archive duplicate likewise
        self.q(op="archive", scope="individual", id=rec["id"], expected=2, archived=True)
        with self.assertRaises(Conflict): self.q(op="archive", scope="individual", id=rec["id"], expected=2, archived=True)
if __name__ == "__main__": unittest.main()
