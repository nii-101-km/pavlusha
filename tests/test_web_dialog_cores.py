import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

from pavlusha.assembly_config import load_assembly
from pavlusha.services.memory_store import Conflict, MemoryStore
from pavlusha_web.__main__ import Launcher
from pavlusha_web.dialog_cores import DialogCores, bind_worker
from pavlusha_web.dialogs import Dialogs


class WebDialogCores(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.db = self.root / "db"
        self.store = MemoryStore(self.db)
        self.addCleanup(self.store.close)
        self.app = Launcher(self.root / "state")
        self.app.dialog_cores = DialogCores(self.store, allow_edit=True)
        self.dialogs = Dialogs(self.app)
        self.addCleanup(self.dialogs.close)
        self.q = self.dialogs.query
        self.profile = self.root / "profile.json"
        self.config = dict(runtime=dict(url="http://127.0.0.1:8080/v1", backend="llama-cpp", model="example"),
                           modules=[dict(factory="finish")])
        self.profile.write_text(json.dumps(self.config))

    def create(self, **kw):
        return self.q(dict(op="create", title="A", config=str(self.profile), workdir=str(self.work),
                           modules=["finish"], task="first", request_id=uuid4().hex) | kw)["id"]

    def test_isolation_and_archive(self):
        a, b = self.create(), self.create()
        row = self.q(dict(op="get", id=a))
        self.assertEqual(row["core_access"], "enabled")
        self.assertNotIn(self.store.store_id, json.dumps(row))
        save = dict(op="save_core", id=a, content="one", expected=0)
        self.q(save)
        with self.assertRaises(Conflict):
            self.q(save)
        version = self.q(dict(op="rename", id=a, title="new", expected=row["meta_version"]))
        self.q(dict(op="archive", id=a, archived=True, expected=version["meta_version"]))
        self.assertEqual(self.q(dict(op="cores", id=a))["individual"]["content"], "one")
        self.assertEqual(self.q(dict(op="cores", id=b))["individual"]["version"], 0)
        with self.assertRaises(ValueError):
            self.q(save | dict(expected=1))

    def test_unavailable_store_and_old_chats(self):
        key = self.create()
        self.app.dialog_cores = None
        old = self.create()
        other = MemoryStore(self.root / "other")
        self.addCleanup(other.close)
        for grant in (None, DialogCores(other)):
            self.app.dialog_cores = grant
            row = self.q(dict(op="get", id=key))
            self.assertEqual(row["core_access"], "unavailable")
            self.assertFalse(row["can_send"])
            with self.assertRaises(ValueError):
                self.q(dict(op="send", id=key, expected=0, request_id=uuid4().hex))
            with self.assertRaises(ValueError):
                self.q(dict(op="cores", id=key))
        self.assertNotIn("core_access", self.q(dict(op="get", id=old)))
        with self.assertRaises(ValueError):
            self.q(dict(op="cores", id=old))

    def test_reject_injection_overlap_and_remote(self):
        with self.assertRaises(ValueError):
            self.create(core_store_id=self.store.store_id)
        with self.assertRaises(ValueError):
            self.create(workdir=str(self.db))
        self.config["runtime"]["url"] = "https://example.org/v1"
        self.profile.write_text(json.dumps(self.config))
        with self.assertRaises(ValueError):
            self.create()

    def test_notes_use_current_binding_and_archive_permissions(self):
        a, b = self.create(), self.create()
        note = self.store.scope("chat:" + a).create("first", "text")
        save = dict(op="update", scope="individual", id=note["id"], expected=1,
                    title="first", content="updated")

        def notes(key, request):
            return self.q(dict(op="notes", id=key, request=request))

        self.assertEqual(self.q(dict(op="get", id=a))["notes_access"], "unavailable")
        with self.assertRaises(ValueError):
            notes(a, dict(op="scopes"))
        self.app.dialog_cores = DialogCores(self.store, allow_notes=True, allow_note_edit=True)
        row = self.q(dict(op="get", id=a))
        self.assertEqual(row["notes_access"], "enabled")
        with self.assertRaises(ValueError):
            notes(b, save)
        self.assertEqual(notes(a, save)["version"], 2)
        with self.assertRaises(Conflict):
            notes(a, save)
        self.q(dict(op="archive", id=a, archived=True, expected=row["meta_version"]))
        self.assertNotIn("editable", notes(a, dict(op="scopes")))
        with self.assertRaises(ValueError):
            notes(a, save | dict(expected=2))
        self.assertEqual(self.store.scope("chat:" + a).read(note["id"])["version"], 2)

    def test_worker_binding_with_and_without_note_tools(self):
        key = self.create()
        for notes in (False, True):
            if notes:
                self.config["modules"].append(dict(factory="memory", settings=dict(
                    directory=str(self.db), individual_scope="shared", include_cores=True)))
                self.profile.write_text(json.dumps(self.config))
            model, options, plan, _, _ = load_assembly(self.profile, self.work)
            with ExitStack() as stack:
                def bind(identity):
                    return bind_worker(stack, (self.db, identity, key), model, plan,
                                       self.work, self.root / "session", options)
                with self.assertRaises(ValueError):
                    bind("wrong")
                bound = bind(self.store.store_id)
                self.assertEqual(options["dialog_prefix"].session_identity()["scope"], "chat:" + key)
                self.assertEqual("memory_settings" in bound.options, notes)
                if notes:
                    settings = bound.options["memory_settings"]
                    self.assertFalse(settings["include_cores"])
                    self.assertEqual(settings["individual_scope"], "chat:" + key)
                    self.assertEqual(plan.options["memory_settings"]["individual_scope"], "shared")
