import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from pavcore import ModelModule
from pavcore.types import AgentError, ProviderTurn
from pavlusha.assembly import assemble
from pavlusha.modules.meta_lookup import MetaLookup
from pavlusha.modules.meta_notes import MetaNotes
from pavlusha.services.memory_store import MemoryStore
from pavlusha.services.note_editor import NoteEditor

SCOPE = "chat:" + "a" * 32
OTHER = "chat:" + "b" * 32
READ_KEYS = {"id","title","version","archived","deleted","parent_id","links","sources","content","characters"}
LIST_KEYS = {"id", "parent_id", "title", "version", "archived"}


class MetaLookupTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.close)
        self.editor = NoteEditor(self.store, SCOPE)
        self.scope = self.store.scope(SCOPE)
        self.lookup = MetaLookup(self.editor)
    def tool(self, name):
        return next(t for t in self.lookup.tools if t.name == name)
    def call(self, name, args):
        return self.tool(name).invoke(args, None).result
    def create(self, title, **kw):
        return self.editor.invoke("memory_create", {"title": title, **kw})
    def test_shape(self):
        self.assertEqual(self.lookup.name, "meta_lookup")
        self.assertEqual([t.name for t in self.lookup.tools], ["memory_list","memory_search","memory_read"])
        for t in self.lookup.tools:
            self.assertFalse(t.programmatic); self.assertFalse(t.accepts_tool_calls)
            self.assertIs(t.arguments["additionalProperties"], False)
            for f in ("scope", "path", "db", "database", "global", "delete", "publish", "sleep", "history", "sql"):
                self.assertNotIn(f, t.arguments["properties"])
            self.assertIn("offset", t.arguments["properties"])
        self.assertEqual(self.tool("memory_list").arguments["required"], [])
        self.assertEqual(self.tool("memory_search").arguments["required"], ["query"])
        self.assertEqual(self.tool("memory_read").arguments["required"], ["id"])
        self.assertEqual(self.tool("memory_read").arguments["properties"]["version"]["minimum"], 1)
        with self.assertRaises(TypeError): MetaLookup(object())
    def test_list_and_pagination(self):
        a=self.create("Alpha"); b=self.create("Beta"); c=self.create("Child", parent_id=a["id"])
        self.assertEqual({e["id"] for e in self.call("memory_list", {})["entries"]}, {a["id"], b["id"]})
        self.assertEqual([e["id"] for e in self.call("memory_list", {"parent_id": a["id"]})["entries"]], [c["id"]])
        self.assertEqual(self.call("memory_list", {"parent_id": None}), self.call("memory_list", {}))
        page=self.call("memory_list", {"limit":1,"offset":1})
        self.assertEqual(len(page["entries"]),1); self.assertTrue(all(set(e)==LIST_KEYS for e in page["entries"]))
        self.assertEqual(self.call("memory_list", {"limit":1,"offset":99}), {"entries": []})
        for bad in [{"limit":0},{"limit":51},{"limit":True},{"limit":1.0},{"limit":"1"},{"offset":-1},{"offset":True},{"offset":2**31},{"area":"bogus"},{"area":1},{"parent_id":123},{"parent_id":""},{"scope":"global"},{"extra":1}]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError): self.editor.inspect("memory_list", bad)
                self.assertEqual(self.call("memory_list", bad), {"error":"invalid_lookup"})
    def test_search_literal_and_archived_descendants(self):
        parent=self.create("Parent 100%", content="needle %_ literal")
        child=self.create("Child", content="needle child", parent_id=parent["id"])
        other=self.create("Other", content="100 percent")
        self.assertEqual({e["id"] for e in self.call("memory_search", {"query":"%"})["entries"]}, {parent["id"]})
        self.assertEqual({e["id"] for e in self.call("memory_search", {"query":"%_"})["entries"]}, {parent["id"]})
        self.assertEqual({e["id"] for e in self.call("memory_search", {"query":"NEEDLE"})["entries"]}, {parent["id"], child["id"]})
        self.assertEqual(self.call("memory_search", {"query":"100%"})["entries"][0]["id"], parent["id"])
        self.editor.invoke("memory_archive", {"id": parent["id"], "expected":1})
        self.assertEqual({e["id"] for e in self.call("memory_list", {})["entries"]}, {other["id"]})
        self.assertEqual({e["id"] for e in self.call("memory_list", {"area":"archive"})["entries"]}, {parent["id"]})
        self.assertEqual({e["id"] for e in self.call("memory_list", {"area":"archive", "parent_id": parent["id"]})["entries"]}, {child["id"]})
        self.assertEqual({e["id"] for e in self.call("memory_search", {"query":"needle","area":"active"})["entries"]}, set())
        self.assertEqual({e["id"] for e in self.call("memory_search", {"query":"needle"})["entries"]}, {parent["id"], child["id"]})
        for bad in [{"query":""},{"query":"  "},{"query":123},{"query":"x","limit":0},{"query":"x","scope":"global"},{}]:
            with self.subTest(bad=bad), self.assertRaises(ValueError): self.editor.inspect("memory_search", bad)
    def test_read_fields_truncation_and_history(self):
        note=self.create("Long", content="x"*9000, sources=["turn:1"])
        r=self.call("memory_read", {"id": note["id"]})
        self.assertEqual(set(r), READ_KEYS); self.assertEqual((len(r["content"]), r["characters"]), (8000, 9000))
        self.assertEqual((r["deleted"], r["archived"], r["parent_id"], r["sources"]), (False, False, None, ["turn:1"]))
        self.editor.invoke("memory_update", {"id": note["id"], "expected":1, "title":"Long2", "content":"new"})
        self.assertEqual(self.call("memory_read", {"id": note["id"], "version":1})["title"], "Long")
        self.assertEqual(self.call("memory_read", {"id": note["id"]})["title"], "Long2")
        for bad in [{"id": note["id"], "version":0},{"id": note["id"], "version":True},{"id": note["id"], "version":1.0},{"id": note["id"], "version":99},{"id": note["id"], "version":2**31},{"id":"nope"},{"id":123},{"id": note["id"], "offset":-1},{"id": note["id"], "scope":"global"}]:
            with self.subTest(bad=bad), self.assertRaises(ValueError): self.editor.inspect("memory_read", bad)
    def test_read_before_and_after_revert(self):
        note=self.create("A", content="one")
        self.editor.invoke("memory_update", {"id": note["id"], "expected":1, "title":"B", "content":"two"})
        self.assertEqual(self.call("memory_read", {"id": note["id"]})["title"], "B")
        self.editor.invoke("memory_revert", {"id": note["id"], "expected":2, "version":1})
        cur=self.call("memory_read", {"id": note["id"]})
        self.assertEqual((cur["title"], cur["version"], cur["content"]), ("A", 3, "one"))
        self.assertEqual(self.call("memory_read", {"id": note["id"], "version":2})["title"], "B")
    def test_deleted_only_non_deleted(self):
        note=self.create("Gone", content="v1")
        self.scope.delete(note["id"], 1)
        with self.assertRaises(ValueError): self.editor.inspect("memory_read", {"id": note["id"]})
        with self.assertRaises(ValueError): self.editor.inspect("memory_read", {"id": note["id"], "version":2})
        self.assertEqual(self.call("memory_read", {"id": note["id"], "version":1})["content"], "v1")
        self.assertEqual(self.call("memory_list", {"area":"all"}), {"entries": []})
    def test_isolation_known_foreign_ids(self):
        mine=self.create("Mine", content="secret-mine")
        foreign=self.store.scope(OTHER).create("Foreign", content="secret-foreign")
        glob=self.store.scope("global").create("Global", content="secret-global")
        for fid in (foreign["id"], glob["id"]):
            with self.assertRaises(ValueError): self.editor.inspect("memory_read", {"id": fid})
            self.assertEqual(self.call("memory_read", {"id": fid}), {"error":"invalid_lookup"})
        self.assertEqual(self.call("memory_list", {"parent_id": foreign["id"]}), {"entries": []})
        self.assertEqual({e["id"] for e in self.call("memory_search", {"query":"secret"})["entries"]}, {mine["id"]})
        self.assertEqual({e["id"] for e in self.call("memory_list", {"area":"all"})["entries"]}, {mine["id"]})
    def test_no_side_effects_and_unknown(self):
        note=self.create("Stable", content="one")
        before=self.scope.read(note["id"])
        self.editor.inspect("memory_read", {"id": note["id"]}); self.editor.inspect("memory_list", {}); self.editor.inspect("memory_search", {"query":"Stable"})
        with self.assertRaises(ValueError): self.editor.inspect("memory_delete", {"id": note["id"]})
        with self.assertRaises(ValueError): self.editor.inspect("memory_read", "nope")
        with self.assertRaises(ValueError): self.editor.inspect(123, {})
        self.assertEqual(self.scope.read(note["id"]), before)
        self.assertEqual(len(self.scope.versions(note["id"])), 1)
    def test_storage_failure_propagates(self):
        note=self.create("X")
        self.store.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            self.editor.inspect("memory_read", {"id": note["id"]})

    def test_long_read_pins_version(self):
        text = "АБВГ" * 8000
        key = self.create("Long", content=text)["id"]
        first = self.call("memory_read", {"id": key, "offset": 0})
        self.editor.invoke("memory_update", dict(id=key, expected=1, content="new"))
        remaining = [self.call("memory_read", dict(id=key, version=first["version"], offset=i))["content"]
                     for i in range(8000, first["characters"], 8000)]
        self.assertEqual(first["content"] + "".join(remaining), text)
        self.assertEqual(self.call("memory_read", {"id": key})["content"], "new")
        for bad in (8000, True, 2**31, 1.5):
            self.assertEqual(self.call("memory_read", dict(id=key, offset=bad)), {"error": "invalid_lookup"})

    def test_agent_rechecks_conflict_and_reads_history(self):
        key = self.create("Example", content="old")["id"]
        self.scope.update(key, 1, content="new")
        steps = iter([
            dict(action="memory_update", id=key, content="stale", expected=1),
            dict(action="memory_read", id=key),
            dict(action="memory_read", id=key, version=1),
            dict(action="memory_update", id=key, content="merged", expected=2),
            dict(action="finish", summary="done"),
        ])

        class Provider:
            def worker_completion(self, messages, **options):
                return ProviderTurn(json.dumps(next(steps)), "", "stop")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            def build(reader, writer, resume=False):
                return assemble(ModelModule(Provider()), work, root / "session", "edit",
                                project=False, shell=False, resume=resume,
                                extensions=lambda **kw: [MetaLookup(reader), MetaNotes(writer)],
                                tool_allowlist=["memory_read", "memory_update", "finish"])

            with build(self.editor, self.editor) as agent:
                self.assertEqual(agent.chat("edit"), "done")
                results = [t["result"]["value"] for t in agent.session.read_history() if t["action"]]
                self.assertEqual(results[0]["error"], "version_conflict")
                self.assertEqual([r["content"] for r in results[1:3]], ["new", "old"])
            with build(self.editor, self.editor, True) as agent:
                self.assertEqual(agent.modules["journal"].finished, "done")
            other = NoteEditor(self.store, OTHER)
            with self.assertRaisesRegex(ValueError, "same memory"):
                build(other, self.editor)
            with self.assertRaisesRegex(AgentError, "mismatch"):
                build(other, other, True)
            self.assertEqual(self.scope.read(key)["content"], "merged")
            self.assertEqual(self.scope.read(key)["version"], 3)
