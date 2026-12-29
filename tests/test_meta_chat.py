import json
import tempfile
import unittest
from pathlib import Path

from pavcore import ModelModule
from pavcore.types import AgentError, ProviderTurn

from pavlusha.services.memory_store import MemoryStore
from pavlusha_web.meta_chat import run_meta_turn

OTHER = "chat:" + "b" * 32
INDIVIDUAL = "chat:" + "a" * 32
EXPECTED_TOOLS = {"memory_list", "memory_search", "memory_read", "finish"}


class MetaChatTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.db = self.root / "store"
        self.store = MemoryStore(self.db)
        self.addCleanup(self.store.close)
        self.requests = []  # (messages, tool names)
        self.session = self.root / "session"

    def make_model(self, steps):
        requests = self.requests
        class Provider:
            def worker_completion(self, messages, **options):
                schema = options["response_format"]["json_schema"]["schema"]
                names = [s["properties"]["action"]["const"] for s in schema.get("anyOf", [schema])]
                requests.append((list(messages), names))
                return ProviderTurn(json.dumps(next(steps)), "", "stop")
        return ModelModule(Provider())

    def turn(self, steps, message="hello", *, session=None, store=None, resume=False, **kwargs):
        return run_meta_turn(
            self.make_model(iter(steps)), self.work, self.session if session is None else session,
            message, store=self.store if store is None else store, resume=resume, **kwargs)

    def publish(self, global_content=None, meta_content=None):
        if global_content is not None:
            scope = self.store.scope("global")
            scope.publish(global_content, scope.core()["version"])
        if meta_content is not None:
            scope = self.store.scope("meta")
            scope.publish(meta_content, scope.core()["version"])

    def test_both_cores_only_and_schema_restricted(self):
        self.publish("global-core-body", "meta-core-body")
        self.store.scope(INDIVIDUAL).publish("individual-secret", 0)
        self.store.scope(OTHER).publish("other-secret", 0)
        self.store.scope("meta").create("meta-note", "meta-note-body")
        answer = self.turn([{"action": "finish", "summary": "ok"}], "  what do you remember?  ")
        self.assertEqual(answer, "ok")
        self.assertTrue(self.requests)
        for messages, names in self.requests:
            self.assertEqual(set(names), EXPECTED_TOOLS)
            self.assertNotIn("context_commit", names)
        messages, _ = self.requests[0]
        system = [m["content"] for m in messages if m["role"] == "system"]
        self.assertIn("You are MetaPavlusha", str(system))
        self.assertNotIn("global-core-body", str(system))
        self.assertNotIn("meta-core-body", str(system))
        cores = [m for m in messages if m["role"] == "user" and m["content"].startswith("[Meta core:")]
        self.assertEqual(len(cores), 2)
        self.assertIn("[Meta core: global", cores[0]["content"])
        self.assertIn("global-core-body", cores[0]["content"])
        self.assertIn("[Meta core: meta", cores[1]["content"])
        self.assertIn("meta-core-body", cores[1]["content"])
        text = str(messages)
        for forbidden in ("individual-secret", "other-secret", INDIVIDUAL, OTHER, "meta-note", "meta-note-body"):
            self.assertNotIn(forbidden, text)
        # Original message preserved exactly as a chat message.
        self.assertTrue(any(isinstance(m, dict) and m.get("content") == "  what do you remember?  " for m in messages))
        # Caller-owned store still open and cores unchanged.
        self.assertEqual(self.store.scope("global").core()["version"], 1)
        self.assertEqual(self.store.scope("meta").core()["version"], 1)

    def test_opt_in_writes_are_limited_to_own_notes(self):
        self.turn([{"action":"memory_create", "title":"One", "content":"first"},
                   {"action":"finish", "summary":"ok"}], agent_write=True)
        scope = self.store.scope("meta")
        entry, = scope.browse()
        self.turn([{"action":"memory_update", "id":entry["id"], "expected":1, "content":"second"},
                   {"action":"finish", "summary":"ok"}], resume=True, agent_write=True)
        self.assertEqual(scope.read(entry["id"])["content"], "second")
        self.assertEqual(self.store.scope("global").browse(), [])
        self.assertEqual(scope.core()["version"], 0)
        for _, names in self.requests:
            self.assertEqual(set(names), EXPECTED_TOOLS | {"memory_create", "memory_update"})

    def test_own_scope_read_no_foreign_note_and_no_mutation(self):
        own = self.store.scope("meta").create("Own needle", content="own-needle-body")
        self.store.scope(OTHER).create("Foreign needle", content="foreign-needle-body")
        steps = [
            {"action": "memory_search", "query": "needle"},
            {"action": "memory_read", "id": own["id"]},
            {"action": "finish", "summary": "found own"},
        ]
        self.assertEqual(self.turn(steps, "find needle"), "found own")
        self.assertGreaterEqual(len(self.requests), 3)
        seen = str(self.requests)
        self.assertIn("own-needle-body", seen)
        self.assertNotIn("foreign-needle-body", seen)
        saved = self.store.scope("meta").read(own["id"])
        self.assertEqual((saved["content"], saved["version"]), ("own-needle-body", 1))

    def test_context_persists_across_close_and_resume(self):
        self.assertEqual(self.turn([{"action": "finish", "summary": "first-answer"}], "first-question"), "first-answer")
        self.assertEqual(self.turn([{"action": "finish", "summary": "second-answer"}], "second-question", resume=True), "second-answer")
        self.assertEqual(len(self.requests), 2)
        second_text = str(self.requests[1][0])
        self.assertIn("first-question", second_text)
        self.assertIn("first-answer", second_text)
        self.assertIn("second-question", second_text)

    def test_resume_returns_fresh_answer_not_old(self):
        self.assertEqual(self.turn([{"action": "finish", "summary": "old-answer"}], "q1"), "old-answer")
        self.assertEqual(self.turn([{"action": "finish", "summary": "new-answer"}], "q2", resume=True), "new-answer")

    def test_invalid_input_before_any_request(self):
        bad_messages = [None, 123, b"hi", "", "   ", "x" * 32001, "a\x00b", "\ud800"]
        for bad in bad_messages:
            with self.subTest(message=repr(bad)[:40]):
                with self.assertRaises(ValueError):
                    self.turn([{"action": "finish", "summary": "ok"}], bad)
        for bad_resume in (1, 0, "true", None):
            with self.subTest(resume=bad_resume):
                with self.assertRaises(ValueError):
                    self.turn([{"action": "finish", "summary": "ok"}], "hi", resume=bad_resume)
        with self.assertRaises(ValueError):
            self.turn([{"action": "finish", "summary": "ok"}], "hi", on_event="not-callable")
        with self.assertRaises(ValueError):
            self.turn([{"action": "finish", "summary": "ok"}], "hi", should_cancel=42)
        with self.assertRaises(ValueError):
            self.turn([{"action": "finish", "summary": "ok"}], "hi", store=object())
        self.assertEqual(self.requests, [])
        self.assertFalse(self.session.exists())

    def test_closed_store_fails_before_requests(self):
        closed = MemoryStore(self.root / "closed-store")
        closed.close()
        with self.assertRaises((ValueError, AgentError)):
            self.turn([{"action": "finish", "summary": "ok"}], "hi", store=closed)
        self.assertEqual(self.requests, [])

    def test_duplicate_first_run_rejected(self):
        self.assertEqual(self.turn([{"action": "finish", "summary": "first"}], "q1"), "first")
        with self.assertRaises((ValueError, AgentError)):
            self.turn([{"action": "finish", "summary": "again"}], "q2")
        self.assertEqual(len(self.requests), 1)

    def test_resume_fresh_session_and_wrong_store_rejected(self):
        with self.assertRaises((ValueError, AgentError)):
            self.turn([{"action": "finish", "summary": "ok"}], "q", resume=True)
        self.assertEqual(self.turn([{"action": "finish", "summary": "first"}], "q1"), "first")
        other = MemoryStore(self.root / "other-store")
        self.addCleanup(other.close)
        with self.assertRaises((ValueError, AgentError)):
            self.turn([{"action": "finish", "summary": "second"}], "q2", store=other, resume=True)
        self.assertEqual(len(self.requests), 1)

    def test_resume_unfinished_turn_rejected(self):
        # First turn does a tool action, then the provider fails before finish.
        steps = iter([{"action": "memory_list"}])
        requests = self.requests
        class FailingProvider:
            def worker_completion(self, messages, **options):
                schema = options["response_format"]["json_schema"]["schema"]
                names = [s["properties"]["action"]["const"] for s in schema.get("anyOf", [schema])]
                requests.append((list(messages), names))
                try:
                    step = next(steps)
                except StopIteration:
                    raise RuntimeError("provider failed before finish")
                return ProviderTurn(json.dumps(step), "", "stop")
        with self.assertRaises(RuntimeError):
            run_meta_turn(ModelModule(FailingProvider()), self.work, self.session, "q1", store=self.store)
        before = len(self.requests)
        with self.assertRaises((ValueError, AgentError)):
            self.turn([{"action": "finish", "summary": "second"}], "q2", resume=True)
        self.assertEqual(len(self.requests), before)

    def test_prior_finish_does_not_mask_interrupted_followup(self):
        self.turn([{"action":"finish", "summary":"first"}])
        with self.assertRaises(StopIteration):
            self.turn([{"action":"memory_list"}], "second", resume=True)
        before = len(self.requests)
        with self.assertRaises(AgentError):
            self.turn([{"action":"finish", "summary":"third"}], "third", resume=True)
        self.assertEqual(len(self.requests), before)

    def test_cancellation_propagates(self):
        with self.assertRaises(Exception):
            self.turn([{"action": "finish", "summary": "never"}], "q", should_cancel=lambda: True)
        # Store remains caller-owned and usable.
        self.assertEqual(self.store.scope("meta").browse(), [])

    def test_on_event_forwarded(self):
        events = []
        answer = self.turn([{"action": "finish", "summary": "ok"}], "q", on_event=lambda kind,data: events.append(kind))
        self.assertEqual(answer, "ok")
        self.assertTrue(events)

    def test_blank_and_oversize_answers_rejected(self):
        with self.assertRaises((ValueError, AgentError)):
            self.turn([{"action": "finish", "summary": "   "}] * 17, "q", session=self.root / "blank")
        with self.assertRaises((ValueError, AgentError)):
            self.turn([{"action": "finish", "summary": "x" * 100001}], "q", session=self.root / "oversize")


if __name__ == "__main__":
    unittest.main()
