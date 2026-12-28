"""Stdlib tests for pavlusha.services.sleep_batch (synthetic data only)."""
import copy
import sqlite3
import tempfile
import unittest
from dataclasses import FrozenInstanceError

from pavlusha.services.history_window import HistoryCursor, HistoryWindowError
from pavlusha.services.memory_store import Conflict, MemoryStore
from pavlusha.services.sleep_batch import (
    SleepBatchCoordinator,
    SleepBatchError,
)
from pavlusha.services.core_editor import PublishDenied, DraftTooLarge

SECRET = "SECRET-SLEEP-9f3"

def rec(turn_id, user=None, reply=None):
    return {"turn_id": turn_id, "user": user, "reply": reply,
            "response": {"content": SECRET}, "messages": [{"content": SECRET}],
            "result": {"value": SECRET}}

class FakeSession:
    def __init__(self, records, session_id="sess-1"):
        self.session_id = session_id
        self._records = copy.deepcopy(records)
        self.calls = []
    @property
    def committed_turn_id(self):
        return self._records[-1]["turn_id"] if self._records else 0
    def read_history(self, after=0, *, limit=None):
        self.calls.append((after, limit))
        rows = [r for r in self._records if r["turn_id"] > after]
        return copy.deepcopy(rows if limit is None else rows[:limit])

class FlakySession(FakeSession):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw); self.fail = True
    def read_history(self, after=0, *, limit=None):
        if self.fail: raise RuntimeError("source unavailable")
        return super().read_history(after, limit=limit)

def coord(store, session, **kw):
    kw.setdefault("core_limit", 1000)
    return SleepBatchCoordinator(store, "alice", session, **kw)

class SleepBatchTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.close)
        self.scope = self.store.scope("alice")

    def test_constructor_rejects_global_bad_limit_and_nonbool_grant(self):
        s = FakeSession([rec(1, user="hi")])
        with self.assertRaises(ValueError):
            SleepBatchCoordinator(self.store, "global", s, core_limit=10)
        with self.assertRaises(ValueError): coord(self.store, s, core_limit=0)
        with self.assertRaises(ValueError): coord(self.store, s, core_limit=True)
        with self.assertRaises(ValueError): coord(self.store, s, core_limit=10, allow_publish=1)
        with self.assertRaises(ValueError): coord(self.store, s, core_limit=10, allow_publish="yes")

    def test_prepare_no_progress_returns_none_and_no_side_effects(self):
        s = FakeSession([])
        c = coord(self.store, s)
        self.assertIsNone(c.prepare())
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1", 0, 0))
        self.assertEqual(self.scope.core(), {"version": 0, "content": ""})
        self.assertEqual(s.calls, [])  # at high water: no query

    def test_prepare_exposes_only_public_fields_and_is_immutable_detached(self):
        s = FakeSession([rec(1, user="hello", reply="hi")])
        c = coord(self.store, s)
        b = c.prepare()
        self.assertEqual(b.base_version, 0); self.assertEqual(b.base_content, "")
        self.assertTrue(b.end); self.assertIsInstance(b.entries, tuple)
        self.assertEqual([(e.turn_id, e.role, e.text, e.offset) for e in b.entries],
                         [(1, "user", "hello", 0), (1, "assistant", "hi", 5)])
        self.assertNotIn("cursor", {k.lower() for k in vars(b)})
        self.assertNotIn("expected", vars(b)); self.assertNotIn("next", vars(b))
        with self.assertRaises(FrozenInstanceError): b.end = False
        # exactly one bounded read, no checkpoint/core change
        self.assertEqual(len(s.calls), 1)
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1", 0, 0))
        self.assertEqual(self.scope.core()["version"], 0)

    def test_one_pending_and_discard_without_progress(self):
        s = FakeSession([rec(1, user="hi")])
        c = coord(self.store, s)
        b = c.prepare()
        with self.assertRaises(SleepBatchError): c.prepare()
        with self.assertRaises(SleepBatchError): c.discard("wrong-id")
        c.discard(b.batch_id)
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1", 0, 0))
        with self.assertRaises(SleepBatchError): c.apply(b.batch_id)
        b2 = c.prepare(); self.assertNotEqual(b2.batch_id, b.batch_id)

    def test_apply_advance_only_and_replay_rejected(self):
        s = FakeSession([rec(1, user="hi")])
        c = coord(self.store, s)
        b = c.prepare()
        r = c.apply(b.batch_id)
        self.assertFalse(r.published); self.assertEqual(r.version, 0)
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1", 1, 0))
        with self.assertRaises(SleepBatchError): c.apply(b.batch_id)  # replay
        self.assertIsNone(c.prepare())  # now at end

    def test_apply_publish_and_wrong_instance(self):
        s = FakeSession([rec(1, user="hi")])
        c1, c2 = coord(self.store, s, allow_publish=True), coord(self.store, s, allow_publish=True)
        b = c1.prepare()
        with self.assertRaises(SleepBatchError): c2.apply(b.batch_id)
        r = c1.apply(b.batch_id, content="remember hi")
        self.assertTrue(r.published); self.assertEqual(r.version, 1)
        self.assertEqual(self.scope.core(), {"version": 1, "content": "remember hi"})
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1", 1, 0))

    def test_denied_publish_by_default_and_nonbool(self):
        s = FakeSession([rec(1, user="hi")])
        c = coord(self.store, s)  # allow_publish defaults False
        b = c.prepare()
        with self.assertRaises(PublishDenied): c.apply(b.batch_id, content="nope")
        self.assertEqual(self.scope.core()["version"], 0)
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1", 0, 0))
        # pending retained: advance-only still works
        c.apply(b.batch_id)
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1", 1, 0))

    def test_utf8_limit_and_invalid_content(self):
        s = FakeSession([rec(1, user="hi")])
        c = coord(self.store, s, core_limit=3, allow_publish=True)  # "éé" = 4 bytes
        b = c.prepare()
        with self.assertRaises(DraftTooLarge): c.apply(b.batch_id, content="éé")
        with self.assertRaises(ValueError): c.apply(b.batch_id, content="   ")
        self.assertEqual(self.scope.core()["version"], 0)
        c.apply(b.batch_id, content="é")  # 2 bytes, ok
        self.assertEqual(self.scope.core(), {"version": 1, "content": "é"})

    def test_tool_only_page_empty_batch_advances_but_cannot_publish(self):
        s = FakeSession([rec(1), rec(2, user="real")])
        c = coord(self.store, s, allow_publish=True, max_steps=1)
        b = c.prepare()
        self.assertEqual(b.entries, ()); self.assertFalse(b.end)
        with self.assertRaises(SleepBatchError): c.apply(b.batch_id, content="x")
        c.apply(b.batch_id)
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1", 1, 0))
        b2 = c.prepare(); self.assertEqual(len(b2.entries), 1)

    def test_unicode_partial_resume_no_duplication(self):
        text = "héllo 🌍 wörld!"
        s = FakeSession([rec(1, user=text, reply="réponse 🌍")])
        c = coord(self.store, s, max_chars=5)
        seen = []
        for _ in range(20):
            b = c.prepare()
            self.assertIsNotNone(b)
            seen.extend(e.text for e in b.entries)
            c.apply(b.batch_id)
            if b.end: break
        else: self.fail("did not reach end")
        self.assertEqual("".join(seen), text + "réponse 🌍")
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1", 1, 0))

    def test_partial_is_distinct_from_more_complete_turns(self):
        session = FakeSession([rec(1, user="abc"), rec(2, reply="d")])
        c = coord(self.store, session, max_steps=1, max_chars=2)
        first = c.prepare()
        self.assertTrue(first.partial)
        c.apply(first.batch_id)
        second = c.prepare()
        self.assertFalse(second.partial)
        self.assertFalse(second.end)

    def test_discard_after_refusal_does_not_keep_draft(self):
        import weakref
        from unittest.mock import patch
        from pavlusha.services.core_editor import CoreEditor
        refs = []
        prepare = CoreEditor.prepare

        def observe(editor, *args):
            refs.append(weakref.ref(editor))
            return prepare(editor, *args)

        c = coord(self.store, FakeSession([rec(1, user="x")]), core_limit=1, allow_publish=True)
        batch = c.prepare()
        with patch.object(CoreEditor, "prepare", observe), self.assertRaises(DraftTooLarge):
            c.apply(batch.batch_id, content="rejected")
        c.discard(batch.batch_id)
        self.assertIsNone(refs[0]())
        self.assertEqual(self.scope.history_cursor("sess-1").through_turn, 0)

    def test_superseded_checkpoint_rolls_back_publication(self):
        session = FakeSession([rec(1, user="hello")])
        c = coord(self.store, session, allow_publish=True)
        batch = c.prepare()
        start = self.scope.history_cursor("sess-1")
        self.scope.advance_history(start, HistoryCursor("sess-1", 1, 2))
        with self.assertRaises(Conflict):
            c.apply(batch.batch_id, content="stale")
        self.assertEqual(self.scope.core()["version"], 0)
        self.assertEqual(self.scope.history_cursor("sess-1").offset, 2)

    def test_two_coordinators_racing_stale_checkpoint(self):
        s = FakeSession([rec(1, user="hi")])
        c1, c2 = coord(self.store, s), coord(self.store, s)
        b1, b2 = c1.prepare(), c2.prepare()
        self.assertNotEqual(b1.batch_id, b2.batch_id)
        c1.apply(b1.batch_id)
        with self.assertRaises(Conflict): c2.apply(b2.batch_id)
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1", 1, 0))

    def test_superseded_core_blocks_publish_and_advance(self):
        s = FakeSession([rec(1, user="hi")])
        c = coord(self.store, s, allow_publish=True)
        b = c.prepare()
        self.scope.publish("external", 0)  # core moves under the batch
        with self.assertRaises(Conflict): c.apply(b.batch_id, content="mine")
        with self.assertRaises(Conflict): c.apply(b.batch_id)
        self.assertEqual(self.scope.core(), {"version": 1, "content": "external"})
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1", 0, 0))

    def test_session_change_rejected(self):
        s = FakeSession([rec(1, user="hi")])
        c = coord(self.store, s)
        s.session_id = "other"
        with self.assertRaises(SleepBatchError): c.prepare()

    def test_cancellation_source_failure_leaves_no_pending_or_progress(self):
        s = FlakySession([rec(1, user="hi")])
        c = coord(self.store, s)
        with self.assertRaises(HistoryWindowError): c.prepare()
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1", 0, 0))
        s.fail = False
        b = c.prepare(); self.assertIsNotNone(b)

    def test_rollback_core_and_checkpoint_on_outer_failure(self):
        s = FakeSession([rec(1, user="hi")])
        c = coord(self.store, s, allow_publish=True)
        b = c.prepare()
        self.store._db.execute("CREATE TRIGGER skip BEFORE INSERT ON history_checkpoints BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaises(sqlite3.IntegrityError): c.apply(b.batch_id, content="rolled back")
        self.assertEqual(self.scope.core(), {"version": 0, "content": ""})
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1", 0, 0))

    def test_no_hidden_data_in_store_or_batch(self):
        s = FakeSession([rec(1, user=SECRET, reply=SECRET)])
        c = coord(self.store, s, allow_publish=True)
        b = c.prepare(); c.apply(b.batch_id, content="public summary")
        rows = self.store._db.execute("SELECT * FROM history_checkpoints").fetchall()
        self.assertNotIn(SECRET, str([dict(r) for r in rows]))
        self.assertEqual(self.scope.browse(), [])  # no note changes

    def test_apply_signature_has_no_cursor_or_scope(self):
        import inspect
        params = inspect.signature(SleepBatchCoordinator.apply).parameters
        self.assertEqual(list(params), ["self", "batch_id", "content"])
        self.assertEqual(params["content"].kind, inspect.Parameter.KEYWORD_ONLY)

class ReopenTests(unittest.TestCase):
    def test_reopen_persists_checkpoint_and_resumes(self):
        with tempfile.TemporaryDirectory() as d:
            s = FakeSession([rec(1, user="one"), rec(2, user="two")])
            store = MemoryStore(d)
            c = coord(store, s, max_steps=1)
            b = c.prepare(); c.apply(b.batch_id)
            store.close()
            store2 = MemoryStore(d); self.addCleanup(store2.close)
            self.assertEqual(store2.scope("alice").history_cursor("sess-1"), HistoryCursor("sess-1", 1, 0))
            c2 = coord(store2, s, max_steps=1)
            b2 = c2.prepare()
            self.assertEqual([(e.turn_id, e.text) for e in b2.entries], [(2, "two")])
            self.assertEqual(s.calls[-1][0], 1)  # resumed, did not re-read turn 1

if __name__ == "__main__":
    unittest.main()
