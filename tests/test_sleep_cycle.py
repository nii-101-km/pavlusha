"""Stdlib tests for pavlusha.services.sleep_cycle (synthetic data only)."""
import copy
import json
import tempfile
import unittest
from unittest.mock import patch
from dataclasses import FrozenInstanceError

from pavlusha.services.history_window import HistoryCursor
from pavlusha.services.memory_store import Conflict, MemoryStore
from pavlusha.services.sleep_cycle import SleepCycleStatus, run_sleep_once
from pavlusha.services.sleep_proposal import SleepProposalCancelled, SleepProposalError

SECRET = "SECRET-CYCLE-7d2"


def rec(turn_id, user=None, reply=None):
    return {"turn_id": turn_id, "user": user, "reply": reply,
            "response": {"content": SECRET}, "messages": [{"content": SECRET}],
            "result": {"value": SECRET}}


class FakeSession:
    def __init__(self, records, session_id="sess-1"):
        self.session_id = session_id
        self._records = copy.deepcopy(records)
        self.calls = []
        self.on_read = None

    @property
    def committed_turn_id(self):
        return self._records[-1]["turn_id"] if self._records else 0

    def read_history(self, after=0, *, limit=None):
        self.calls.append((after, limit))
        if self.on_read is not None:
            self.on_read()
        rows = [r for r in self._records if r["turn_id"] > after]
        return copy.deepcopy(rows if limit is None else rows[:limit])


class Turn:
    def __init__(self, content, finish_reason="stop", tool_calls=None):
        self.content = content
        self.finish_reason = finish_reason
        self.tool_calls = tool_calls


class FakeModel:
    """Returns queued turns; on_call runs during the provider call."""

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


def run(model, store, session, **kw):
    kw.setdefault("core_limit", 1000)
    kw.setdefault("allow_publish", True)
    return run_sleep_once(model, store, "alice", session, **kw)


class SleepCycleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = MemoryStore(self._tmp.name)
        self.addCleanup(self.store.close)
        self.scope = self.store.scope("alice")

    def cursor(self):
        return self.scope.history_cursor("sess-1")

    def test_publish_happy_path_one_page(self):
        session, model = FakeSession([rec(1, user="hello", reply="hi")]), FakeModel()
        status = run(model, self.store, session)
        self.assertEqual(status, SleepCycleStatus(status="published", end=True))
        self.assertEqual(self.scope.core(), {"version": 1, "content": "New core."})
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 1, 0))
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(len(session.calls), 1)
        with self.assertRaises(FrozenInstanceError):
            status.end = False
        self.assertEqual(set(vars(status)), {"status", "end"})

    def test_idle_no_progress(self):
        model = FakeModel()
        status = run(model, self.store, FakeSession([]))
        self.assertEqual(status, SleepCycleStatus(status="idle", end=True))
        self.assertEqual(model.calls, [])
        self.assertEqual(self.scope.core(), {"version": 0, "content": ""})

    def test_allow_publish_gate_before_any_read_or_model(self):
        for bad in (False, 1, "yes", None):
            with self.subTest(bad=bad):
                session, model = FakeSession([rec(1)]), FakeModel()  # tool-only page
                with self.assertRaises(ValueError):
                    run(model, self.store, session, allow_publish=bad)
                self.assertEqual(session.calls, [])
                self.assertEqual(model.calls, [])
                self.assertEqual(self.cursor(), HistoryCursor("sess-1", 0, 0))

    def test_hidden_only_page_advances_without_request(self):
        session, model = FakeSession([rec(1), rec(2, user="real")]), FakeModel()
        status = run(model, self.store, session, max_steps=1)
        self.assertEqual(status, SleepCycleStatus(status="advanced", end=False))
        self.assertEqual(model.calls, [])
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 1, 0))
        status2 = run(model, self.store, session, max_steps=1)
        self.assertEqual(status2.status, "published")
        self.assertEqual(len(model.calls), 1)

    def test_unchanged_empty_and_identical_advance_only(self):
        self.scope.publish("Old", 0)
        for sid, content in (("empty", '{"core":""}'), ("same", '{"core":"Old"}')):
            with self.subTest(content=content):
                session = FakeSession([rec(1, user="hi")], session_id=sid)
                status = run(FakeModel([Turn(content)]), self.store, session)
                self.assertEqual(status.status, "advanced")
                self.assertEqual(self.scope.core(), {"version": 1, "content": "Old"})
                self.assertEqual(self.scope.history_cursor(sid), HistoryCursor(sid, 1, 0))

    def test_cancel_between_proposal_and_apply(self):
        cancelled = []
        def propose(*args, **kwargs):
            cancelled.append(True)
            return "must not publish"
        with patch("pavlusha.services.sleep_cycle.propose_core", propose):
            with self.assertRaises(SleepProposalCancelled):
                run(FakeModel(), self.store, FakeSession([rec(1, user="hi")]),
                    should_cancel=lambda: bool(cancelled))
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 0, 0))
        self.assertEqual(self.scope.core()["version"], 0)

    def test_lost_reply_after_commit_does_not_repeat_inference(self):
        from pavlusha.services.sleep_batch import SleepBatchCoordinator
        apply = SleepBatchCoordinator.apply
        def lose_reply(*args, **kwargs):
            apply(*args, **kwargs)
            raise OSError("lost reply")
        session, model = FakeSession([rec(1, user="hi")]), FakeModel()
        with patch.object(SleepBatchCoordinator, "apply", lose_reply):
            with self.assertRaisesRegex(OSError, "lost reply"):
                run(model, self.store, session)
        self.assertEqual(run(model, self.store, session).status, "idle")
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(self.scope.core()["version"], 1)

    def test_duplicate_replay_prevention_on_second_run(self):
        session, model = FakeSession([rec(1, user="hi")]), FakeModel()
        self.assertEqual(run(model, self.store, session).status, "published")
        self.assertEqual(run(model, self.store, session).status, "idle")
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(self.scope.core()["version"], 1)

    def test_partial_continuation_no_duplication(self):
        text = "hello world"
        session = FakeSession([rec(1, user=text)])
        model = FakeModel([Turn('{"core":"core-one."}'), Turn('{"core":"core-two."}'), Turn('{"core":"core-three."}')])
        statuses = []
        for _ in range(5):
            status = run(model, self.store, session, max_chars=5)
            statuses.append(status)
            if status.end:
                break
        else:
            self.fail("did not reach end")
        self.assertFalse(statuses[0].end)
        self.assertTrue(statuses[-1].end)
        self.assertEqual(len(statuses), 3)
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 1, 0))
        self.assertEqual(self.scope.core(), {"version": 3, "content": "core-three."})
        seen = []
        for messages, _on_delta, _opts in model.calls:
            payload = json.loads(messages[1]["content"])
            seen.extend(e["text"] for e in payload["entries"])
        self.assertEqual("".join(seen), text)

    def test_concurrent_manual_edit_during_inference(self):
        session = FakeSession([rec(1, user="hi")])
        edited = []

        def edit_once():
            if not edited:
                edited.append(True)
                self.scope.publish("external", 0)

        model = FakeModel(on_call=edit_once)
        with self.assertRaises(Conflict):
            run(model, self.store, session)
        self.assertEqual(self.scope.core(), {"version": 1, "content": "external"})
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 0, 0))
        # Pending was discarded: a fresh run can prepare and publish.
        self.assertEqual(run(model, self.store, session).status, "published")
        self.assertEqual(self.scope.core()["version"], 2)

    def test_cancellation_before_prepare(self):
        session, model = FakeSession([rec(1, user="hi")]), FakeModel()
        with self.assertRaises(SleepProposalCancelled):
            run(model, self.store, session, should_cancel=lambda: True)
        self.assertEqual(session.calls, [])
        self.assertEqual(model.calls, [])

    def test_cancellation_after_prepare(self):
        state = {"cancel": False}
        session = FakeSession([rec(1, user="hi")])
        session.on_read = lambda: state.__setitem__("cancel", True)
        model = FakeModel()
        with self.assertRaises(SleepProposalCancelled):
            run(model, self.store, session, should_cancel=lambda: state["cancel"])
        self.assertEqual(model.calls, [])
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 0, 0))
        # Pending discarded: retrying without cancellation succeeds.
        session.on_read = None
        self.assertEqual(run(model, self.store, session).status, "published")

    def test_cancellation_during_proposal(self):
        state = {"cancel": False}
        model = FakeModel(on_call=lambda: state.__setitem__("cancel", True))
        with self.assertRaises(SleepProposalCancelled):
            run(model, self.store, FakeSession([rec(1, user="hi")]),
                should_cancel=lambda: state["cancel"])
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 0, 0))
        self.assertEqual(self.scope.core()["version"], 0)

    def test_malformed_output_discards_without_advancing(self):
        session = FakeSession([rec(1, user="hi")])
        with self.assertRaises(SleepProposalError):
            run(FakeModel([Turn("not json")]), self.store, session)
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 0, 0))
        self.assertEqual(self.scope.core()["version"], 0)
        self.assertEqual(run(FakeModel(), self.store, session).status, "published")

    def test_provider_error_propagates_unchanged(self):
        boom = RuntimeError("provider boom")
        with self.assertRaises(RuntimeError) as ctx:
            run(FakeModel(error=boom), self.store, FakeSession([rec(1, user="hi")]))
        self.assertIs(ctx.exception, boom)
        self.assertEqual(self.cursor(), HistoryCursor("sess-1", 0, 0))

    def test_no_transaction_across_provider(self):
        def assert_no_transaction():
            self.assertFalse(self.store._db.in_transaction)

        model = FakeModel(on_call=assert_no_transaction)
        self.assertEqual(run(model, self.store, FakeSession([rec(1, user="hi")])).status, "published")

    def test_global_scope_rejected(self):
        with self.assertRaises(ValueError):
            run_sleep_once(FakeModel(), self.store, "global", FakeSession([rec(1, user="hi")]),
                           core_limit=1000, allow_publish=True)


if __name__ == "__main__":
    unittest.main()
