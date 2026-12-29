import unittest

from pavlusha.services.memory_store import MemoryStore
from pavlusha_web.memory_view import MemoryView


def make_view():
    store = MemoryStore()
    view = MemoryView({"individual": store.scope("individual"), "global": store.scope("global")})
    return store, view


def lst(view, **kw):
    req = {"op": "list", "scope": "individual", "area": "active", "query": "", "parent_id": None, "offset": 0}
    req.update(kw)
    return view.query(req)


def read(view, entry_id, **kw):
    req = {"op": "read", "scope": "individual", "id": entry_id, "offset": 0, "version": 1}
    req.update(kw)
    return view.query(req)


class MemoryViewTests(unittest.TestCase):
    def setUp(self):
        self.store, self.view = make_view()
        self.ind = self.store.scope("individual")
        self.glob = self.store.scope("global")

    def tearDown(self):
        self.store.close()

    def test_scopes_granted_only(self):
        self.assertEqual(self.view.query({"op": "scopes"}), {"scopes": ["individual", "global"]})
        only = MemoryView({"global": self.glob})
        self.assertEqual(only.query({"op": "scopes"}), {"scopes": ["global"]})
        with self.assertRaises(ValueError):
            only.query({"op": "list", "scope": "individual", "area": "active", "query": "", "parent_id": None, "offset": 0})

    def test_constructor_rejects_bad_scopes(self):
        for bad in [{}, {"other": self.ind}, {"individual": self.glob}, {"individual": object()}, [], None, {"individual": self.ind, "x": self.glob}]:
            with self.assertRaises(ValueError, msg=repr(bad)):
                MemoryView(bad)

    def test_list_direct_children_and_parent(self):
        parent = self.ind.create("Parent", "p")
        child = self.ind.create("Child", "c", parent_id=parent["id"])
        other = self.ind.create("Other", "o")
        roots = lst(self.view)
        self.assertEqual({i["id"] for i in roots["items"]}, {parent["id"], other["id"]})
        self.assertFalse(roots["more"])
        kids = lst(self.view, parent_id=parent["id"])
        self.assertEqual([i["id"] for i in kids["items"]], [child["id"]])
        self.assertEqual(kids["items"][0], {"id": child["id"], "title": "Child", "version": 1, "archived": False})

    def test_list_search_descendants_trimmed_and_literal(self):
        parent = self.ind.create("Root", "nothing")
        self.ind.create("Needle child", "body", parent_id=parent["id"])
        self.ind.create("Other", "needle in body")
        res = lst(self.view, query="  needle  ")
        self.assertEqual(len(res["items"]), 2)
        # literal: % and _ are not wildcards
        self.ind.create("100% sure", "x")
        self.assertEqual(len(lst(self.view, query="100%")["items"]), 1)
        self.assertEqual(len(lst(self.view, query="100_")["items"]), 0)
        with self.assertRaises(ValueError):
            lst(self.view, query="x", parent_id=parent["id"])
        with self.assertRaises(ValueError):
            lst(self.view, query="x" * 257)
        self.assertEqual(lst(self.view, query="x" * 256)["items"], [])

    def test_list_pagination_20_and_more(self):
        for i in range(25):
            self.ind.create(f"Note {i:02d}", "")
        page1 = lst(self.view)
        self.assertEqual(len(page1["items"]), 20)
        self.assertTrue(page1["more"])
        page2 = lst(self.view, offset=20)
        self.assertEqual(len(page2["items"]), 5)
        self.assertFalse(page2["more"])
        self.assertEqual(lst(self.view, offset=2**31 - 1), {"items": [], "more": False})

    def test_archive_areas(self):
        a = self.ind.create("Active", "")
        b = self.ind.create("Archived", "")
        self.ind.update(b["id"], 1, archived=True)
        self.assertEqual([i["id"] for i in lst(self.view)["items"]], [a["id"]])
        self.assertEqual([i["id"] for i in lst(self.view, area="archive")["items"]], [b["id"]])
        self.assertEqual(len(lst(self.view, area="all")["items"]), 2)
        self.assertTrue(lst(self.view, area="archive")["items"][0]["archived"])

    def test_read_chunking_unicode_and_updated_ms(self):
        content = "\u00e9\U0001f600" * 5000  # 10000 Python chars
        rec = self.ind.create("Uni", content, sources=["s1", "s2"])
        first = read(self.view, rec["id"])
        self.assertEqual(first["content"], content[:8000])
        self.assertTrue(first["more"])
        self.assertEqual(first["sources"], ["s1", "s2"])
        self.assertIsInstance(first["updated_ms"], int)
        self.assertGreater(first["updated_ms"], 0)
        second = read(self.view, rec["id"], offset=8000)
        self.assertEqual(second["content"], content[8000:])
        self.assertFalse(second["more"])
        self.assertEqual(read(self.view, rec["id"], offset=10000)["content"], "")
        self.assertEqual(read(self.view, rec["id"], offset=2**31 - 1)["content"], "")

    def test_read_stale_version_deleted_unknown_cross_scope(self):
        rec = self.ind.create("V", "one")
        self.ind.update(rec["id"], 1, content="two")
        with self.assertRaises(ValueError):
            read(self.view, rec["id"], version=1)
        self.assertEqual(read(self.view, rec["id"], version=2)["content"], "two")
        with self.assertRaises(ValueError):
            read(self.view, "0" * 32, version=1)
        # same id string in global is unknown there
        with self.assertRaises(ValueError):
            read(self.view, rec["id"], scope="global", version=1)
        leaf = self.ind.create("Leaf", "")
        self.ind.delete(leaf["id"], 1)
        with self.assertRaises(ValueError):
            read(self.view, leaf["id"], version=2)
        self.assertNotIn(leaf["id"], [i["id"] for i in lst(self.view, area="all")["items"]])

    def test_sources_bounded(self):
        rec = self.ind.create("Src", "", sources=["x" * 300] + [f"s{i}" for i in range(25)])
        out = read(self.view, rec["id"])
        self.assertEqual(len(out["sources"]), 20)
        self.assertEqual(out["sources"][0], "x" * 256)
        self.assertTrue(all(len(s) <= 256 for s in out["sources"]))

    def test_invalid_inputs_generic_value_error(self):
        rec = self.ind.create("T", "body")
        bad = [
            None, [], "x", {}, {"op": "nope"}, {"op": 1}, {"op": "scopes", "extra": 1},
            {"op": "list", "scope": "individual", "area": "active", "query": "", "parent_id": None},  # missing offset
            {"op": "list", "scope": "individual", "area": "active", "query": "", "parent_id": None, "offset": 0, "path": "/etc/passwd"},
            {"op": "list", "scope": "unknown", "area": "active", "query": "", "parent_id": None, "offset": 0},
            {"op": "list", "scope": "individual", "area": "bogus", "query": "", "parent_id": None, "offset": 0},
            {"op": "list", "scope": "individual", "area": "active", "query": None, "parent_id": None, "offset": 0},
            {"op": "list", "scope": "individual", "area": "active", "query": "", "parent_id": "", "offset": 0},
            {"op": "list", "scope": "individual", "area": "active", "query": "", "parent_id": None, "offset": True},
            {"op": "list", "scope": "individual", "area": "active", "query": "", "parent_id": None, "offset": -1},
            {"op": "list", "scope": "individual", "area": "active", "query": "", "parent_id": None, "offset": 2**31},
            {"op": "list", "scope": "individual", "area": "active", "query": "", "parent_id": None, "offset": 1.0},
            {"op": "read", "scope": "individual", "id": rec["id"], "offset": 0, "version": True},
            {"op": "read", "scope": "individual", "id": rec["id"], "offset": 0, "version": 0},
            {"op": "read", "scope": "individual", "id": rec["id"], "offset": 0, "version": 1, "extra": 1},
            {"op": "read", "scope": "individual", "id": "", "offset": 0, "version": 1},
            {"op": "read", "scope": "individual", "id": rec["id"], "offset": -1, "version": 1},
        ]
        for req in bad:
            with self.assertRaises(ValueError, msg=repr(req)) as cm:
                self.view.query(req)
            self.assertEqual(str(cm.exception), "Invalid request")

    def test_no_writes(self):
        rec = self.ind.create("Keep", "body")
        before = self.ind.read(rec["id"])
        lst(self.view); read(self.view, rec["id"]); self.view.query({"op": "scopes"})
        self.assertEqual(self.ind.read(rec["id"]), before)
        self.assertEqual(len(self.ind.versions(rec["id"])), 1)


if __name__ == "__main__":
    unittest.main()
