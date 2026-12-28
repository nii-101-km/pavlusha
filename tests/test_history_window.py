"""Stdlib tests for pavlusha.services.history_window using fake sessions."""
import copy
import unittest

from pavlusha.services.history_window import (
    HistoryCursor,
    HistoryWindowError,
    read_history_window,
)

SECRET = "SECRET-TOOL-OUTPUT-9f3"

def rec(turn_id, user=None, reply=None, **extra):
    record = {
        "turn_id": turn_id,
        "context_epoch": 0,
        "user": user,
        "response": {"content": "SECRET-RESPONSE", "reasoning_content": "SECRET-REASONING"},
        "action": {"name": "tool"},
        "result": {"value": SECRET},
        "reply": reply,
        "messages": [{"role": "user", "content": SECRET}],
    }
    record.update(extra)
    return record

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

def drain(session, **kw):
    pages, cursor = [], None
    for _ in range(100):
        page = read_history_window(session, cursor=cursor, **kw)
        pages.append(page)
        cursor = page.cursor
        if page.end:
            return pages
    raise AssertionError("did not reach end")

class HistoryWindowTests(unittest.TestCase):
    def test_projects_only_user_and_reply_and_excludes_secrets(self):
        s = FakeSession([rec(1, user="hello"), rec(2, reply="hi there"), rec(3, user="q", reply="a")])
        page = read_history_window(s)
        self.assertEqual([(e.turn_id, e.role, e.text, e.offset) for e in page.entries],
                         [(1, "user", "hello", 0), (2, "assistant", "hi there", 0),
                          (3, "user", "q", 0), (3, "assistant", "a", 1)])
        self.assertTrue(page.end)
        self.assertEqual(page.cursor, HistoryCursor("sess-1", 3, 0))
        self.assertNotIn(SECRET, repr(page))
        self.assertNotIn("SECRET", repr(page))
        self.assertEqual(s.calls, [(0, 3)])

    def test_finish_shape_user_first_reply_after_tool_only_turns(self):
        s = FakeSession([rec(1, user="do it"), rec(2), rec(3), rec(4, reply="done")])
        pages = drain(s, max_steps=2)
        self.assertEqual([e.text for p in pages for e in p.entries], ["do it", "done"])
        self.assertTrue(pages[-1].end)

    def test_tool_only_window_empty_page_with_progress(self):
        s = FakeSession([rec(1), rec(2), rec(3, reply="x")])
        page = read_history_window(s, max_steps=2)
        self.assertEqual(page.entries, ())
        self.assertEqual(page.cursor, HistoryCursor("sess-1", 2, 0))
        self.assertFalse(page.end)
        page2 = read_history_window(s, cursor=page.cursor, max_steps=2)
        self.assertEqual([e.text for e in page2.entries], ["x"])
        self.assertTrue(page2.end)

    def test_char_budget_partial_user_and_reply_no_skip_or_duplicate(self):
        s = FakeSession([rec(1, user="héllo🌍world"), rec(2, reply="reply-xyz")])
        pages = drain(s, max_chars=5, max_steps=8)
        joined = "".join(e.text for p in pages for e in p.entries)
        self.assertEqual(joined, "héllo🌍worldreply-xyz")
        # First page is a partial user slice; resume continues inside it.
        self.assertEqual(pages[0].entries[0].text, "héllo")
        self.assertEqual(pages[0].cursor, HistoryCursor("sess-1", 1, 5))
        self.assertFalse(pages[0].end)
        self.assertTrue(pages[-1].end)

    def test_partial_across_user_then_reply_same_turn(self):
        s = FakeSession([rec(1, user="abcd", reply="efgh")])
        pages = drain(s, max_chars=3)
        self.assertEqual([(e.role, e.text, e.offset) for p in pages for e in p.entries],
                         [("user", "abc", 0), ("user", "d", 3), ("assistant", "ef", 4), ("assistant", "gh", 6)])

    def test_steps_budget_and_end_at_high_water(self):
        s = FakeSession([rec(i, reply=f"r{i}") for i in range(1, 6)])
        pages = drain(s, max_steps=2)
        self.assertEqual([[e.turn_id for e in p.entries] for p in pages], [[1, 2], [3, 4], [5]])
        self.assertTrue(pages[-1].end)
        # At high water: no further query.
        calls = len(s.calls)
        page = read_history_window(s, cursor=pages[-1].cursor)
        self.assertEqual((page.entries, page.end), ((), True))
        self.assertEqual(len(s.calls), calls)

    def test_empty_session_no_query(self):
        s = FakeSession([])
        page = read_history_window(s)
        self.assertEqual((page.entries, page.end, page.cursor), ((), True, HistoryCursor("sess-1", 0, 0)))
        self.assertEqual(s.calls, [])

    def test_cursor_from_other_session_refused(self):
        s = FakeSession([rec(1, user="x")])
        with self.assertRaises(HistoryWindowError):
            read_history_window(s, cursor=HistoryCursor("other", 0, 0))

    def test_invalid_offsets_and_budgets(self):
        s = FakeSession([rec(1, user="abc")])
        with self.assertRaises(HistoryWindowError):
            HistoryCursor("sess-1", 0, 1)  # offset without a turn
        for bad in (HistoryCursor("sess-1", 1, 3), HistoryCursor("sess-1", 1, 99),
                    HistoryCursor("sess-1", 2, 0)):
            with self.assertRaises(HistoryWindowError, msg=repr(bad)):
                read_history_window(s, cursor=bad)
        for kw in ({"max_chars": 0}, {"max_chars": 32001}, {"max_chars": True},
                   {"max_chars": 1.5}, {"max_steps": 0}, {"max_steps": 65},
                   {"max_steps": False}, {"max_steps": "8"}):
            with self.assertRaises(HistoryWindowError, msg=repr(kw)):
                read_history_window(s, **kw)
        # Boundary values are accepted.
        self.assertTrue(read_history_window(s, max_chars=32000, max_steps=64).end)

    def test_gaps_missing_and_malformed_records_no_raw_text_in_error(self):
        cases = [
            [rec(2, user="x")],  # gap at start
            [rec(1, user="x"), rec(3, user="y")],  # gap
            [{k: v for k, v in rec(1, user="x").items() if k != "reply"}],  # missing
            [rec(1, user=123)], [rec(1, reply="\ud800")], [rec(1, reply="")], [rec(1, user=True)],
            [rec(True, user="x")],
        ]
        for records in cases:
            with self.assertRaises(HistoryWindowError) as cm:
                read_history_window(FakeSession(records))
            self.assertNotIn(SECRET, str(cm.exception))
            self.assertNotIn("x", str(cm.exception)) if "x" in str(records) else None
        # Extra fields are ignored, not projected.
        page = read_history_window(FakeSession([rec(1, user="ok", extra=SECRET)]))
        self.assertEqual([e.text for e in page.entries], ["ok"])

    def test_cursor_immutable_and_outputs_detached(self):
        s = FakeSession([rec(1, user="abc")])
        page = read_history_window(s)
        with self.assertRaises(Exception):
            page.cursor.offset = 1
        self.assertIsInstance(page.entries, tuple)
        self.assertEqual(page.entries[0].text, "abc")

    def test_concurrent_append_waits_until_next_snapshot(self):
        class Growing(FakeSession):
            def read_history(self, after, *, limit):
                if not after:
                    self._records.append(rec(2, reply="later"))
                return super().read_history(after, limit=limit)

        session = Growing([rec(1, user="first")])
        first = read_history_window(session)
        self.assertEqual([e.text for e in first.entries], ["first"])
        self.assertTrue(first.end)
        second = read_history_window(session, cursor=first.cursor)
        self.assertEqual([e.text for e in second.entries], ["later"])
        self.assertEqual(session.calls, [(0, 1), (1, 1)])

    def test_session_switch_during_read_rejected(self):
        class Changed(FakeSession):
            def read_history(self, after, *, limit):
                self.session_id = "other"
                return super().read_history(after, limit=limit)

        with self.assertRaises(HistoryWindowError):
            read_history_window(Changed([rec(1, user="other")]))

    def test_default_step_budget(self):
        session = FakeSession([rec(i, user="x") for i in range(1, 11)])
        page = read_history_window(session)
        self.assertEqual(session.calls, [(0, 8)])
        self.assertFalse(page.end)

    def test_never_queries_after_high_water(self):
        s = FakeSession([rec(1, user="abcde")])
        page = read_history_window(s, max_chars=2)
        self.assertEqual(page.cursor, HistoryCursor("sess-1", 1, 2))
        page2 = read_history_window(s, cursor=page.cursor, max_chars=2)
        self.assertEqual(page2.entries[0].text, "cd")
        self.assertTrue(all(after <= 1 for after, _ in s.calls))

if __name__ == "__main__":
    unittest.main()
