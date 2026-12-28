"""Synthetic unittest coverage for pavlusha.services.sleep_note."""
import dataclasses
import unittest
from dataclasses import dataclass

from pavlusha.services.sleep_note import SleepNote, format_sleep_note


@dataclass(frozen=True)
class Entry:
    turn_id: int
    role: str
    text: str
    offset: int = 0


def candidates():
    return {
        "H1": {"id": "hyp-1", "version": 2, "title": "[Hypothesis] first idea", "content": "old body"},
        "H2": {"id": "hyp-2", "version": 1, "title": "[Предположение] вторая", "content": "старое"},
    }


def entries():
    return (
        Entry(1, "user", "The meeting moved to Tuesday morning."),
        Entry(1, "assistant", "Noted, Tuesday morning."),
        Entry(2, "user", "I prefer tea over coffee."),
    )


def fact(**kw):
    raw = {"kind": "Fact", "title": "meeting day", "content": "Meeting is Tuesday.", "basis": "User said so."}
    raw.update(kw)
    return raw


def call(raw, **kw):
    args = {"candidates": candidates(), "entries": entries(), "partial": False}
    args.update(kw)
    return format_sleep_note(raw, **args)


class SleepNoteTests(unittest.TestCase):
    def assertInvalid(self, raw, **kw):
        with self.assertRaises(ValueError) as cm:
            call(raw, **kw)
        self.assertEqual(str(cm.exception), "Invalid sleep note")
        return cm.exception

    def test_fact_en_formatting_and_no_refutes(self):
        note = call(fact(checks="Checked calendar.", counterevidence="Old note said Monday."))
        self.assertEqual(note.title, "[Fact] meeting day")
        self.assertIn("Content: Meeting is Tuesday.", note.content)
        self.assertIn("Basis: User said so.", note.content)
        self.assertIn("Checks: Checked calendar.", note.content)
        self.assertIn("Contrary evidence: Old note said Monday.", note.content)
        self.assertEqual(note.refutes, ())
        self.assertLessEqual(len(note.title), 256)
        self.assertLessEqual(len(note.content), 4000)

    def test_russian_fact_and_hypothesis(self):
        note = call({"kind": "Факт", "title": "день встречи", "content": "Встреча во вторник.", "basis": "Пользователь сказал."})
        self.assertEqual(note.title, "[Факт] день встречи")
        self.assertIn("Содержание: Встреча во вторник.", note.content)
        hyp = call({"kind": "Предположение", "title": "идея", "content": "Возможно.", "basis": "Наблюдение.", "checks": "Не проверено."})
        self.assertEqual(hyp.title, "[Предположение] идея")
        self.assertIn("Проверки: Не проверено.", hyp.content)

    def test_hypothesis_requires_checks_but_untested_ok(self):
        self.assertInvalid({"kind": "Hypothesis", "title": "idea", "content": "c", "basis": "b"})
        note = call({"kind": "Hypothesis", "title": "idea", "content": "c", "basis": "b", "checks": "Not tested yet."})
        self.assertIn("Checks: Not tested yet.", note.content)

    def test_refutes_none_and_absent(self):
        self.assertEqual(call(fact(refutes="none")).refutes, ())
        self.assertEqual(call(fact()).refutes, ())

    def test_valid_refutation_resolves_from_candidate_and_includes_quote(self):
        note = call(fact(checks="Re-checked.", refutes="H1", evidence_quote="meeting moved to Tuesday"))
        self.assertEqual(note.refutes, ("hyp-1", 2))
        self.assertIn("Correction:", note.content)
        self.assertIn("meeting moved to Tuesday", note.content)
        self.assertIn("[Hypothesis] first idea", note.content)
        self.assertNotIn("H1", note.content)

    def test_refutation_russian(self):
        note = call({"kind": "Факт", "title": "исправление", "content": "Исправлено.", "basis": "Цитата.", "checks": "Проверено.", "refutes": "H2", "evidence_quote": "I prefer tea over coffee"})
        self.assertEqual(note.refutes, ("hyp-2", 1))
        self.assertIn("Исправление:", note.content)
        self.assertIn("I prefer tea over coffee", note.content)

    def test_refutation_rejects_hypothesis_missing_checks_partial_unknown(self):
        self.assertInvalid({"kind": "Hypothesis", "title": "x", "content": "c", "basis": "b", "checks": "done", "refutes": "H1", "evidence_quote": "meeting moved to Tuesday"})
        self.assertInvalid(fact(refutes="H1", evidence_quote="meeting moved to Tuesday"))  # no checks
        self.assertInvalid(fact(checks="c", refutes="H1", evidence_quote="meeting moved to Tuesday"), partial=True)
        self.assertInvalid(fact(checks="c", refutes="H3", evidence_quote="meeting moved to Tuesday"))
        self.assertInvalid(fact(checks="c", refutes="H1"))  # no quote
        self.assertInvalid(fact(evidence_quote="meeting moved to Tuesday"))  # quote without refutation

    def test_quote_must_be_exact_single_user_entry(self):
        # Assistant-only text.
        self.assertInvalid(fact(checks="c", refutes="H1", evidence_quote="Noted, Tuesday morning"))
        # Cross-entry concatenation (end of turn 1 + start of turn 2).
        self.assertInvalid(fact(checks="c", refutes="H1", evidence_quote="Tuesday morning. I prefer tea"))
        # Mismatched / case-different / truncated quote.
        self.assertInvalid(fact(checks="c", refutes="H1", evidence_quote="meeting moved to Wednesday"))
        self.assertInvalid(fact(checks="c", refutes="H1", evidence_quote="Meeting moved to Tuesday"))
        self.assertInvalid(fact(checks="c", refutes="H1", evidence_quote="meeting"))  # trivial/short
        # Tool role entry.
        self.assertInvalid(fact(checks="c", refutes="H1", evidence_quote="meeting moved to Tuesday"),
                           entries=(Entry(1, "tool", "The meeting moved to Tuesday morning."),))
        # Partial origin: offset != 0.
        self.assertInvalid(fact(checks="c", refutes="H1", evidence_quote="meeting moved to Tuesday"),
                           entries=(Entry(1, "user", "meeting moved to Tuesday morning.", offset=4),))
        # Dict-shaped entries also work.
        note = call(fact(checks="c", refutes="H1", evidence_quote="meeting moved to Tuesday"),
                    entries=[{"turn_id": 1, "role": "user", "text": "The meeting moved to Tuesday morning.", "offset": 0}])
        self.assertEqual(note.refutes, ("hyp-1", 2))

    def test_kinds_and_extra_fields_and_ids_scope(self):
        for bad in ("fact", "FACT", "Observation", "", 1, None):
            self.assertInvalid(fact(kind=bad))
        for extra in ({"id": "x"}, {"scope": "global"}, {"version": 1}, {"unknown": "x"}):
            self.assertInvalid(fact(**extra))
        for missing in ("kind", "title", "content", "basis"):
            raw = fact(); del raw[missing]; self.assertInvalid(raw)
        self.assertInvalid("not a dict")
        self.assertInvalid(fact(title="[Fact] meeting day"))  # double prefix

    def test_text_validation_no_leakage(self):
        secret = "SECRET-LEAK-VALUE"
        for raw in (fact(title=""), fact(title="   "), fact(title="a\nb"), fact(title="a\x01b"),
                    fact(content=""), fact(basis="\ud800"), fact(content=secret + "\x00")):
            exc = self.assertInvalid(raw)
            self.assertNotIn(secret, str(exc))
        class Sub(str): pass
        self.assertInvalid(fact(title=Sub("meeting day")))
        self.assertInvalid(fact(content=123))

    def test_empty_page_and_disguised_labels(self):
        self.assertInvalid(fact(), entries=())
        for title in ("a\u2028b", "a\u2029b", "  [Fact] duplicate", "!!!"):
            self.assertInvalid(fact(title=title))

    def test_padded_quote_and_placeholder_checks(self):
        self.assertInvalid(fact(checks="Checked", refutes="H1", evidence_quote="abcd    "),
                           entries=(Entry(1, "user", "abcd    more text"),))
        self.assertInvalid(fact(checks="...", refutes="H1", evidence_quote="meeting moved to Tuesday"))

    def test_real_candidate_and_dialogue(self):
        from pavlusha.services.memory_store import MemoryStore
        from pavlusha.services.history_window import HistoryEntry
        store = MemoryStore()
        self.addCleanup(store.close)
        scope = store.scope("one")
        candidate = scope.create("[Предположение] Порт", "Порт 7440")
        rows = {"H1": scope.recent_hypotheses()[0]}
        entry = HistoryEntry(1, "user", "Исправление. Теперь порт 8562.", 0)
        raw = dict(kind="Факт", title="Порт", content="Порт 8562", basis="Поправка",
                   checks="Сверено с сообщением", refutes="H1", evidence_quote="Теперь порт 8562.")
        note = call(raw, candidates=rows, entries=(entry,))
        self.assertEqual(note.refutes, (candidate["id"], 1))
        self.assertEqual(scope.read(candidate["id"]), candidate)
        self.assertEqual(len(scope.browse()), 1)
        self.assertNotIn(candidate["id"], note.content)

    def test_bounds(self):
        self.assertInvalid(fact(title="x" * 250))  # formatted title > 256
        note = call(fact(title="x" * 249))
        self.assertEqual(len(note.title), 256)
        self.assertInvalid(fact(content="x" * 4000, basis="y" * 100))  # total > 4000
        self.assertInvalid(fact(content="x" * 4001))

    def test_candidate_shapes(self):
        bad = candidates(); bad["H4"] = bad.pop("H1"); self.assertInvalid(fact(), candidates=bad)
        bad = candidates(); bad["H1"]["version"] = True; self.assertInvalid(fact(), candidates=bad)
        bad = candidates(); bad["H1"]["version"] = 0; self.assertInvalid(fact(), candidates=bad)
        bad = candidates(); del bad["H1"]["content"]; self.assertInvalid(fact(), candidates=bad)
        bad = candidates(); bad["H1"]["extra"] = "x"; self.assertInvalid(fact(), candidates=bad)
        bad = candidates(); bad["H1"]["title"] = "[Fact] not hypothesis"; self.assertInvalid(fact(), candidates=bad)
        bad = candidates(); bad["H1"]["id"] = ""; self.assertInvalid(fact(), candidates=bad)
        self.assertInvalid(fact(), candidates=[])
        self.assertInvalid(fact(), candidates={"h1": candidates()["H1"]})
        # Empty candidates fine for non-refuting notes.
        self.assertEqual(call(fact(), candidates={}).refutes, ())

    def test_entry_and_partial_shapes(self):
        self.assertInvalid(fact(), partial=1)
        self.assertInvalid(fact(), partial="no")
        self.assertInvalid(fact(), entries="nope")
        self.assertInvalid(fact(), entries=(Entry(1, "user", "hi", offset=True),))
        self.assertInvalid(fact(), entries=(Entry(0, "user", "hi"),))
        self.assertInvalid(fact(), entries=(Entry(1, "system", "hi"),))
        self.assertInvalid(fact(), entries=({"turn_id": 1, "role": "user", "text": "hi"},))
        self.assertInvalid(fact(), entries=(Entry(1, "user", ""),))

    def test_frozen_and_detached(self):
        note = call(fact())
        self.assertIsInstance(note, SleepNote)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            note.title = "changed"
        raw = fact(); cands = candidates()
        note = call(raw, candidates=cands)
        cands["H1"]["id"] = "mutated"
        self.assertEqual(note.refutes, ())

    def test_multiline_body_allowed(self):
        note = call(fact(content="line one\nline two"))
        self.assertIn("line one\nline two", note.content)


if __name__ == "__main__":
    unittest.main()
