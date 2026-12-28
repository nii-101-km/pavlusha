"""Synthetic SQLite coverage for Scope.recent_hypotheses()."""
import unittest

from pavlusha.services.memory_store import MemoryStore


class RecentHypothesesTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.close)
        self.scope = self.store.scope("chat:one")

    def hyp(self, suffix="idea", content="body", **kw):
        return self.scope.create(f"[Hypothesis] {suffix}", content, **kw)

    def ids(self, scope=None):
        return [r["id"] for r in (scope or self.scope).recent_hypotheses()]

    def test_global_rejected_including_case_variants(self):
        for name in ("global", "GLOBAL", "Global", "gLoBaL"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.store.scope(name).recent_hypotheses()
        # Individual scopes, even similar names, are allowed.
        self.assertEqual(self.store.scope("globalish").recent_hypotheses(), [])
        self.assertEqual(self.store.scope(" global").recent_hypotheses(), [])

    def test_basic_shape_detached_and_read_only(self):
        h = self.hyp("first", "evidence")
        before = self.scope.versions(h["id"])
        result = self.scope.recent_hypotheses()
        self.assertEqual(result, [{"id": h["id"], "version": 1,
                                  "title": "[Hypothesis] first", "content": "evidence"}])
        self.assertEqual(set(result[0]), {"id", "version", "title", "content"})
        result[0]["title"] = "mutated"; result.append({"id": "x"})
        self.assertEqual(self.scope.recent_hypotheses()[0]["title"], "[Hypothesis] first")
        self.assertEqual(self.scope.versions(h["id"]), before)

    def test_at_most_three_newest_first(self):
        made = [self.hyp(f"h{i}", f"body{i}") for i in range(5)]
        self.assertEqual(self.ids(), [m["id"] for m in reversed(made[-3:])])

    def test_id_tie_breaker_on_equal_updated_at(self):
        a, b = self.hyp("a"), self.hyp("b")
        # Force identical updated_at on the current revisions.
        self.store._db.execute(
            "UPDATE revisions SET updated_at=1000 WHERE scope=? AND id IN (?,?) AND version=1",
            (self.scope.name, a["id"], b["id"]))
        self.assertEqual(self.ids(), sorted([a["id"], b["id"]], reverse=True))

    def test_version_changes_reflected_and_reorder(self):
        a, b = self.hyp("a", "old"), self.hyp("b", "keep")
        self.assertEqual(self.ids(), [b["id"], a["id"]])
        self.scope.update(a["id"], 1, content="new")
        result = self.scope.recent_hypotheses()
        self.assertEqual([r["id"] for r in result], [a["id"], b["id"]])
        self.assertEqual((result[0]["version"], result[0]["content"]), (2, "new"))
        # Losing the prefix removes it; regaining it restores it at v4.
        self.scope.update(a["id"], 2, title="plain")
        self.assertEqual(self.ids(), [b["id"]])
        self.scope.update(a["id"], 3, title="[Hypothesis] a again")
        self.assertEqual(self.ids(), [a["id"], b["id"]])

    def test_deleted_and_archived_excluded(self):
        a, b, c = self.hyp("a"), self.hyp("b"), self.hyp("c")
        self.scope.update(b["id"], 1, archived=True)
        self.scope.delete(c["id"], 1)
        self.assertEqual(self.ids(), [a["id"]])
        self.scope.update(b["id"], 2, archived=False)
        self.assertEqual(self.ids(), [b["id"], a["id"]])

    def test_child_exclusion_active_archived_and_deleted(self):
        parent = self.hyp("parent")
        child = self.scope.create("child", "x", parent_id=parent["id"])
        self.assertEqual(self.ids(), [])
        self.scope.update(child["id"], 1, archived=True)
        self.assertEqual(self.ids(), [])  # archived child still excludes
        self.scope.delete(child["id"], 2)
        self.assertEqual(self.ids(), [parent["id"]])
        # A hypothesis that is itself a child is not a root candidate.
        self.scope.create("[Hypothesis] nested", "body", parent_id=parent["id"])
        self.assertEqual(self.ids(), [])

    def test_literal_prefixes_and_meaningful_parts(self):
        good = [
            self.hyp("100%_literal", "body"),
            self.scope.create("[Предположение] идея", "тело"),
            self.hyp("  spaced", "body"),  # extra space is part of suffix
        ]
        bad_titles = [
            "[hypothesis] lower", "[HYPOTHESIS] upper", "[Hypothesis]nospace",
            " [Hypothesis] leading", "[Hypothesis] ", "[Hypothesis]   ",
            "[Hypothesis] !!!", "[предположение] lower", "[Предположение]nospace",
            "[Hypothesis]X", "Hypothesis] no bracket", "[Hypothesis] ",
        ]
        for t in bad_titles:
            self.scope.create(t, "body")
        for content in ("", "   ", "!!!"):
            self.scope.create("[Hypothesis] empty-body", content)
        self.assertEqual(set(self.ids()), {g["id"] for g in good})

    def test_scope_isolation(self):
        other = self.store.scope("chat:two")
        mine = self.hyp("mine", "body")
        other.create("[Hypothesis] theirs", "body")
        self.assertEqual(self.ids(), [mine["id"]])
        self.assertEqual([r["title"] for r in other.recent_hypotheses()],
                         ["[Hypothesis] theirs"])

    def test_content_bound_4000(self):
        ok = self.hyp("ok", "x" * 4000)
        self.hyp("too-long", "x" * 4001)
        self.assertEqual(self.ids(), [ok["id"]])

    def test_ineligible_newer_rows_do_not_displace_valid_candidates(self):
        older = [self.hyp(str(i), "проверка") for i in range(3)]
        for body in ("bad\x00text", "bad\x80text", "x" * 32000, "!!!"):
            self.hyp("newer", body)
        self.assertEqual(self.ids(), [n["id"] for n in reversed(older)])

    def test_title_bound_256(self):
        prefix = "[Hypothesis] "
        ok = self.scope.create(prefix + "a" * (256 - len(prefix)), "body")
        # _append rejects >256 via API, so insert an over-long current
        # revision directly to prove the read-side bound.
        self.store._db.execute(
            "INSERT INTO revisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.scope.name, "f" * 32, 1, None, prefix + "a" * (257 - len(prefix)),
             "body", 0, 0, "[]", "[]", 1, 999999))
        self.assertEqual(self.ids(), [ok["id"]])

    def test_non_hypothesis_and_empty_scope(self):
        self.assertEqual(self.scope.recent_hypotheses(), [])
        self.scope.create("ordinary", "body")
        self.assertEqual(self.scope.recent_hypotheses(), [])


if __name__ == "__main__":
    unittest.main()
