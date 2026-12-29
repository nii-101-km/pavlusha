import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from pavcore import ModelConfig
from pavlusha.services.memory_store import MemoryStore
from pavlusha_web.__main__ import Launcher
from pavlusha_web.dialog_cores import DialogCores, dialog_scope
from pavlusha_web.dialog_store import Conflict
from pavlusha_web.dialogs import Dialogs
from pavlusha_web.meta_service import MetaChats
from pavlusha_web.sleep_service import DialogSleep, LocalSleepModel


class WebSleepTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = MemoryStore(root / "db")
        self.addCleanup(self.store.close)
        self.app = Launcher(root / "state")
        self.app.dialog_cores = DialogCores(self.store)
        self.app.dialogs = self.dialogs = Dialogs(self.app, lambda *args, **kw: ("done", "ok"))
        self.addCleanup(self.dialogs.close)
        self.q = self.dialogs.query
        self.model = ModelConfig.preset("glimmer-task")
        work = root / "work"
        work.mkdir()
        profile = root / "profile.json"
        profile.write_text(json.dumps(dict(runtime=self.model.to_dict(), modules=[dict(factory="finish")])))
        self.key = self.q(dict(op="create", title="A", config=str(profile), workdir=str(work),
                               task="cancelled text", modules=["finish"], request_id=uuid4().hex))["id"]
        db = self.dialogs.store
        run, _ = db.begin(self.key, uuid4().hex, 0)
        db.finish(self.key, run, "", "stopped")
        run, _ = db.begin(self.key, uuid4().hex, 1, text="remember")
        db.add_clarification(self.key, run, "important")
        db.finish(self.key, run, "confirmed", "done")
        self.scope = self.store.scope(dialog_scope(self.key))
        self.start = dict(op="sleep", action="run", id=self.key, request_id=uuid4().hex)
        self.called = threading.Event()
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.calls = []
        self.dialogs.sleep = DialogSleep(self.dialogs, self.store, self)

    def worker_completion(self, messages, *, should_cancel, **kw):
        self.calls.append(json.dumps(messages))
        self.called.set()
        for _ in range(500):
            if self.release.wait(.01) or should_cancel():
                break
        return SimpleNamespace(content='{"core":"saved"}', tool_calls=None, finish_reason="stop")

    def drain(self):
        self.dialogs.pool.submit(lambda: None).result(timeout=3)
        return self.q(dict(op="sleep", action="status", id=self.key))

    def test_completed_turn_and_request_identity(self):
        self.q(self.start)
        self.assertTrue(self.called.wait(2))
        self.q(self.start)
        with self.assertRaises(Conflict):
            self.q(dict(self.start, request_id=uuid4().hex))
        self.release.set()
        status = self.drain()
        self.assertEqual(status["state"], "published")
        self.assertNotIn("cancelled text", self.calls[0])
        self.assertIn("important", self.calls[0])
        self.assertNotIn("important", json.dumps(status))
        self.assertEqual(self.q(self.start), status)
        self.q(dict(self.start, request_id=uuid4().hex))
        self.assertEqual(self.drain()["state"], "idle")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.scope.core()["version"], 1)

    def test_stale_stop_archive_and_cancel_before_commit(self):
        self.q(self.start)
        self.assertTrue(self.called.wait(2))
        stale = self.q(dict(self.start, action="stop", request_id=uuid4().hex))
        self.assertEqual(stale["state"], "running")
        with self.assertRaises(Conflict):
            self.q(dict(op="archive", id=self.key, expected=0, archived=True))
        self.q(dict(self.start, action="stop"))
        self.assertEqual(self.drain()["state"], "stopped")
        self.assertEqual(self.scope.core()["version"], 0)
        self.release.set()
        self.q(dict(self.start, request_id=uuid4().hex))
        self.assertEqual(self.drain()["state"], "published")

    def test_foreground_interrupts(self):
        self.q(self.start)
        self.assertTrue(self.called.wait(2))
        version = self.q(dict(op="draft", id=self.key, expected=2, text="next"))["draft_version"]
        self.q(dict(op="send", id=self.key, expected=version, request_id=uuid4().hex))
        status = self.drain()
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["events"][0]["state"], "stopped")
        self.assertEqual(self.scope.core()["version"], 0)

    def test_partial_turn_resumes_at_offset(self):
        db = self.dialogs.store
        run, _ = db.begin(self.key, uuid4().hex, 2, text="x" * 6500)
        db.finish(self.key, run, "final reply", "done")
        self.release.set()
        self.q(self.start)
        self.assertTrue(self.drain()["more"])
        cursor = self.scope.history_cursor("web-dialog:" + self.key)
        self.assertGreater(cursor.offset, 0)
        self.q(dict(self.start, request_id=uuid4().hex))
        self.assertFalse(self.drain()["more"])
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("final reply", self.calls[0])
        self.assertIn("final reply", self.calls[1])

    def test_meta_interrupts(self):
        self.app.meta = MetaChats(self.app, self.model, self.store, runner=lambda *args: "ok")
        self.addCleanup(self.app.meta.close)
        key = self.app.meta.query(dict(op="new", request_id=uuid4().hex))["id"]
        self.q(self.start)
        self.assertTrue(self.called.wait(2))
        self.app.meta.query(dict(op="send", id=key, text="hello", expected=0, request_id=uuid4().hex))
        self.assertEqual(self.drain()["state"], "stopped")

    def test_reject_remote_injection_and_archived(self):
        with self.assertRaises(ValueError):
            LocalSleepModel(replace(self.model, url="https://example.org/v1"))
        with self.assertRaises(ValueError):
            self.q(dict(self.start, scope="global"))
        self.q(dict(op="archive", id=self.key, expected=0, archived=True))
        with self.assertRaises(ValueError):
            self.q(self.start)
        self.assertFalse(self.calls)

    def auto_status(self, action="status"):
        return self.q(dict(op="sleep", action=action, id=self.key))

    def submit_turn(self, text="next"):
        row = self.q(dict(op="get", id=self.key))
        version = self.q(dict(op="draft", id=self.key, expected=row["draft_version"], text=text))
        self.q(dict(op="send", id=self.key, expected=version["draft_version"], request_id=uuid4().hex))
        return self.drain()

    def test_auto_opt_in_and_pause_manual_override(self):
        self.assertIsNone(self.auto_status()["auto"])
        with self.assertRaises(ValueError):
            self.auto_status("resume_auto")
        self.dialogs.sleep.enable_auto(.05)
        self.assertFalse(self.auto_status()["auto"]["queued"])
        self.auto_status("pause_auto")
        self.assertTrue(self.submit_turn()["auto"]["queued"])
        self.assertFalse(self.called.wait(.12))
        self.release.set()
        self.q(self.start)
        result = self.drain()
        self.assertEqual(result["state"], "published")
        self.assertFalse(result["auto"]["queued"])
        self.assertTrue(result["auto"]["paused"])

    def test_auto_pause_running_and_resume(self):
        self.dialogs.sleep.enable_auto(.06)
        self.submit_turn()
        self.assertTrue(self.called.wait(2))
        self.assertTrue(self.auto_status()["auto"]["active"])
        self.auto_status("pause_auto")
        result = self.drain()
        self.assertEqual(result["state"], "stopped")
        self.assertTrue(result["auto"]["queued"])
        self.assertEqual(self.scope.core()["version"], 0)
        self.called.clear()
        self.release.set()
        self.auto_status("resume_auto")
        self.assertTrue(self.called.wait(2))
        self.assertEqual(self.drain()["state"], "published")
        self.assertFalse(self.auto_status()["auto"]["queued"])

    def test_auto_stop_no_retry_or_archive(self):
        self.dialogs.sleep.enable_auto(.06)
        self.submit_turn()
        self.assertTrue(self.called.wait(2))
        rid = self.auto_status()["request_id"]
        self.q(dict(self.start, action="stop", request_id=rid))
        result = self.drain()
        self.assertFalse(result["auto"]["queued"])
        self.assertEqual(result["state"], "stopped")
        self.auto_status("pause_auto")
        self.assertTrue(self.submit_turn()["auto"]["queued"])
        self.q(dict(op="archive", id=self.key, expected=0, archived=True))
        self.assertFalse(self.dialogs.sleep.auto.queued(self.key))

    def test_auto_multiple_pages(self):
        self.dialogs.sleep.enable_auto(.08)
        self.submit_turn("x" * 6500)
        self.assertTrue(self.called.wait(2))
        self.release.set()
        status = self.drain()
        self.assertTrue(status["more"])
        self.assertTrue(status["auto"]["queued"])
        self.called.clear()
        self.assertTrue(self.called.wait(2))
        status = self.drain()
        self.assertFalse(status["more"])
        self.assertFalse(status["auto"]["queued"])
        self.assertEqual(len(self.calls), 2)

    def test_auto_shutdown_interrupts_and_joins(self):
        self.dialogs.sleep.enable_auto(.05)
        self.submit_turn()
        self.assertTrue(self.called.wait(2))
        self.dialogs.close()
        self.assertFalse(self.dialogs.sleep.auto._thread.is_alive())
        self.assertEqual(self.scope.core()["version"], 0)
