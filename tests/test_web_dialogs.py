import json
import tempfile
import threading
import unittest
from pathlib import Path
from uuid import uuid4

from pavlusha_web.__main__ import Launcher
from pavlusha_web.dialogs import Dialogs
from pavlusha_web.dialog_store import Conflict


class DialogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.work = root / "work"
        self.work.mkdir()
        self.config = root / "profile.json"
        self.config.write_text(json.dumps(dict(runtime={}, modules=[dict(factory="finish")])))
        self.app = Launcher(root / "state")
        self.request = dict(op="create", title="A", config=str(self.config), workdir=str(self.work),
                            modules=["finish"], task="first", request_id=uuid4().hex)
        self.calls = []
        self.ready = threading.Event()
        self.release = threading.Event()

        def run(*args):
            self.calls.append(args)
            self.ready.set()
            if not self.release.wait(5):
                raise TimeoutError
            return ("done", "result") if args[-1] else ("question", "confirm?")

        self.service = Dialogs(self.app, run)
        self.addCleanup(self.service.close)
        self.addCleanup(self.release.set)
        self.query = self.service.query
        self.key = self.query(self.request)["id"]
        self.send = dict(op="send", id=self.key, expected=0, request_id=uuid4().hex)

    def test_permission_preview_bound_to_original_profile(self):
        from unittest.mock import patch
        preview = dict(op="permissions", id=self.key)
        with patch("pavlusha_web.permission_view.preview_permissions") as probe:
            probe.return_value = {"available": True, "tools": []}
            self.assertTrue(self.query(preview)["available"])
            probe.assert_called_once_with(self.config.read_bytes(), ["finish"])
            self.config.write_text("{}")
            self.assertEqual(self.query(preview), {"available": False, "tools": []})
            probe.assert_called_once()
            with self.assertRaises(ValueError):
                self.query(dict(preview, modules=["shell"]))
        self.assertFalse(self.calls)

    def test_create_and_stale_draft(self):
        self.assertEqual(self.query(self.request)["id"], self.key)
        self.assertEqual(self.query(dict(op="get", id=self.key))["draft"], "first")
        with self.assertRaises(ValueError):
            self.query(dict(self.request, task="different"))
        edit = dict(op="draft", id=self.key, text="updated", expected=0)
        self.query(edit)
        with self.assertRaises(Conflict):
            self.query(edit)
        with self.assertRaises(Conflict):
            self.query(self.send)
        self.assertEqual(self.calls, [])

    def test_question_and_double_submit(self):
        self.assertTrue(self.query(self.send)["started"])
        self.assertTrue(self.ready.wait(3))
        self.assertFalse(self.query(self.send)["started"])
        self.query(dict(op="draft", id=self.key, expected=1, text="yes"))
        self.release.set()
        self.service.pool.submit(lambda: None).result(timeout=3)
        row = self.query(dict(op="get", id=self.key))
        self.assertEqual((row["state"], row["draft"]), ("question", "yes"))
        self.query(dict(self.send, request_id=uuid4().hex, expected=2))
        self.service.pool.submit(lambda: None).result(timeout=3)
        self.assertEqual(self.calls[0][2], self.calls[1][2])
        self.assertEqual(self.calls[1][3:], ("first", "yes", True))
        self.assertFalse(self.query(self.send)["started"])
        self.assertEqual(len(self.calls), 2)
        row = self.query(dict(op="get", id=self.key))
        self.assertEqual([x["text"] for x in row["messages"]], ["first", "confirm?", "yes", "result"])

    def test_unknown_run_not_repeated(self):
        self.service.store.begin(self.key, self.send["request_id"], 0)
        self.assertEqual(self.query(dict(op="get", id=self.key))["state"], "pending")
        self.assertFalse(self.query(self.send)["started"])
        self.assertFalse(self.calls)

    def test_reject_profile_drift_and_workspace_overlap(self):
        with self.assertRaises(ValueError):
            self.query(dict(self.request, workdir=str(self.app.sessions), request_id=uuid4().hex))
        self.config.write_text('{"runtime":{},"modules":[]}')
        with self.assertRaises(ValueError):
            self.query(self.send)
        self.assertFalse(self.calls)

    def test_shutdown_does_not_start_queued_work(self):
        self.query(self.send)
        self.assertTrue(self.ready.wait(3))
        other = self.query(dict(self.request, title="B", request_id=uuid4().hex))["id"]
        self.query(dict(self.send, id=other, request_id=uuid4().hex))
        self.assertEqual(self.query(dict(op="get", id=other))["state"], "queued")
        shutdown = threading.Thread(target=self.service.close)
        shutdown.start()
        self.assertTrue(self.service.closing.wait(3))
        self.release.set()
        shutdown.join(3)
        self.assertFalse(shutdown.is_alive())
        self.assertEqual(len(self.calls), 1)
        restarted = Dialogs(self.app)
        self.addCleanup(restarted.close)
        row = restarted.query(dict(op="get", id=other))
        self.assertEqual(row["state"], "error")
        self.assertEqual(row["messages"][0]["text"], "first")

    def test_archive_roundtrip_and_stale_tab(self):
        read = dict(op="get", id=self.key)
        old = self.query(read)
        rename = dict(op="rename", id=self.key, title="  Новое имя  ", expected=0)
        self.assertEqual(self.query(rename)["meta_version"], 1)
        with self.assertRaises(Conflict):
            self.query(rename)
        archive = dict(op="archive", id=self.key, archived=True, expected=1)
        self.query(archive)
        self.assertEqual(self.query(dict(op="list"))["items"], [])
        archived = self.query(dict(op="list", archived=True))["items"]
        self.assertEqual([x["title"] for x in archived], ["Новое имя"])
        self.assertFalse(self.query(read)["can_send"])
        edit = dict(op="draft", id=self.key, text="stale", expected=old["draft_version"])
        for request in (edit, self.send, dict(rename, expected=2)):
            with self.assertRaises(ValueError):
                self.query(request)
        self.query(dict(archive, archived=False, expected=2))
        for request in (edit, self.send, archive):
            with self.assertRaises(Conflict):
                self.query(request)
        restored = self.query(read)
        self.assertTrue(restored["can_send"])
        self.assertEqual(restored["draft"], old["draft"])
        self.assertEqual(restored["draft_version"], old["draft_version"] + 2)
        self.assertEqual(self.calls, [])

    def test_archive_active_run_and_question_refused(self):
        self.query(self.send)
        self.assertTrue(self.ready.wait(3))
        archive = dict(op="archive", id=self.key, archived=True, expected=0)
        with self.assertRaises(ValueError):
            self.query(archive)
        self.release.set()
        self.service.pool.submit(lambda: None).result(timeout=3)
        with self.assertRaises(ValueError):
            self.query(archive)
        self.assertEqual(self.query(dict(op="get", id=self.key))["state"], "question")

    def test_archive_request_validation(self):
        for command in (dict(op="list", archived=1), dict(op="list", extra=True),
                        dict(op="rename", id=self.key, expected=0, title="bad\x85title"),
                        dict(op="archive", id=self.key, archived="false", expected=0),
                        dict(op="archive", id=self.key, archived=True, expected=False),
                        dict(op="archive", id=self.key, archived=True, expected=0, delete=True)):
            with self.subTest(op=command["op"]), self.assertRaises(ValueError):
                self.query(command)
        self.assertFalse(self.query(dict(op="get", id=self.key))["archived"])
