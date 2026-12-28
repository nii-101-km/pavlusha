import tempfile
import unittest

from pavlusha.services.core_editor import CoreEditor, GlobalCoreEditor
from pavlusha.services.memory_store import Conflict, MemoryStore


def _len_count(content):
    return len(content)


class CoreEditorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = MemoryStore(self._tmp.name)
        self.addCleanup(self.store.close)

    def _editor(self, scope="alice", **kwargs):
        kwargs.setdefault("limit", 100)
        kwargs.setdefault("count", _len_count)
        return CoreEditor(self.store, scope, **kwargs)

    def _global(self, **kwargs):
        kwargs.setdefault("limit", 100)
        kwargs.setdefault("count", _len_count)
        return GlobalCoreEditor(self.store, **kwargs)

    # -- construction / grants --------------------------------------
    def test_rejects_global_and_bad_scopes(self):
        for bad in ("global", "GLOBAL", " Global", "", "  ", 123, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self._editor(bad)

    def test_strict_bool_grants_and_positive_limit(self):
        for bad in (1, 0, "yes", None):
            with self.assertRaises(ValueError):
                self._editor(allow_publish=bad)
            with self.assertRaises(ValueError):
                self._global(allow_global_publish=bad)
        for bad_limit in (0, -1, True, 1.5, "10", None):
            with self.assertRaises(ValueError):
                self._editor(limit=bad_limit)
        with self.assertRaises(ValueError):
            self._editor(count="not-callable")

    # -- read / prepare / validate / commit --------------------------
    def test_read_initial_and_version_validation(self):
        ed = self._editor()
        self.assertEqual(ed.read(), {"version": 0, "content": ""})
        self.assertEqual(ed.read(0), {"version": 0, "content": ""})
        for bad in (True, -1, 1.0, "0"):
            with self.assertRaises(ValueError):
                ed.read(bad)
        with self.assertRaises(ValueError):
            ed.read(99)

    def test_prepare_metadata_has_no_content_and_commit_publishes(self):
        ed = self._editor(allow_publish=True)
        draft = ed.prepare("hello\nworld", 0)
        self.assertEqual(set(draft), {"draft_id", "valid", "size", "limit", "current", "expected"})
        self.assertNotIn("content", draft)
        self.assertTrue(draft["valid"])
        self.assertEqual((draft["size"], draft["limit"], draft["current"], draft["expected"]), (11, 100, 0, 0))
        self.assertEqual(ed.validate(draft), draft)
        result = ed.commit(draft)
        self.assertEqual(result["version"], 1)
        self.assertEqual(result["current"], 1)
        self.assertNotIn("content", result)
        self.assertEqual(ed.read(), {"version": 1, "content": "hello\nworld"})
        self.assertEqual(ed.read(0), {"version": 0, "content": ""})

    def test_rejects_empty_control_and_non_utf8_content(self):
        ed = self._editor(allow_publish=True)
        for bad in ("", "   ", "a\x00b", "a\x7fb", 123, None, "\ud800"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ed.prepare(bad, 0)
        for bad_expected in (True, -1, 1.0, "0", None):
            with self.assertRaises(ValueError):
                ed.prepare("ok", bad_expected)

    def test_grant_denial_blocks_commit_but_not_reads(self):
        ed = self._editor()  # allow_publish defaults to False
        draft = ed.prepare("secret", 0)
        self.assertTrue(ed.validate(draft)["valid"])
        with self.assertRaises(PermissionError):
            ed.commit(draft)
        self.assertEqual(ed.read(), {"version": 0, "content": ""})
        # Denial does not consume the draft.
        self.assertTrue(ed.validate(draft)["valid"])

    def test_global_grant_denial_and_literal_global_scope(self):
        g = self._global()
        draft = g.prepare("global core", 0)
        with self.assertRaises(PermissionError):
            g.commit(draft)
        granted = self._global(allow_global_publish=True)
        granted.commit(granted.prepare("global core", 0))
        self.assertEqual(self.store.scope("global").core(), {"version": 1, "content": "global core"})
        self.assertEqual(self.store.scope("alice").core(), {"version": 0, "content": ""})

    # -- conflicts ----------------------------------------------------
    def test_stale_conflicting_writers(self):
        first = self._editor(allow_publish=True)
        second = self._editor(allow_publish=True)
        d1 = first.prepare("first", 0)
        d2 = second.prepare("second", 0)
        first.commit(d1)
        self.assertFalse(second.validate(d2)["valid"])
        with self.assertRaises(Conflict):
            second.commit(d2)
        self.assertEqual(self.store.scope("alice").core(), {"version": 1, "content": "first"})

    def test_prepare_with_stale_expected_is_invalid_and_commit_conflicts(self):
        ed = self._editor(allow_publish=True)
        draft = ed.prepare("stale", 5)
        self.assertFalse(draft["valid"])
        with self.assertRaises(Conflict):
            ed.commit(draft)

    # -- count / limit -------------------------------------------------
    def test_malformed_count_results_rejected(self):
        for bad_count in (lambda c: True, lambda c: -1, lambda c: 1.5, lambda c: "3", lambda c: None):
            ed = self._editor(count=bad_count, allow_publish=True)
            with self.assertRaises(ValueError):
                ed.prepare("abc", 0)
        def boom(content):
            raise RuntimeError("boom")
        with self.assertRaises(ValueError):
            self._editor(count=boom).prepare("abc", 0)

    def test_count_revalidated_on_commit(self):
        state = {"size": 3}
        ed = self._editor(count=lambda c: state["size"], allow_publish=True)
        draft = ed.prepare("abc", 0)
        self.assertTrue(draft["valid"])
        state["size"] = 101  # now over the limit of 100
        self.assertFalse(ed.validate(draft)["valid"])
        with self.assertRaises(ValueError):
            ed.commit(draft)
        self.assertEqual(ed.read()["version"], 0)

    def test_over_limit_prepare_invalid_and_commit_rejected(self):
        ed = self._editor(limit=3, allow_publish=True)
        draft = ed.prepare("abcd", 0)
        self.assertFalse(draft["valid"])
        self.assertEqual(draft["size"], 4)
        with self.assertRaises(ValueError):
            ed.commit(draft)
        self.assertEqual(ed.read()["version"], 0)

    # -- draft identity ------------------------------------------------
    def test_superseded_draft_rejected(self):
        ed = self._editor(allow_publish=True)
        old = ed.prepare("old", 0)
        new = ed.prepare("new", 0)
        self.assertNotEqual(old["draft_id"], new["draft_id"])
        with self.assertRaises(ValueError):
            ed.validate(old)
        with self.assertRaises(ValueError):
            ed.commit(old)
        ed.commit(new)
        self.assertEqual(ed.read()["content"], "new")

    def test_unknown_and_other_instance_drafts_rejected(self):
        ed = self._editor(allow_publish=True)
        other = self._editor(allow_publish=True)
        draft = ed.prepare("mine", 0)
        for bad in ({"draft_id": "0" * 32}, "0" * 32, {}, None, 42):
            with self.assertRaises(ValueError):
                ed.validate(bad)
        with self.assertRaises(ValueError):
            other.validate(draft)
        with self.assertRaises(ValueError):
            other.commit(draft)
        # The owning instance is unaffected.
        ed.commit(draft)

    def test_successful_commit_invalidates_draft_replay_rejected(self):
        ed = self._editor(allow_publish=True)
        draft = ed.prepare("once", 0)
        ed.commit(draft)
        with self.assertRaises(ValueError):
            ed.validate(draft)
        with self.assertRaises(ValueError):
            ed.commit(draft)
        self.assertEqual(ed.read()["version"], 1)

    # -- cross-scope ---------------------------------------------------
    def test_cross_scope_isolation(self):
        alice = self._editor("alice", allow_publish=True)
        bob = self._editor("bob", allow_publish=True)
        alice.commit(alice.prepare("alice core", 0))
        self.assertEqual(bob.read(), {"version": 0, "content": ""})
        bob.commit(bob.prepare("bob core", 0))
        self.assertEqual(alice.read()["content"], "alice core")
        self.assertEqual(bob.read()["content"], "bob core")

    # -- pinned epochs --------------------------------------------------
    def test_future_version_never_becomes_a_valid_base(self):
        ed = self._editor(allow_publish=True)
        draft = ed.prepare("future", 1)
        self.assertFalse(draft["valid"])
        self.store.scope("alice").publish("first", 0)
        self.assertFalse(ed.validate(draft)["valid"])
        with self.assertRaises(Conflict):
            ed.commit(draft)
        self.assertEqual(ed.read(), {"version": 1, "content": "first"})

    def test_superseded_during_commit_keeps_replacement(self):
        replacement = []
        def count(content):
            if content == "old" and replace:
                replacement.append(ed.prepare("new", 0))
            return len(content)

        replace = False
        ed = self._editor(count=count, allow_publish=True)
        draft = ed.prepare("old", 0)
        replace = True
        with self.assertRaisesRegex(ValueError, "Superseded"):
            ed.commit(draft)
        self.assertEqual(ed.read()["version"], 0)
        ed.commit(replacement[0])
        self.assertEqual(ed.read()["content"], "new")

    def test_global_pin_survives_reopen(self):
        scope = self.store.scope("alice")
        initial = scope.pinned_cores("session", 0)
        ed = self._global(allow_global_publish=True)
        ed.commit(ed.prepare("shared", 0))
        other = MemoryStore(self._tmp.name)
        self.addCleanup(other.close)
        reopened = other.scope("alice")
        self.assertEqual(reopened.pinned_cores("session", 0), initial)
        self.assertEqual(reopened.pinned_cores("session", 1)[0]["content"], "shared")

    def test_pinned_epoch_stability(self):
        scope = self.store.scope("alice")
        scope.publish("v1", 0)
        pinned = scope.pinned_cores("session-1", 0)
        self.assertEqual(pinned[1], {"version": 1, "content": "v1"})
        ed = self._editor(allow_publish=True)
        ed.commit(ed.prepare("v2", 1))
        # Existing epoch still returns the frozen revisions.
        self.assertEqual(scope.pinned_cores("session-1", 0), pinned)
        # A new epoch sees the new core.
        self.assertEqual(scope.pinned_cores("session-1", 1)[1], {"version": 2, "content": "v2"})


if __name__ == "__main__":
    unittest.main()
