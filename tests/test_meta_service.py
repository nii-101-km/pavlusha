import tempfile
import threading
import unittest
from pathlib import Path
from uuid import uuid4

from pavcore import ModelConfig
from pavlusha.services.memory_store import MemoryStore
from pavlusha_web.__main__ import Launcher
from pavlusha_web.dialogs import Dialogs
from pavlusha_web.dialog_store import Conflict
from pavlusha_web.meta_service import MetaChats


class MetaServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = MemoryStore(root / "notes")
        self.addCleanup(self.store.close)
        self.app = Launcher(root / "ui")
        self.app.dialogs = Dialogs(self.app)
        self.model = ModelConfig.preset("glimmer-task")
        self.calls = []
        self.ready = threading.Event()
        self.release = threading.Event()

        def run(*args):
            self.calls.append(args[-2:])
            self.ready.set()
            self.release.wait(3)
            return "answer"

        self.run = run
        self.service = MetaChats(self.app, self.model, self.store, run)
        self.addCleanup(lambda: self.service.close())
        self.addCleanup(self.app.dialogs.close)
        self.addCleanup(self.release.set)
        self.key = self.service.query(dict(op="new", request_id=uuid4().hex))["id"]
        self.request = dict(op="send", id=self.key, text="hello", expected=0, request_id=uuid4().hex)

    def test_core_projection_excludes_other_notes_and_paths(self):
        self.store.scope("meta").publish("<b>mine</b>", 0)
        self.store.scope("project").publish("hidden", 0)
        self.store.scope("meta").create("private note")
        self.assertEqual(self.service.query(dict(op="cores")), {
            "global": dict(version=0, content="", truncated=False),
            "meta": dict(version=1, content="<b>mine</b>", truncated=False)})
        with self.assertRaises(ValueError):
            self.service.query(dict(op="cores", scope="project"))
        self.assertFalse(self.calls)

    def test_exactly_once_and_restart(self):
        self.service.query(self.request)
        self.assertTrue(self.ready.wait(3))
        with self.assertRaises(Conflict):
            self.service.query(self.request)
        self.release.set()
        self.app.dialogs.pool.submit(lambda: None).result(3)
        self.service.close()
        self.service = MetaChats(self.app, self.model, self.store, self.run)
        row = self.service.query(dict(op="get", id=self.key))
        self.assertEqual([m["text"] for m in row["messages"]], ["hello", "answer"])
        self.assertEqual(self.app.dialogs.query({"op":"list"})["items"], [])
        with self.assertRaises(Conflict):
            self.service.query(self.request)
        self.service.query(dict(self.request, text="next", expected=1, request_id=uuid4().hex))
        self.app.dialogs.pool.submit(lambda: None).result(3)
        self.assertEqual(self.calls, [("hello", False), ("next", True)])

    def test_denies_overrides_and_remote_endpoint(self):
        for extra in [dict(scope="individual"), dict(model="other"), dict(resume=True)]:
            with self.assertRaises(ValueError):
                self.service.query(dict(self.request, **extra))
        with self.assertRaises(ValueError):
            MetaChats(self.app, ModelConfig("chat-completions", "https://example.org/v1", "x"), self.store)
        self.assertEqual(self.calls, [])

    def test_settings_bound_on_creation_and_host_revocation(self):
        calls = []
        def run(closing, model, directory, store_id, root, write, text, resume):
            calls.append((model.max_tokens, write))
            return "answer"

        self.service.close()
        self.service = MetaChats(self.app, self.model, self.store, run, can_write=True)
        q = self.service.query
        defaults = q(dict(op="settings"))
        self.assertNotIn("url", defaults["settings"])
        q(dict(op="save_settings", expected=0, settings=dict(
            defaults["settings"], agent_write=True, max_tokens=123)))
        new = q(dict(op="new", request_id=uuid4().hex))["id"]
        for key in (self.key, new):
            q(dict(self.request, id=key, request_id=uuid4().hex))
            self.app.dialogs.pool.submit(lambda: None).result(3)
        self.assertEqual(calls, [(self.model.max_tokens, False), (123, True)])
        with self.assertRaises(ValueError):
            q(dict(op="notes", request=dict(op="create", scope="meta",
                request_id=uuid4().hex, title="x", content="y")))
        self.service.close()
        self.service = MetaChats(self.app, self.model, self.store, run, edit_notes=True)
        q = self.service.query
        self.assertFalse(q(dict(op="settings"))["settings"]["agent_write"])
        self.assertTrue(q(dict(op="get", id=new))["revoked"])
        with self.assertRaises(ValueError):
            q(dict(self.request, id=new, expected=1, request_id=uuid4().hex))
        self.assertEqual(len(calls), 2)
        result = q(dict(op="notes", request=dict(op="create", scope="meta",
            request_id=uuid4().hex, title="x", content="y")))
        self.assertEqual(result["version"], 1)

    def test_failure_no_replay_or_details(self):
        def fail(*args):
            raise RuntimeError("private diagnostic")

        self.service.runner = fail
        self.service.query(self.request)
        self.app.dialogs.pool.submit(lambda: None).result(3)
        row = self.service.query(dict(op="get", id=self.key))
        self.assertEqual(row["state"], "pending")
        self.assertNotIn("diagnostic", str(row))
        with self.assertRaises(Conflict):
            self.service.query(dict(self.request, expected=1, request_id=uuid4().hex))
