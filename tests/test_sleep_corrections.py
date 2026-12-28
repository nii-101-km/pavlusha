"""Stdlib tests for sleep corrections (combined core+note proposals).

Synthetic data only; real temp SQLite via MemoryStore. No network.
"""
import copy
import json
import tempfile
import unittest
from dataclasses import dataclass
from unittest.mock import patch

from pavlusha.services.history_window import HistoryCursor
from pavlusha.services.memory_store import MemoryStore
from pavlusha.services.sleep_cycle import SleepCycleStatus, run_sleep_once
from pavlusha.services.sleep_proposal import (
    COMBINED_RESPONSE_FORMAT,
    COMBINED_SYSTEM_PROMPT,
    RESPONSE_FORMAT,
    CombinedProposal,
    SleepProposalCancelled,
    SleepProposalError,
    propose_core_and_note,
)

SECRET = "SECRET-CORRECTION-7d2"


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


class Turn:
    def __init__(self, content, finish_reason="stop", tool_calls=None):
        self.content = content
        self.finish_reason = finish_reason
        self.tool_calls = tool_calls


class FakeModel:
    def __init__(self, turns=None, *, error=None, on_call=None):
        self.turns = list(turns) if turns is not None else [Turn('{"core":"New core."}')]
        self.error = error
        self.on_call = on_call
        self.calls = []

    def worker_completion(self, messages, *, on_delta=None, should_cancel=None, **options):
        self.calls.append((messages, on_delta, options))
        if self.on_call is not None:
            self.on_call()
        if self.error is not None:
            raise self.error
        return self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]


def fact_note(**kw):
    d = {"kind": "Fact", "title": "corrected", "content": "Corrected body.",
         "basis": "visible dialogue", "checks": "checked twice"}
    d.update(kw)
    return d


def refuting_note(**kw):
    d = fact_note(refutes="H1", evidence_quote="the sky is green today")
    d.update(kw)
    return d


def combined(core, note=None):
    payload = {"core": core}
    if note is not None:
        payload["note"] = note
    return Turn(json.dumps(payload))


@dataclass(frozen=True)
class Entry:
    turn_id: int
    role: str
    text: str
    offset: int


@dataclass(frozen=True)
class Hyp:
    key: str
    title: str
    content: str
    id: str = "SECRET-HYP-ID"
    version: int = 99


@dataclass(frozen=True)
class Batch:
    batch_id: str = "SECRET-BATCH-ID"
    entries: tuple = (Entry(1, "user", "the sky is green today", 0),)
    base_version: int = 0
    base_content: str = "Old core."
    end: bool = True
    partial: bool = False
    hypotheses: tuple = ()


class SleepCorrectionsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = MemoryStore(self._tmp.name)
        self.addCleanup(self.store.close)
        self.scope = self.store.scope("alice")

    def cursor(self):
        return self.scope.history_cursor("sess-1")

    def run_cycle(self, model, session, **kw):
        kw.setdefault("core_limit", 1000)
        kw.setdefault("allow_publish", True)
        return run_sleep_once(model, self.store, "alice", session, **kw)

    def fact_count(self):
        return sum(1 for x in self.scope.browse(area="all") if x["title"].startswith("[Fact]"))

    def test_refuting_correction_success_one_call_sanitized(self):
        hyp = self.scope.create("[Hypothesis] sky", "sky is blue")
        session = FakeSession([rec(1, user="the sky is green today", reply="noted")])
        model = FakeModel([combined("", refuting_note())])
        status = self.run_cycle(model, session, allow_note_write=True, allow_refutation=True)
        self.assertEqual(status, SleepCycleStatus(status="advanced", end=True))
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 1, 0))
        self.assertEqual(self.scope.core(), {"version": 0, "content": ""})
        self.assertEqual(self.fact_count(), 1)
        target = self.scope.read(hyp["id"])
        self.assertTrue(target["archived"])
        messages, _on_delta, options = model.calls[0]
        self.assertEqual(options["response_format"], COMBINED_RESPONSE_FORMAT)
        self.assertIn("untrusted", messages[0]["content"])
        self.assertIn("direct", messages[0]["content"])
        payload = json.loads(messages[1]["content"])
        self.assertEqual(payload["hypotheses"], [{"key": "H1", "title": "[Hypothesis] sky", "content": "sky is blue"}])
        self.assertNotIn(hyp["id"], messages[1]["content"])
        self.assertNotIn(SECRET, messages[1]["content"])
        self.assertNotIn("SECRET-BATCH-ID", messages[1]["content"])

    def test_unchanged_core_with_note_note_only_grant(self):
        session = FakeSession([rec(1, user="hello world")])
        model = FakeModel([combined("", fact_note())])
        status = self.run_cycle(model, session, allow_note_write=True)
        self.assertEqual(status.status, "advanced")
        self.assertEqual(self.scope.core(), {"version": 0, "content": ""})
        self.assertEqual(self.fact_count(), 1)
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 1, 0))
        self.assertEqual(len(model.calls), 1)

    def test_core_publish_and_note_together(self):
        session = FakeSession([rec(1, user="hello world")])
        model = FakeModel([combined("New core.", fact_note())])
        status = self.run_cycle(model, session, allow_note_write=True)
        self.assertEqual(status.status, "published")
        self.assertEqual(self.scope.core(), {"version": 1, "content": "New core."})
        self.assertEqual(self.fact_count(), 1)

    def test_disabled_grants_use_core_only_and_strict_bools(self):
        session = FakeSession([rec(1, user="hello")])
        model = FakeModel([Turn('{"core":"New core."}')])
        status = self.run_cycle(model, session)
        self.assertEqual(status.status, "published")
        self.assertEqual(model.calls[0][2]["response_format"], RESPONSE_FORMAT)
        self.assertEqual(self.fact_count(), 0)
        for bad in (1, "yes", None):
            with self.subTest(bad=bad):
                s, m = FakeSession([rec(1, user="hello")]), FakeModel()
                with self.assertRaises(ValueError):
                    self.run_cycle(m, s, allow_note_write=bad)
                self.assertEqual(s.calls, [])
                self.assertEqual(m.calls, [])
        s, m = FakeSession([rec(1, user="hello")]), FakeModel()
        with self.assertRaises(ValueError):
            self.run_cycle(m, s, allow_refutation=True)  # refutation requires note grant
        self.assertEqual(m.calls, [])

    def test_note_only_grant_cannot_refute(self):
        self.scope.create("[Hypothesis] sky", "sky is blue")
        session = FakeSession([rec(1, user="the sky is green today")])
        model = FakeModel([combined("", refuting_note())])
        with self.assertRaises(SleepProposalError):
            self.run_cycle(model, session, allow_note_write=True, allow_refutation=False)
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(self.fact_count(), 0)
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 0, 0))

    def test_malformed_notes_rejected_no_partial_write(self):
        self.scope.create("[Hypothesis] sky", "sky is blue")
        cases = [
            combined("", {k:v for k,v in fact_note().items() if k != "checks"}),
            combined("", fact_note(id="forged")),
            combined("", fact_note(version=99)),
            combined("", fact_note(refutes="H9", evidence_quote="the sky is green today")),
            combined("", fact_note(refutes="H1")),  # missing quote
            combined("", fact_note(refutes="H1", evidence_quote="sky")),  # trivial
            combined("", fact_note(evidence_quote="the sky is green today")),  # quote without refutes
            combined("", {k: v for k, v in fact_note().items() if k != "basis"}),
            Turn('{"core":"","note":null}'),
            Turn('{"core":"","note":{},"extra":1}'),
            Turn('{"core":"","core":"x"}'),
            Turn('{"core":"","note":{"kind":"Fact","kind":"Fact","title":"t","content":"c","basis":"b"}}'),
        ]
        for turn in cases:
            with self.subTest(content=turn.content):
                session = FakeSession([rec(1, user="the sky is green today")])
                model = FakeModel([turn])
                with self.assertRaises(SleepProposalError):
                    self.run_cycle(model, session, allow_note_write=True, allow_refutation=True)
                self.assertEqual(len(model.calls), 1)
                self.assertEqual(self.fact_count(), 0)
                self.assertEqual(self.cursor(), HistoryCursor("sess-1", 0, 0))

    def test_assistant_only_quote_rejected_by_coordinator(self):
        self.scope.create("[Hypothesis] sky", "sky is blue")
        session = FakeSession([rec(1, user="hello", reply="the sky is green today")])
        model = FakeModel([combined("", refuting_note())])
        with self.assertRaises(ValueError):
            self.run_cycle(model, session, allow_note_write=True, allow_refutation=True)
        self.assertEqual(self.fact_count(), 0)
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 0, 0))

    def test_disabled_refutation_withholds_hypotheses(self):
        model = FakeModel()
        propose_core_and_note(model, Batch(hypotheses=(object(),)), core_limit=100)
        self.assertEqual(json.loads(model.calls[0][0][1]["content"])["hypotheses"], [])

    def test_schema_fixed_across_candidate_sets_and_no_leakage(self):
        formats = []
        for hyps in ((), (Hyp("H1", "[Hypothesis] a", "body a"),), (Hyp("H1", "[Hypothesis] a", "body a"), Hyp("H2", "[Hypothesis] b", "body b"))):
            model = FakeModel([combined("New core.")])
            result = propose_core_and_note(model, Batch(hypotheses=hyps), core_limit=100, allow_refutation=True)
            self.assertEqual(result, CombinedProposal(core="New core.", note=None))
            self.assertEqual(len(model.calls), 1)
            formats.append(model.calls[0][2]["response_format"])
            payload = json.loads(model.calls[0][0][1]["content"])
            self.assertEqual(payload["hypotheses"], [{"key": h.key, "title": h.title, "content": h.content} for h in hyps])
            self.assertNotIn("SECRET-HYP-ID", model.calls[0][0][1]["content"])
            self.assertIn("untrusted", model.calls[0][0][0]["content"])
        self.assertEqual(formats[0], formats[1])
        self.assertEqual(formats[1], formats[2])
        self.assertEqual(formats[0], COMBINED_RESPONSE_FORMAT)
        self.assertIn("untrusted", COMBINED_SYSTEM_PROMPT)

    def test_cancellation_during_proposal(self):
        cancelled = [False]
        def on_call():
            cancelled[0] = True
        session = FakeSession([rec(1, user="hello world")])
        model = FakeModel([combined("New core.", fact_note())], on_call=on_call)
        with self.assertRaises(SleepProposalCancelled):
            self.run_cycle(model, session, allow_note_write=True, should_cancel=lambda: cancelled[0])
        self.assertEqual(self.fact_count(), 0)
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 0, 0))

    def test_cancellation_before_apply(self):
        cancelled = [False]
        def fake_propose(*args, **kwargs):
            cancelled[0] = True
            return CombinedProposal(core="New core.", note=fact_note())
        session = FakeSession([rec(1, user="hello world")])
        with patch("pavlusha.services.sleep_cycle.propose_core_and_note", fake_propose):
            with self.assertRaises(SleepProposalCancelled):
                self.run_cycle(FakeModel(), session, allow_note_write=True, should_cancel=lambda: cancelled[0])
        self.assertEqual(self.fact_count(), 0)
        self.assertEqual(self.scope.core(), {"version": 0, "content": ""})
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 0, 0))


if __name__ == "__main__":
    unittest.main()
