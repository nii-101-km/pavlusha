import json, tempfile, threading, unittest
from pathlib import Path
from uuid import uuid4
from pavlusha_web.dialogs import Dialogs



class FakeLauncher:
    def __init__(self, root):
        self.data_dir = root / "state"; self.data_dir.mkdir(parents=True, exist_ok=True)
        self.sessions = self.data_dir / "sessions"; self.sessions.mkdir(exist_ok=True)
    def validate(self, data, require_task=False):
        return {k: data[k] for k in ("config", "workdir", "modules") if k in data} | {"task": data.get("task", "")}
    def prepare_config(self, settings, dest):
        dest.mkdir(parents=True, exist_ok=True); return Path(settings["config"])

class StopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name); self.work = root / "work"; self.work.mkdir()
        self.config = root / "profile.json"; self.config.write_text(json.dumps({"runtime": {}, "modules": [{"factory": "finish"}]}))
        self.app = FakeLauncher(root)
        self.calls = []; self.ready = threading.Event(); self.release = threading.Event()
        self.mode = "done"  # done | cancelled | pending | question
        def run(*args):
            self.calls.append(args); self.ready.set()
            if not self.release.wait(5): raise TimeoutError
            if self.mode == "cancelled":
                event = next(iter(self.service._cancel_events.values()))
                if not event.is_set():
                    raise AssertionError("Cancellation not signalled")
                return "stopped", ""
            if self.mode == "pending": return ("pending", "")
            if self.mode == "question": return ("question", "q?")
            return ("done", "result")
        self.service = Dialogs(self.app, run)
        self.addCleanup(self.service.close); self.addCleanup(self.release.set)
        self.q = self.service.query
        self.req = dict(op="create", title="A", config=str(self.config), workdir=str(self.work), modules=["finish"], task="first", request_id=uuid4().hex)
        self.key = self.q(self.req)["id"]
        self.send = dict(op="send", id=self.key, expected=0, request_id=uuid4().hex)
    def drain(self):
        self.service.pool.submit(lambda: None).result(timeout=3)
    def make_dialog(self, title="B"):
        return self.q(dict(self.req, title=title, request_id=uuid4().hex))["id"]
    def test_cancel_queued_while_other_running(self):
        self.q(self.send); self.assertTrue(self.ready.wait(3))
        other = self.make_dialog()
        r2 = self.q(dict(self.send, id=other, request_id=uuid4().hex))
        self.assertEqual(self.q(dict(op="get", id=other))["state"], "queued")
        self.assertEqual(self.q(dict(op="stop", id=other, run_id=r2["run_id"], expected_state="queued")), {"state": "cancelled"})
        # idempotent repeat
        self.assertEqual(self.q(dict(op="stop", id=other, run_id=r2["run_id"], expected_state="queued")), {"state": "cancelled"})
        self.release.set(); self.drain()
        self.assertEqual(len(self.calls), 1)  # queued never launched
        row = self.q(dict(op="get", id=other)); self.assertEqual((row["state"], row["can_send"]), ("cancelled", True))
        self.assertEqual([m["text"] for m in row["messages"]], ["first"])
        # new independent send after cancelled
        self.q(dict(op="draft", id=other, expected=1, text="again"))
        self.assertTrue(self.q(dict(op="send", id=other, expected=2, request_id=uuid4().hex))["started"])
        self.drain(); self.assertEqual(self.q(dict(op="get", id=other))["state"], "done")
    def test_stale_run_and_expected_state(self):
        self.q(self.send); self.assertTrue(self.ready.wait(3))
        run = self.q(dict(op="get", id=self.key))["run_id"]
        with self.assertRaises(ValueError): self.q(dict(op="stop", id=self.key, run_id=uuid4().hex, expected_state="running"))
        with self.assertRaises(ValueError): self.q(dict(op="stop", id=self.key, run_id=run, expected_state="queued"))  # stale queue transition
        with self.assertRaises(ValueError): self.q(dict(op="stop", id=self.key, run_id=run, expected_state="stopping"))
        with self.assertRaises(ValueError): self.q(dict(op="stop", id=self.key, run_id=run, expected_state="running", extra=1))
        with self.assertRaises(ValueError): self.q(dict(op="stop", id=uuid4().hex, run_id=run, expected_state="running"))
        self.assertEqual(self.q(dict(op="get", id=self.key))["state"], "running")
        self.release.set(); self.drain()
    def test_running_stop_cooperative_stopped(self):
        self.mode = "cancelled"; self.q(self.send); self.assertTrue(self.ready.wait(3))
        run = self.q(dict(op="get", id=self.key))["run_id"]
        self.assertEqual(self.q(dict(op="stop", id=self.key, run_id=run, expected_state="running")), {"state": "stopping"})
        self.assertEqual(self.q(dict(op="stop", id=self.key, run_id=run, expected_state="running")), {"state": "stopping"})
        self.assertEqual(self.q(dict(op="get", id=self.key))["state"], "stopping")
        self.release.set(); self.drain()
        row = self.q(dict(op="get", id=self.key)); self.assertEqual(row["state"], "stopped")
        self.assertEqual(self.q(dict(op="stop", id=self.key, run_id=run, expected_state="running")), {"state": "stopped"})
        # draft survives and new send allowed
        self.q(dict(op="draft", id=self.key, expected=1, text="next"))
        self.assertEqual(self.q(dict(op="get", id=self.key))["draft"], "next")
    def test_completion_race_preserves_done(self):
        self.q(self.send); self.assertTrue(self.ready.wait(3))
        run = self.q(dict(op="get", id=self.key))["run_id"]
        self.q(dict(op="stop", id=self.key, run_id=run, expected_state="running"))
        self.release.set(); self.drain()
        self.assertEqual(self.q(dict(op="get", id=self.key))["state"], "done")
    def test_uncertain_pending_protection(self):
        self.mode = "pending"; self.q(self.send); self.assertTrue(self.ready.wait(3))
        run = self.q(dict(op="get", id=self.key))["run_id"]
        self.q(dict(op="stop", id=self.key, run_id=run, expected_state="running"))
        self.release.set(); self.drain()
        row = self.q(dict(op="get", id=self.key)); self.assertEqual(row["state"], "pending")
        self.assertFalse(row["can_send"])
        with self.assertRaises(ValueError): self.q(dict(op="send", id=self.key, expected=1, request_id=uuid4().hex))
    def test_concurrent_stops(self):
        self.mode = "cancelled"; self.q(self.send); self.assertTrue(self.ready.wait(3))
        run = self.q(dict(op="get", id=self.key))["run_id"]
        results = []
        def stop():
            try: results.append(self.q(dict(op="stop", id=self.key, run_id=run, expected_state="running"))["state"])
            except Exception as e: results.append(type(e).__name__)
        ts = [threading.Thread(target=stop) for _ in range(6)]; [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(set(results), {"stopping"})
        self.release.set(); self.drain(); self.assertEqual(self.q(dict(op="get", id=self.key))["state"], "stopped")
    def test_restart_persistence(self):
        self.mode = "cancelled"; self.q(self.send); self.assertTrue(self.ready.wait(3))
        run = self.q(dict(op="get", id=self.key))["run_id"]
        self.q(dict(op="stop", id=self.key, run_id=run, expected_state="running")); self.release.set(); self.drain()
        self.service.close()
        svc2 = Dialogs(self.app, lambda *a: ("done", "x")); self.addCleanup(svc2.close)
        row = svc2.query(dict(op="get", id=self.key))
        self.assertEqual(row["state"], "stopped"); self.assertEqual([m["text"] for m in row["messages"]], ["first"])

    def test_replace_cancelled_run_before_queue_drains(self):
        self.q(self.send)
        self.assertTrue(self.ready.wait(3))
        key = self.make_dialog()
        old = self.q(dict(self.send, id=key, request_id=uuid4().hex))
        stop = dict(op="stop", id=key, run_id=old["run_id"], expected_state="queued")
        self.q(stop)
        self.q(dict(op="draft", id=key, text="replacement", expected=1))
        new = self.q(dict(self.send, id=key, request_id=uuid4().hex, expected=2))
        with self.assertRaises(ValueError):
            self.q(stop)
        self.release.set()
        self.drain()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1][2].name, new["run_id"])
        self.assertEqual(self.calls[1][4], "replacement")

    def test_journal_boundary(self):
        from types import SimpleNamespace
        from pavlusha.services.journal import Journal
        from pavlusha_web.dialogs import _cancel_result

        journal = Journal(self.app.sessions, self.work, "task", resume=False, project=False)
        journal.start({"context": object()})
        self.addCleanup(journal.close)
        session = SimpleNamespace(session_id="test", committed_turn_id=0)
        signal = threading.Event()
        signal.set()

        def result():
            return _cancel_result(journal, session, signal)[0]

        self.assertEqual(result(), "pending")
        journal.path.write_text("{")
        self.assertEqual(result(), "pending")
        state = dict(history=[], session_id="test", turn_id=0, pending=None)
        for change in (dict(pending={"action": "write"}), dict(session_id="other"),
                       dict(turn_id=1), dict(history=[{}])):
            journal.save(state | change, "session_started", None)
            self.assertEqual(result(), "pending")
        journal.save(state, "session_started", None)
        self.assertEqual(result(), "stopped")
        journal.finished = "complete"
        self.assertEqual(result(), "done")
        signal.clear()
        self.assertEqual(result(), "pending")
