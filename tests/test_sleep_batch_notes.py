"""Stdlib tests for sleep_batch note integration (synthetic data only)."""
import copy, inspect, sqlite3, tempfile, unittest
from dataclasses import FrozenInstanceError
from pavlusha.services.history_window import HistoryCursor
from pavlusha.services.memory_store import Conflict, MemoryStore
from pavlusha.services.sleep_batch import SleepBatchCoordinator, SleepBatchError

SECRET="SECRET-NOTE-7"

def rec(turn_id, user=None, reply=None):
    return {"turn_id": turn_id, "user": user, "reply": reply, "response": {"content": SECRET}, "messages": [{"content": SECRET}], "result": {"value": SECRET}}

class FakeSession:
    def __init__(self, records, session_id="sess-1"):
        self.session_id=session_id; self._records=copy.deepcopy(records); self.calls=[]
    @property
    def committed_turn_id(self): return self._records[-1]["turn_id"] if self._records else 0
    def read_history(self, after=0, *, limit=None):
        self.calls.append((after, limit))
        rows=[r for r in self._records if r["turn_id"]>after]
        return copy.deepcopy(rows if limit is None else rows[:limit])

def coord(store, session, **kw):
    kw.setdefault("core_limit", 1000)
    return SleepBatchCoordinator(store, "alice", session, **kw)

def fact(**kw):
    d={"kind":"Fact","title":"corrected","content":"Corrected body.","basis":"visible dialogue","checks":"checked twice"}
    d.update(kw); return d

def refuting(**kw):
    d=fact(refutes="H1", evidence_quote="the sky is green today")
    d.update(kw); return d

class SleepBatchNotesTests(unittest.TestCase):
    def setUp(self):
        self.store=MemoryStore(); self.addCleanup(self.store.close)
        self.scope=self.store.scope("alice")
    def hyp(self, suffix="idea", content="body"):
        return self.scope.create(f"[Hypothesis] {suffix}", content)
    def count(self):
        return self.store._db.execute("SELECT COUNT(*) FROM revisions WHERE scope=?", ("alice",)).fetchone()[0]
    def audit(self):
        return [tuple(r) for r in self.store._db.execute("SELECT action, note_id, revision FROM audit_log ORDER BY seq")]
    def granted(self, session, **kw):
        kw.setdefault("allow_note_write", True); kw.setdefault("allow_refutation", True)
        return coord(self.store, session, **kw)

    def test_constructor_grants_strict_and_refutation_requires_note(self):
        s=FakeSession([rec(1, user="hi")])
        with self.assertRaises(ValueError): coord(self.store, s, allow_note_write=1)
        with self.assertRaises(ValueError): coord(self.store, s, allow_refutation="yes")
        with self.assertRaises(ValueError): coord(self.store, s, allow_refutation=True)  # no note grant
        c=coord(self.store, s, allow_note_write=True, allow_refutation=True); self.assertIsNotNone(c)

    def test_default_denial_no_writes_and_pending_retained(self):
        s=FakeSession([rec(1, user="hello world")]); c=coord(self.store, s)
        b=c.prepare(); self.assertEqual(b.hypotheses, ())
        with self.assertRaises(ValueError): c.apply_with_note(b.batch_id, raw_note=fact())
        self.assertEqual(self.count(), 0); self.assertEqual(self.audit(), [])
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1",0,0))
        c.apply(b.batch_id)  # pending retained
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1",1,0))

    def test_note_only_grant_cannot_refute(self):
        self.hyp("sky", "sky is blue")
        s=FakeSession([rec(1, user="the sky is green today")])
        c=coord(self.store, s, allow_note_write=True)  # no refutation
        b=c.prepare(); self.assertEqual(b.hypotheses, ())
        with self.assertRaises(ValueError): c.apply_with_note(b.batch_id, raw_note=refuting())
        self.assertEqual(self.count(), 1)  # only hypothesis
        # plain fact works with note-only grant
        r=c.apply_with_note(b.batch_id, raw_note=fact())
        self.assertFalse(r.published); self.assertEqual(self.count(), 2)

    def test_hypotheses_exposed_sanitized_immutable_bounded(self):
        self.hyp("one", "body one"); self.hyp("two", "body two"); self.hyp("three", "body three"); self.hyp("four", "body four")
        s=FakeSession([rec(1, user="hello world")]); b=self.granted(s).prepare()
        self.assertEqual([h.key for h in b.hypotheses], ["H1","H2","H3"])
        self.assertEqual([h.title for h in b.hypotheses], ["[Hypothesis] four","[Hypothesis] three","[Hypothesis] two"])
        for h in b.hypotheses:
            self.assertEqual(set(vars(h)), {"key","title","content"})
            self.assertNotIn("id", vars(h)); self.assertNotIn("version", vars(h))
        with self.assertRaises(FrozenInstanceError): b.hypotheses[0].title="x"
        self.assertIsInstance(b.hypotheses, tuple)

    def test_hypotheses_total_bound_4800(self):
        self.hyp("big", "x"*4000); self.hyp("small", "y"*1000)
        # newest first: small (<=4800), then big would exceed -> dropped
        b=self.granted(FakeSession([rec(1, user="hi")])).prepare()
        self.assertEqual([h.key for h in b.hypotheses], ["H1"])
        self.assertEqual(b.hypotheses[0].title, "[Hypothesis] small")

    def test_successful_correction_links_archives_and_source_digest(self):
        h=self.hyp("sky", "sky is blue")
        s=FakeSession([rec(1, user="the sky is green today", reply="noted")])
        c=self.granted(s); b=c.prepare()
        r=c.apply_with_note(b.batch_id, raw_note=refuting())
        self.assertFalse(r.published); self.assertEqual(r.version, 0)
        self.assertEqual(self.scope.core(), {"version":0,"content":""})
        rows=self.scope.browse(area="all")
        fact_ids=[x["id"] for x in rows if x["title"].startswith("[Fact]")]
        self.assertEqual(len(fact_ids), 1)
        facts=[self.scope.read(fact_ids[0])]
        self.assertEqual(facts[0]["links"], [h["id"]])
        self.assertEqual(len(facts[0]["sources"]), 1)
        src=facts[0]["sources"][0]
        self.assertTrue(src.startswith("sleep:")); self.assertIn("0:0->1:0", src)
        self.assertNotIn("sess-1", src); self.assertNotIn(SECRET, src); self.assertNotIn("sky", src)
        target=self.scope.read(h["id"])
        self.assertTrue(target["archived"]); self.assertEqual(target["version"], 3)
        self.assertEqual(target["links"], [facts[0]["id"]])
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1",1,0))
        self.assertIn(("memory_archive", h["id"], 3), self.audit())

    def test_unchanged_core_with_note_and_core_publish_together(self):
        s=FakeSession([rec(1, user="hello world")]); c=self.granted(s, allow_publish=True)
        b=c.prepare(); r=c.apply_with_note(b.batch_id, raw_note=fact(), content="summary")
        self.assertTrue(r.published); self.assertEqual(r.version, 1)
        self.assertEqual(self.scope.core(), {"version":1,"content":"summary"})
        self.assertEqual(self.count(), 1)

    def test_forged_fields_and_citations_rejected(self):
        self.hyp("sky", "sky is blue")
        cases=[fact(id="forged"), fact(version=99), fact(scope="global"), fact(sources=["x"]),
               refuting(refutes="H99"), refuting(refutes="H1", evidence_quote="assistant only text"),
               refuting(refutes="H1", evidence_quote="the sky is blue"),
               ]
        for raw in cases:
            with self.subTest(raw=raw):
                c=self.granted(FakeSession([rec(1, user="the sky is green today", reply="assistant only text")]))
                b=c.prepare()
                with self.assertRaises(ValueError): c.apply_with_note(b.batch_id, raw_note=raw)
                self.assertEqual(self.count(), 1)
                c.discard(b.batch_id)
        # quote from assistant only
        c=self.granted(FakeSession([rec(1, user="hello", reply="assistant only text")]))
        b=c.prepare()
        with self.assertRaises(ValueError): c.apply_with_note(b.batch_id, raw_note=refuting(evidence_quote="assistant only text"))

    def test_stale_candidate_rolls_back_core_and_checkpoint(self):
        h=self.hyp("sky", "sky is blue")
        s=FakeSession([rec(1, user="the sky is green today")])
        c=self.granted(s, allow_publish=True); b=c.prepare()
        self.scope.update(h["id"], 1, content="changed")  # version 2, snapshot stale
        with self.assertRaises(Conflict): c.apply_with_note(b.batch_id, raw_note=refuting(), content="summary")
        self.assertEqual(self.scope.core(), {"version":0,"content":""})
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1",0,0))
        self.assertFalse(any(x["title"].startswith("[Fact]") for x in self.scope.browse(area="all")))

    def test_partial_page_no_hypotheses_and_no_refutation(self):
        self.hyp("sky", "sky is blue")
        s=FakeSession([rec(1, user="the sky is green today")])
        c=self.granted(s, max_chars=5); b=c.prepare()
        self.assertTrue(b.partial); self.assertEqual(b.hypotheses, ())
        with self.assertRaises(ValueError): c.apply_with_note(b.batch_id, raw_note=refuting())
        self.assertEqual(self.count(), 1)

    def test_resuming_partial_cursor_no_hypotheses(self):
        self.hyp("sky", "sky is blue")
        s=FakeSession([rec(1, user="the sky is green today")])
        c=self.granted(s, max_chars=5)
        b1=c.prepare(); self.assertTrue(b1.partial); c.apply(b1.batch_id)
        b2=c.prepare()  # expected.offset != 0
        self.assertEqual(b2.hypotheses, ())
        with self.assertRaises(ValueError): c.apply_with_note(b2.batch_id, raw_note=refuting())

    def test_empty_page_no_note(self):
        s=FakeSession([rec(1), rec(2, user="real")])
        c=self.granted(s, max_steps=1); b=c.prepare()
        self.assertEqual(b.entries, ())
        with self.assertRaises(SleepBatchError): c.apply_with_note(b.batch_id, raw_note=fact())
        c.apply(b.batch_id)

    def test_failure_after_archival_at_checkpoint_rolls_back_all(self):
        h=self.hyp("sky", "sky is blue")
        s=FakeSession([rec(1, user="the sky is green today")])
        c=self.granted(s, allow_publish=True); b=c.prepare()
        self.store._db.execute("CREATE TRIGGER skip BEFORE INSERT ON history_checkpoints BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaises(sqlite3.IntegrityError): c.apply_with_note(b.batch_id, raw_note=refuting(), content="summary")
        self.assertEqual(self.scope.core(), {"version":0,"content":""})
        self.assertEqual(self.scope.history_cursor("sess-1"), HistoryCursor("sess-1",0,0))
        self.assertEqual(self.count(), 1)  # only hypothesis, no fact
        self.assertFalse(self.scope.read(h["id"])["archived"])
        self.assertEqual(self.audit(), [])

    def test_source_unicode_preserves_exact_match(self):
        h = self.hyp("sky", "sky is blue\r\n👩‍💻")
        c = self.granted(FakeSession([rec(1, user="👩‍💻\r\nthe sky is green today")]))
        batch = c.prepare()
        c.apply_with_note(batch.batch_id, raw_note=refuting())
        self.assertTrue(self.scope.read(h["id"])["archived"])

    def test_oversized_middle_candidate_does_not_hide_older_short_note(self):
        self.hyp("old", "short")
        self.hyp("large", "a" * 4000)
        self.hyp("recent", "b" * 1000)
        c = self.granted(FakeSession([rec(1, user="hello")]))
        self.assertEqual([(h.key, h.title) for h in c.prepare().hypotheses],
                         [("H1", "[Hypothesis] recent"), ("H2", "[Hypothesis] old")])

    def test_stale_checkpoint_after_other_connection_advances(self):
        with tempfile.TemporaryDirectory() as root:
            a = MemoryStore(root)
            b = MemoryStore(root)
            try:
                scope = a.scope("alice")
                h = scope.create("[Hypothesis] sky", "blue")
                c = coord(a, FakeSession([rec(1, user="the sky is green today")]),
                          allow_note_write=True, allow_refutation=True, allow_publish=True)
                batch = c.prepare()
                other = b.scope("alice")
                updated = HistoryCursor("sess-1", 1, 2)
                other.advance_history(other.history_cursor("sess-1"), updated)
                with self.assertRaises(Conflict):
                    c.apply_with_note(batch.batch_id, raw_note=refuting(), content="summary")
                self.assertEqual(other.read(h["id"]), h)
                self.assertEqual(len(other.browse(area="all")), 1)
                self.assertEqual(other.core()["version"], 0)
                self.assertEqual(other.history_cursor("sess-1"), updated)
                self.assertEqual(b._db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0], 0)
            finally:
                a.close()
                b.close()

    def test_replay_prevention(self):
        s=FakeSession([rec(1, user="hello world")]); c=self.granted(s)
        b=c.prepare(); c.apply_with_note(b.batch_id, raw_note=fact())
        with self.assertRaises(SleepBatchError): c.apply_with_note(b.batch_id, raw_note=fact())
        self.assertEqual(self.count(), 1)

    def test_signatures(self):
        self.assertEqual(list(inspect.signature(SleepBatchCoordinator.apply).parameters), ["self","batch_id","content"])
        p=inspect.signature(SleepBatchCoordinator.apply_with_note).parameters
        self.assertEqual(list(p), ["self","batch_id","raw_note","content"])
        self.assertEqual(p["raw_note"].kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertEqual(p["content"].kind, inspect.Parameter.KEYWORD_ONLY)

    def test_temp_file_store(self):
        with tempfile.TemporaryDirectory() as d:
            store=MemoryStore(d); self.addCleanup(store.close)
            scope=store.scope("alice"); scope.create("[Hypothesis] sky", "sky is blue")
            c=coord(store, FakeSession([rec(1, user="the sky is green today")]), allow_note_write=True, allow_refutation=True)
            b=c.prepare(); c.apply_with_note(b.batch_id, raw_note=refuting())
            self.assertEqual(len(scope.browse(area="all")), 2)

if __name__=="__main__": unittest.main()
