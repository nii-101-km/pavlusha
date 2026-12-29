"""Stdlib tests for pavlusha_web.dialog_sleep (synthetic data only)."""
import tempfile
import unittest
from unittest.mock import patch

from pavlusha.services.memory_store import MemoryStore
from pavlusha.services.sleep_cycle import SleepCycleStatus
from pavlusha.services.sleep_proposal import SleepProposalCancelled
from pavlusha_web.dialog_cores import dialog_scope
from pavlusha_web.dialog_sleep import DialogHistory, run_dialog_sleep

DIALOG_ID = "a" * 32
OTHER_ID = "b" * 32
RUN1 = "1" * 32
RUN2 = "2" * 32
RUN3 = "3" * 32


def msg(role, text, run_id, **extra):
    return {"role": role, "text": text, "run_id": run_id, **extra}


def messages():
    return [
        msg("user", "hello", RUN1, draft="ignored", tool="ignored"),
        msg("clarification", "clarify", RUN1),
        msg("assistant", "hi", RUN1),
        msg("user", "second", RUN2),
        msg("assistant", "reply2", RUN2),
        msg("user", "unanswered", RUN3),  # trailing, skipped
    ]


class Turn:
    def __init__(self, content):
        self.content = content
        self.finish_reason = "stop"
        self.tool_calls = None


class FakeModel:
    def __init__(self, turns=None):
        self.turns = list(turns) if turns is not None else [Turn('{"core":"New core."}')]
        self.calls = []

    def worker_completion(self, messages, *, on_delta=None, should_cancel=None, **options):
        self.calls.append((messages, options))
        return self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]


class DialogHistoryTests(unittest.TestCase):
    def test_turns_clarifications_and_unanswered_skip(self):
        h = DialogHistory(DIALOG_ID, messages())
        self.assertEqual(h.session_id, "web-dialog:" + DIALOG_ID)
        self.assertEqual(h.committed_turn_id, 2)
        self.assertEqual(h.read_history(), [
            {"turn_id": 1, "user": "hello\nclarify", "reply": "hi"},
            {"turn_id": 2, "user": "second", "reply": "reply2"},
        ])

    def test_snapshot_isolated_and_fresh_dicts(self):
        src = messages()
        h = DialogHistory(DIALOG_ID, src)
        src[0]["text"] = "mutated"
        src.append(msg("user", "x", "4" * 32))
        first = h.read_history()
        first[0]["user"] = "mutated"
        self.assertEqual(h.read_history()[0]["user"], "hello\nclarify")
        self.assertEqual(h.committed_turn_id, 2)
        with self.assertRaises(AttributeError):
            h.session_id = "other"

    def test_cursor_repeat_and_limit(self):
        h = DialogHistory(DIALOG_ID, messages())
        self.assertEqual(h.read_history(after=1), h.read_history(after=1))
        self.assertEqual(h.read_history(after=1, limit=1)[0]["turn_id"], 2)
        self.assertEqual(h.read_history(after=2), [])
        for bad_after in (-1, 3, True, 1.0, "1"):
            with self.subTest(after=bad_after):
                with self.assertRaises(ValueError):
                    h.read_history(after=bad_after)
        for bad_limit in (-1, True, 1.5):
            with self.subTest(limit=bad_limit):
                with self.assertRaises(ValueError):
                    h.read_history(limit=bad_limit)

    def test_malformed(self):
        bad_cases = [
            [msg("assistant", "hi", RUN1)],  # assistant first
            [msg("user", "hi", RUN1), msg("assistant", "hi", RUN2)],  # cross-run
            [msg("user", "hi", RUN1), msg("clarification", "hi", RUN2)],
            [msg("user", "hi", RUN1), msg("user", "hi", RUN1)],
            [msg("user", "hi", RUN1), msg("assistant", "hi", RUN1),
             msg("assistant", "again", RUN1)],  # repeated assistant
            [msg("user", "hi", RUN1), msg("assistant", "hi", RUN1),
             msg("user", "hi", RUN1)],  # repeated run
            [msg("system", "hi", RUN1)],  # unknown role
            [msg("user", "", RUN1)],  # empty text
            [msg("user", "   ", RUN1)],  # blank text
            [msg("user", "hi", "A" * 32)],  # uppercase run id
            [msg("user", "hi", "short")],
            [{"role": "user", "text": "hi"}],  # missing run_id
            ["not-a-dict"],
            "not-a-list",
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    DialogHistory(DIALOG_ID, bad)
        for bad_id in ("A" * 32, "short", 123, None):
            with self.subTest(dialog_id=bad_id):
                with self.assertRaises(ValueError):
                    DialogHistory(bad_id, [])


class RunDialogSleepTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = MemoryStore(self._tmp.name)
        self.addCleanup(self.store.close)

    def row(self, **overrides):
        row = {"id": DIALOG_ID, "archived": False, "state": "done",
               "settings": {"core_store_id": self.store.store_id},
               "messages": messages()}
        row.update(overrides)
        return row

    def test_happy_path_real_store_and_model(self):
        model = FakeModel()
        status = run_dialog_sleep(model, self.store, self.row(), allow_publish=True)
        self.assertEqual(status, SleepCycleStatus(status="published", end=True))
        self.assertEqual(self.store.scope(dialog_scope(DIALOG_ID)).core(),
                         {"version": 1, "content": "New core."})
        self.assertEqual(len(model.calls), 1)

    def test_second_run_no_duplicate(self):
        model = FakeModel()
        run_dialog_sleep(model, self.store, self.row(), allow_publish=True)
        status = run_dialog_sleep(model, self.store, self.row(), allow_publish=True)
        self.assertEqual(status.status, "idle")
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(self.store.scope(dialog_scope(DIALOG_ID)).core()["version"], 1)

    def test_isolation_other_dialog_untouched(self):
        run_dialog_sleep(FakeModel(), self.store, self.row(), allow_publish=True)
        self.assertEqual(self.store.scope(dialog_scope(OTHER_ID)).core(),
                         {"version": 0, "content": ""})

    def test_delegation_arguments(self):
        sentinel = SleepCycleStatus(status="published", end=True)
        cancel = lambda: False
        with patch("pavlusha_web.dialog_sleep.run_sleep_once", return_value=sentinel) as fake:
            result = run_dialog_sleep(FakeModel(), self.store, self.row(),
                                      allow_publish=True, should_cancel=cancel)
        self.assertIs(result, sentinel)
        self.assertEqual(fake.call_count, 1)
        args, kwargs = fake.call_args
        self.assertEqual(args[2], dialog_scope(DIALOG_ID))
        self.assertIsInstance(args[3], DialogHistory)
        self.assertEqual(kwargs, {"core_limit": 8192, "allow_publish": True,
                                  "should_cancel": cancel})

    def test_denied_requests_never_delegate(self):
        bad_rows = [
            self.row(archived=True), self.row(archived=0), self.row(state="running"),
            self.row(state=None), self.row(id="A" * 32),
            self.row(settings={"core_store_id": "other"}),
            self.row(settings={}), self.row(settings=None),
            self.row(messages=[msg("assistant", "hi", RUN1)]),
        ]
        for bad in bad_rows:
            with self.subTest(bad=bad):
                with patch("pavlusha_web.dialog_sleep.run_sleep_once") as fake:
                    with self.assertRaises(ValueError):
                        run_dialog_sleep(FakeModel(), self.store, bad, allow_publish=True)
                fake.assert_not_called()
        for bad_publish in (False, 1, "yes", None):
            with self.subTest(allow_publish=bad_publish):
                with patch("pavlusha_web.dialog_sleep.run_sleep_once") as fake:
                    with self.assertRaises(ValueError):
                        run_dialog_sleep(FakeModel(), self.store, self.row(),
                                         allow_publish=bad_publish)
                fake.assert_not_called()
        with patch("pavlusha_web.dialog_sleep.run_sleep_once") as fake:
            with self.assertRaises(ValueError):
                run_dialog_sleep(FakeModel(), self.store, self.row(),
                                 allow_publish=True, should_cancel=True)
        fake.assert_not_called()

    def test_cancellation(self):
        model = FakeModel()
        with self.assertRaises(SleepProposalCancelled):
            run_dialog_sleep(model, self.store, self.row(), allow_publish=True,
                             should_cancel=lambda: True)
        self.assertEqual(self.store.scope(dialog_scope(DIALOG_ID)).core(),
                         {"version": 0, "content": ""})


if __name__ == "__main__":
    unittest.main()
