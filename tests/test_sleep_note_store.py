"""Synthetic unittest coverage for pavlusha.services.sleep_note_store."""
import sqlite3
import unittest
from unittest import mock

from pavlusha.services.memory_store import Conflict, MemoryStore
from pavlusha.services.sleep_note import SleepNote
from pavlusha.services.sleep_note_store import persist_sleep_note

SCOPE = "chat:one"
SOURCE = "host:batch-1"


def fact_note(refutes=(), title="[Fact] corrected", content="Corrected body."):
    return SleepNote(title=title, content=content, refutes=refutes)


class PersistSleepNoteTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.close)
        self.scope = self.store.scope(SCOPE)

    def hyp(self, suffix="idea", content="body", **kw):
        return self.scope.create(f"[Hypothesis] {suffix}", content, **kw)

    def audit(self):
        return [tuple(r) for r in self.store._db.execute(
            "SELECT action, note_id, revision FROM audit_log ORDER BY seq")]

    def count(self, scope=None):
        return self.store._db.execute(
            "SELECT COUNT(*) FROM revisions WHERE scope=?",
            ((scope or self.scope).name,)).fetchone()[0]

    def persist(self, note, **kw):
        args = {"source": SOURCE, "allow_note_write": True}
        args.update(kw)
        return persist_sleep_note(self.store, SCOPE, note, **args)

    # -- plain creation / grants -------------------------------------
    def test_plain_create_minimal_return_and_source(self):
        result = self.persist(fact_note())
        self.assertEqual(set(result), {"id", "version"})
        self.assertEqual(result["version"], 1)
        row = self.scope.read(result["id"])
        self.assertEqual(row["sources"], [SOURCE])
        self.assertEqual(row["title"], "[Fact] corrected")
        self.assertFalse(row["archived"])

    def test_default_and_nonbool_grants_denied_without_writes(self):
        note = fact_note()
        with self.assertRaises(ValueError):
            persist_sleep_note(self.store, SCOPE, note, source=SOURCE)
        for bad in (1, 0, "true", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.persist(note, allow_note_write=bad)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.audit(), [])

    def test_refutation_requires_separate_grant(self):
        h = self.hyp()
        note = fact_note(refutes=(h["id"], h["version"]))
        with self.assertRaises(ValueError):
            self.persist(note)  # allow_refutation defaults False
        with self.assertRaises(ValueError):
            self.persist(note, allow_refutation=1)
        self.assertEqual(self.count(), 1)  # only the hypothesis
        self.assertEqual(self.audit(), [])

    def test_invalid_note_and_source_no_leakage(self):
        secret = "SECRET-TITLE-XYZ"
        for bad_note in ({"title": secret}, "nope", SleepNote(title=secret, content="x" * 4001),
                         SleepNote(title="[Hypothesis] h", content="c", refutes=("x", 1)),
                         SleepNote(title="[Fact] f", content="c", refutes=("x",)),
                         SleepNote(title="[Fact] f", content="c", refutes=("x", True)),
                         SleepNote(title="[Fact] f", content="c", refutes=("x", 0))):
            with self.subTest(bad=type(bad_note)), self.assertRaises(ValueError) as cm:
                self.persist(bad_note)
            self.assertNotIn(secret, str(cm.exception))
        for bad_source in ("", "   ", "x" * 257, 42, "bad\x00source"):
            with self.subTest(bad=bad_source), self.assertRaises(ValueError) as cm:
                self.persist(fact_note(), source=bad_source)
            self.assertNotIn("bad", str(cm.exception)) if isinstance(bad_source, str) else None
        self.assertEqual(self.count(), 0)

    def test_global_scope_rejected(self):
        for name in ("global", "GLOBAL", "Global"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                persist_sleep_note(self.store, name, fact_note(), source=SOURCE, allow_note_write=True)
        self.assertEqual(self.count(), 0)

    # -- refutation eligibility --------------------------------------
    def test_refutation_success_links_and_archives(self):
        h = self.hyp()
        result = self.persist(fact_note(refutes=(h["id"], 1)), allow_refutation=True)
        new = self.scope.read(result["id"])
        self.assertEqual(new["links"], [h["id"]])
        self.assertEqual(new["sources"], [SOURCE])
        old = self.scope.read(h["id"])
        self.assertEqual(old["links"], [result["id"]])
        self.assertTrue(old["archived"])
        self.assertEqual(old["version"], 3)  # link then archive
        self.assertEqual(self.ids(), [])

    def ids(self):
        return [r["id"] for r in self.scope.recent_hypotheses()]

    def test_stale_version_conflict_no_writes(self):
        h = self.hyp()
        self.scope.update(h["id"], 1, content="changed")  # now v2
        with self.assertRaises(Conflict) as cm:
            self.persist(fact_note(refutes=(h["id"], 1)), allow_refutation=True)
        self.assertNotIn("idea", str(cm.exception))
        self.assertEqual(self.count(), 2)  # two revisions of hypothesis only
        self.assertEqual(self.audit(), [])

    def test_foreign_scope_conflict(self):
        other = self.store.scope("chat:two")
        h = other.create("[Hypothesis] theirs", "body")
        with self.assertRaises(Conflict):
            self.persist(fact_note(refutes=(h["id"], h["version"])), allow_refutation=True)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.count(other), 1)

    def test_archived_child_excludes_hypothesis(self):
        h = self.hyp()
        child = self.scope.create("child", "x", parent_id=h["id"])
        self.scope.update(child["id"], 1, archived=True)
        self.assertEqual(self.ids(), [])
        with self.assertRaises(Conflict):
            self.persist(fact_note(refutes=(h["id"], 1)), allow_refutation=True)
        self.assertEqual(self.count(), 3)  # hyp + 2 child revisions

    def test_moved_and_ineligible_targets_conflict(self):
        parent = self.scope.create("parent", "x")
        h = self.hyp()
        self.scope.update(h["id"], 1, parent_id=parent["id"])  # moved, now v2
        with self.assertRaises(Conflict):
            self.persist(fact_note(refutes=(h["id"], 2)), allow_refutation=True)
        fact = self.scope.create("[Fact] plain", "body")
        with self.assertRaises(Conflict):
            self.persist(fact_note(refutes=(fact["id"], 1)), allow_refutation=True)

    def test_third_of_three_hypotheses_still_eligible(self):
        made = [self.hyp(f"h{i}") for i in range(3)]
        self.assertEqual(self.ids(), [m["id"] for m in reversed(made)])
        oldest = made[0]
        result = self.persist(fact_note(refutes=(oldest["id"], 1)), allow_refutation=True)
        self.assertTrue(self.scope.read(oldest["id"])["archived"])
        self.assertEqual(set(self.ids()), {made[1]["id"], made[2]["id"]})
        self.assertEqual(result["version"], 1)

    def test_existing_links_preserved(self):
        a = self.scope.create("a", "x")
        b = self.scope.create("b", "x")
        h = self.hyp(links=[a["id"], b["id"]])
        result = self.persist(fact_note(refutes=(h["id"], 1)), allow_refutation=True)
        self.assertEqual(self.scope.read(h["id"])["links"], [a["id"], b["id"], result["id"]])

    def test_russian_fact_refutes_russian_hypothesis(self):
        h = self.scope.create("[Предположение] идея", "тело")
        note = SleepNote(title="[Факт] исправление", content="Исправлено.", refutes=(h["id"], 1))
        result = self.persist(note, allow_refutation=True)
        self.assertTrue(self.scope.read(h["id"])["archived"])
        self.assertEqual(self.scope.read(result["id"])["links"], [h["id"]])

    # -- audit / rollback --------------------------------------------
    def test_audit_rows_for_refutation(self):
        h = self.hyp()
        result = self.persist(fact_note(refutes=(h["id"], 1)), allow_refutation=True)
        self.assertEqual(self.audit(), [
            ("memory_create", result["id"], 1),
            ("memory_link", h["id"], 2),
            ("memory_archive", h["id"], 3),
        ])

    def test_failure_after_create_rolls_back_everything(self):
        h = self.hyp()
        real = __import__("pavlusha.services.sleep_note_store", fromlist=["NoteEditor"]).NoteEditor.invoke
        calls = {"n": 0}
        def flaky(self_editor, name, args):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("injected failure")
            return real(self_editor, name, args)
        with mock.patch("pavlusha.services.sleep_note_store.NoteEditor.invoke", flaky):
            with self.assertRaises(RuntimeError):
                self.persist(fact_note(refutes=(h["id"], 1)), allow_refutation=True)
        self.assertEqual(self.count(), 1)  # only hypothesis v1
        self.assertEqual(self.audit(), [])
        self.assertEqual(self.ids(), [h["id"]])

    def test_archive_failure_rolls_back_links_fact_and_audit(self):
        h = self.hyp()
        self.store._db.execute(
            "CREATE TRIGGER skip_archive BEFORE INSERT ON revisions WHEN NEW.archived = 1 "
            "BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaises(Conflict):
            self.persist(fact_note((h["id"], 1)), allow_refutation=True)
        self.assertEqual(self.scope.read(h["id"]), h)
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.audit(), [])

    def test_modified_body_cannot_be_accepted(self):
        self.store._db.execute(
            "CREATE TRIGGER alter_body AFTER INSERT ON revisions BEGIN "
            "UPDATE revisions SET content='changed' WHERE id=NEW.id; END")
        with self.assertRaises(Conflict):
            self.persist(fact_note())
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.audit(), [])

    def test_storage_failure_is_not_a_version_conflict(self):
        with mock.patch.object(type(self.scope), "read", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                self.persist(fact_note())
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.audit(), [])

    def test_outer_rollback_undoes_persist(self):
        h = self.hyp()
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                self.persist(fact_note(refutes=(h["id"], 1)), allow_refutation=True)
                raise RuntimeError("outer rollback")
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.audit(), [])
        self.assertEqual(self.ids(), [h["id"]])

    def test_outer_rollback_undoes_plain_create(self):
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                self.persist(fact_note())
                raise RuntimeError("outer rollback")
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.audit(), [])


if __name__ == "__main__":
    unittest.main()
