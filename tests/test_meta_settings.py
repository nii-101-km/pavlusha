import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from pavlusha.services.memory_store import Conflict as MemoryConflict, MemoryStore
from pavlusha_web.dialog_store import Conflict as DialogConflict
from pavlusha_web.meta_settings import MetaNotesView, MetaSettings, validated_chat_settings


def model():
    return SimpleNamespace(max_tokens=123, timeout=45, temperature=0.5, reasoning_effort="low")


def settings(**kw):
    base = {"max_tokens": 200, "timeout": 30, "temperature": 1.0, "reasoning_effort": "high", "agent_write": False}
    base.update(kw)
    return base


class MetaSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "profile"
        self.root.mkdir()

    def test_defaults_and_strict_can_write(self):
        with self.assertRaises(ValueError):
            MetaSettings(self.root, model(), can_write=1)
        ms = MetaSettings(self.root, model())
        out = ms.query({"op": "settings"})
        self.assertEqual(out, {"version": 0, "can_write": False, "settings": {
            "max_tokens": 123, "timeout": 45, "temperature": 0.5, "reasoning_effort": "low", "agent_write": False}})
        self.assertFalse((self.root / "settings.json").exists())  # no write on read

    def test_save_persist_version_and_conflict(self):
        ms = MetaSettings(self.root, model())
        out = ms.query({"op": "save_settings", "expected": 0, "settings": settings()})
        self.assertEqual(out["version"], 1)
        self.assertEqual(out["settings"], settings())
        mode = stat.S_IMODE((self.root / "settings.json").stat().st_mode)
        self.assertEqual(mode, 0o600)
        self.assertEqual([p.name for p in self.root.iterdir()], ["settings.json"])
        with self.assertRaises(DialogConflict):
            ms.query({"op": "save_settings", "expected": 0, "settings": settings(max_tokens=201)})
        out2 = MetaSettings(self.root, model()).query({"op": "settings"})
        self.assertEqual((out2["version"], out2["settings"]), (1, settings()))
        out3 = ms.query({"op": "save_settings", "expected": 1, "settings": settings(max_tokens=201)})
        self.assertEqual(out3["version"], 2)

    def test_agent_write_grant_and_clamp(self):
        ms = MetaSettings(self.root, model())
        with self.assertRaises(ValueError):
            ms.query({"op": "save_settings", "expected": 0, "settings": settings(agent_write=True)})
        granted = MetaSettings(self.root, model(), can_write=True)
        self.assertEqual(granted.query({"op": "save_settings", "expected": 0, "settings": settings(agent_write=True)})["settings"]["agent_write"], True)
        before = (self.root / "settings.json").read_bytes()
        clamped = ms.query({"op": "settings"})
        self.assertEqual(clamped["settings"]["agent_write"], False)
        self.assertEqual((self.root / "settings.json").read_bytes(), before)  # not corrupted
        self.assertEqual(granted.query({"op": "settings"})["settings"]["agent_write"], True)

    def test_validation_extra_keys_and_bool_numbers(self):
        ms = MetaSettings(self.root, model())
        bad = [settings(max_tokens=True), settings(max_tokens=0), settings(max_tokens=1048577),
               settings(timeout=0), settings(timeout=float("inf")), settings(timeout=True),
               settings(temperature=2.1), settings(temperature=False), settings(reasoning_effort="ultra"),
               settings(agent_write=1), {**settings(), "extra": 1}, {k: v for k, v in settings().items() if k != "timeout"}]
        for s in bad:
            with self.assertRaises(ValueError, msg=repr(s)):
                ms.query({"op": "save_settings", "expected": 0, "settings": s})
            with self.assertRaises(ValueError, msg=repr(s)):
                validated_chat_settings(s)
        for req in [{"op": "settings", "extra": 1}, {"op": "save_settings", "expected": 0, "settings": settings(), "x": 1},
                    {"op": "save_settings", "expected": True, "settings": settings()}, {"op": "nope"}, "x"]:
            with self.assertRaises(ValueError, msg=repr(req)):
                ms.query(req)
        self.assertFalse((self.root / "settings.json").exists())
        out = validated_chat_settings(settings(agent_write=True))  # no grant check here
        self.assertTrue(out["agent_write"])
        out["max_tokens"] = 999
        self.assertEqual(validated_chat_settings(settings())["max_tokens"], 200)

    def test_profile_isolation_and_symlink(self):
        other = Path(self.tmp.name) / "other"; other.mkdir()
        MetaSettings(self.root, model()).query({"op": "save_settings", "expected": 0, "settings": settings(max_tokens=111)})
        self.assertEqual(MetaSettings(other, model()).query({"op": "settings"})["version"], 0)
        target = Path(self.tmp.name) / "target.json"; target.write_text("{}")
        (self.root / "settings.json").unlink()
        os.symlink(target, self.root / "settings.json")
        with self.assertRaises(ValueError):
            MetaSettings(self.root, model()).query({"op": "settings"})


class MetaNotesTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.close)
        self.meta = self.store.scope("meta")
        self.view = MetaNotesView(self.store, allow_edit=True)

    def test_scopes_and_strict_allow_edit(self):
        with self.assertRaises(ValueError):
            MetaNotesView(self.store, allow_edit=1)
        self.assertEqual(self.view.query({"op": "scopes"}), {"scopes": ["meta"], "editable": ["meta"]})
        ro = MetaNotesView(self.store)
        self.assertEqual(ro.query({"op": "scopes"}), {"scopes": ["meta"]})
        with self.assertRaises(ValueError):
            ro.query({"op": "create", "scope": "meta", "request_id": uuid4().hex, "title": "T", "content": "x"})

    def test_create_duplicate_and_isolation(self):
        req = {"op": "create", "scope": "meta", "request_id": uuid4().hex, "title": "Note", "content": "body"}
        first = self.view.query(req)
        self.assertEqual((first["version"], first["archived"]), (1, False))
        self.assertEqual(self.view.query(dict(req)), first)
        self.assertEqual(len(self.meta.browse(area="all")), 1)
        with self.assertRaises(MemoryConflict):
            self.view.query({**req, "content": "changed"})
        for bad in [{**req, "scope": "individual"}, {**req, "request_id": "A" * 32}, {**req, "extra": 1},
                    {**req, "title": "  "}, {**req, "title": "x" * 257}, {**req, "content": "x" * 64001}]:
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.view.query(bad)
        self.assertEqual(self.store.scope("individual").browse(area="all"), [])
        self.assertEqual(self.store.scope("global").browse(area="all"), [])

    def test_read_list_and_edit_versioning(self):
        rec = self.meta.create("Orig", "body")
        listed = self.view.query({"op": "list", "scope": "meta", "area": "active", "query": "", "parent_id": None, "offset": 0})
        self.assertEqual(listed["items"], [{"id": rec["id"], "title": "Orig", "version": 1, "archived": False}])
        read = self.view.query({"op": "read", "scope": "meta", "id": rec["id"], "offset": 0, "version": 1})
        self.assertEqual(read["content"], "body")
        with self.assertRaises(ValueError):
            self.view.query({"op": "read", "scope": "individual", "id": rec["id"], "offset": 0, "version": 1})
        self.assertEqual(self.view.query({"op": "edit", "scope": "meta", "id": rec["id"], "expected": 1})["content"], "body")
        self.assertEqual(self.view.query({"op": "update", "scope": "meta", "id": rec["id"], "expected": 1, "title": "New", "content": "new"}), {"id": rec["id"], "version": 2, "archived": False})
        with self.assertRaises(MemoryConflict):
            self.view.query({"op": "update", "scope": "meta", "id": rec["id"], "expected": 1, "title": "X", "content": "y"})
        self.assertEqual(self.view.query({"op": "versions", "scope": "meta", "id": rec["id"], "expected": 2, "offset": 0})["items"][0]["version"], 2)
        self.assertEqual(self.view.query({"op": "revision", "scope": "meta", "id": rec["id"], "expected": 2, "version": 1, "offset": 0})["content"], "body")
        self.assertEqual(self.view.query({"op": "archive", "scope": "meta", "id": rec["id"], "expected": 2, "archived": True})["archived"], True)


if __name__ == "__main__":
    unittest.main()
