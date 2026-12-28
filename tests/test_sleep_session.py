"""Stdlib tests for pavlusha.services.sleep_session (synthetic data only).

Uses a fake agent, a real temporary MemoryStore and a fake local
model.  No network, real model or personal data is involved.
"""
import copy
import threading
import time
import unittest
from types import SimpleNamespace, MappingProxyType

from pavlusha.services.memory_store import MemoryStore
from pavlusha.services.sleep_session import SleepSession

TIMEOUT = 5.0


def wait_for(test, predicate, timeout=TIMEOUT, msg="condition not met"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.005)
    test.fail(msg)


class Turn:
    def __init__(self, content, finish_reason="stop", tool_calls=None):
        self.content = content
        self.finish_reason = finish_reason
        self.tool_calls = tool_calls


class FakeModel:
    def __init__(self, *, base_url="http://127.0.0.1:8080/v1", error=None, on_call=None):
        self.base_url = base_url
        self.error = error
        self.on_call = on_call
        self.calls = []
        self.entered = threading.Event()

    def worker_completion(self, messages, *, on_delta=None, should_cancel=None, **options):
        self.calls.append(messages)
        self.entered.set()
        if self.on_call is not None:
            self.on_call()
        if self.error is not None:
            raise self.error
        return Turn('{"core": "New core."}')


class FakeSession:
    def __init__(self):
        self._records = []
        self.session_id = "sess-1"
        self.calls = []

    @property
    def committed_turn_id(self):
        return self._records[-1]["turn_id"] if self._records else 0

    def read_history(self, after=0, *, limit=None):
        self.calls.append((after, limit))
        rows = [r for r in self._records if r["turn_id"] > after]
        return copy.deepcopy(rows if limit is None else rows[:limit])

    def add(self, text):
        turn_id = self.committed_turn_id + 1
        self._records.append({"turn_id": turn_id, "user": text, "reply": "ok"})


class FakeAgent:
    def __init__(self, store, model, *, scope="alice", fail_chat=False, block_event=None):
        self.session = FakeSession()
        self.modules = {
            "memory_database": SimpleNamespace(
                store=store,
                feature=SimpleNamespace(config=SimpleNamespace(individual_scope=scope))),
            "model": model,
        }
        self.fail_chat = fail_chat
        self.block_event = block_event
        self.closed = False
        self.close_calls = 0
        self.chat_calls = []

    def chat(self, text, *, on_event=None, should_cancel=None):
        self.chat_calls.append(text)
        if self.block_event is not None:
            self.block_event.wait(TIMEOUT)
        if self.fail_chat:
            raise RuntimeError("chat failed")
        self.session.add(text)
        return "ok"

    def close(self):
        self.close_calls += 1
        self.closed = True


class SleepSessionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = __import__("tempfile").TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = MemoryStore(self._tmp.name)
        self.addCleanup(self.store.close)
        self._sessions = []
        self._baseline = threading.active_count()

    def tearDown(self):
        for session in self._sessions:
            try:
                session.close(timeout=TIMEOUT)
            except Exception:
                pass
        wait_for(self, lambda: threading.active_count() <= self._baseline,
                 msg="thread leaked")

    def make(self, *, model=None, agent=None, **kw):
        model = model if model is not None else FakeModel()
        agent = agent if agent is not None else FakeAgent(self.store, model)
        kw.setdefault("allow_publish", True)
        kw.setdefault("core_limit", 1000)
        kw.setdefault("idle_delay", 0)
        kw.setdefault("join_timeout", TIMEOUT)
        session = SleepSession(agent, **kw)
        self._sessions.append(session)
        return session, agent, model

    # -- grants / validation before worker -------------------------------
    def test_allow_publish_must_be_exactly_true(self):
        for bad in (False, 1, "yes", None):
            with self.subTest(bad=bad):
                before = threading.active_count()
                with self.assertRaises(ValueError):
                    SleepSession(FakeAgent(self.store, FakeModel()),
                                 allow_publish=bad, core_limit=1000)
                self.assertEqual(threading.active_count(), before)

    def test_separate_note_grants(self):
        for kw in (dict(allow_note_write=1), dict(allow_refutation=True),
                   dict(allow_note_write=True, allow_refutation="yes")):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.make(**kw)

    def test_background_correction_requires_grants(self):
        import json
        scope = self.store.scope("alice")
        original = scope.create("[Hypothesis] port", "Port 7440")
        quote = "I checked, the port is 8562."
        class CorrectionModel(FakeModel):
            def worker_completion(self, messages, **options):
                self.calls.append(messages)
                return Turn(json.dumps(dict(core="Port 8562", note=dict(
                    kind="Fact", title="Port", content="Port 8562", basis="User report",
                    checks="User verified configuration", refutes="H1", evidence_quote=quote))))
        model = CorrectionModel()
        session, _, _ = self.make(model=model, allow_note_write=True, allow_refutation=True)
        with session:
            session.chat(quote)
            wait_for(self, lambda: not session.status["pending"])
            self.assertEqual(session.last_outcome, "completed")
        self.assertEqual(len(model.calls), 1)
        self.assertTrue(scope.read(original["id"])["archived"])
        self.assertEqual(scope.core()["content"], "Port 8562")

    def test_core_limit_validation(self):
        for bad in (0, -1, True, 1.5, "1000"):
            with self.subTest(bad=bad):
                with self.assertRaises((TypeError, ValueError)):
                    SleepSession(FakeAgent(self.store, FakeModel()),
                                 allow_publish=True, core_limit=bad)

    def test_url_validation(self):
        valid = ["http://127.0.0.1:8080", "http://127.0.0.1:8080/",
                 "http://127.0.0.1:8080/v1", "http://[::1]:1234/v1"]
        for url in valid:
            with self.subTest(url=url):
                self.make(model=FakeModel(base_url=url))
        invalid = ["https://127.0.0.1:8080/v1", "http://localhost:8080/v1",
                   "http://127.0.0.2:8080/v1", "http://0.0.0.0:8080/v1",
                   "http://127.0.0.1/v1", "http://127.0.0.1:0/v1",
                   "http://127.0.0.1:65536/v1", "http://127.0.0.1:abc/v1",
                   "http://127.0.0.1:8080/v2", "http://127.0.0.1:8080/v1/",
                   "http://127.0.0.1:8080/v1?x=1", "http://127.0.0.1:8080/v1#f",
                   "http://user:pass@127.0.0.1:8080/v1",
                   "http://2130706433:8080/v1", "http://[::]:8080/v1",
                   "http://127.0.0.1:8080//v1", ""]
        for url in invalid:
            with self.subTest(url=url):
                with self.assertRaises((TypeError, ValueError)):
                    SleepSession(FakeAgent(self.store, FakeModel(base_url=url)),
                                 allow_publish=True, core_limit=1000)

    def test_missing_and_closed_store_and_global_scope(self):
        agent = FakeAgent(self.store, FakeModel())
        agent.modules["memory_database"].store = None
        with self.assertRaises(ValueError):
            SleepSession(agent, allow_publish=True, core_limit=1000)
        with self.assertRaises(ValueError):
            SleepSession(FakeAgent(self.store, FakeModel(), scope="global"),
                         allow_publish=True, core_limit=1000)
        closed_store = MemoryStore(self._tmp.name + "/closed")
        closed_store.close()
        with self.assertRaises(ValueError):
            SleepSession(FakeAgent(closed_store, FakeModel()),
                         allow_publish=True, core_limit=1000)

    def test_model_without_worker_completion_rejected(self):
        agent = FakeAgent(self.store, FakeModel())
        agent.modules["model"] = SimpleNamespace(base_url="http://127.0.0.1:8080/v1")
        with self.assertRaises(TypeError):
            SleepSession(agent, allow_publish=True, core_limit=1000)

    # -- lifecycle / ownership -------------------------------------------
    def test_no_thread_on_construction_and_ownership_after_start(self):
        before = threading.active_count()
        session, agent, _ = self.make()
        self.assertEqual(threading.active_count(), before)
        self.assertFalse(session.owns_agent)
        self.assertTrue(session.close())
        self.assertFalse(agent.closed)  # ownership never transferred
        session2, agent2, _ = self.make()
        session2.start()
        self.assertTrue(session2.owns_agent)
        with self.assertRaises(RuntimeError):
            session2.start()
        self.assertTrue(session2.close())
        self.assertTrue(agent2.closed)
        self.assertEqual(agent2.close_calls, 1)

    def test_context_manager(self):
        session, agent, _ = self.make()
        with session as entered:
            self.assertIs(entered, session)
            self.assertEqual(entered.chat("hello"), "ok")
        self.assertTrue(agent.closed)

    # -- chat / worker behaviour -----------------------------------------
    def test_successful_chat_queues_one_page(self):
        session, agent, model = self.make()
        session.start()
        self.assertEqual(session.chat("hello"), "ok")
        wait_for(self, lambda: self.store.scope("alice").core()["version"] == 1)
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(self.store.scope("alice").core()["content"], "New core.")
        self.assertEqual(session.status["worker"], "completed")

    def test_failed_chat_queues_no_request(self):
        agent = FakeAgent(self.store, FakeModel(), fail_chat=True)
        session, _, model = self.make(agent=agent)
        session.start()
        with self.assertRaises(RuntimeError):
            session.chat("hello")
        time.sleep(0.1)
        self.assertEqual(model.calls, [])
        self.assertFalse(session._worker.pending)

    def test_explicit_request_pause_resume_status(self):
        session, agent, model = self.make()
        session.start()
        agent.session.add("seed")
        session.pause()
        self.assertTrue(session.request())
        time.sleep(0.15)
        self.assertEqual(model.calls, [])
        self.assertTrue(session.status["paused"])
        session.resume()
        wait_for(self, lambda: len(model.calls) == 1 and not session.status["pending"])
        self.assertEqual(session.last_outcome, "completed")

    def test_foreground_chat_waits_for_active_sleep(self):
        release = threading.Event()
        model = FakeModel(on_call=lambda: release.wait(TIMEOUT))
        session, agent, _ = self.make(model=model)
        session.start()
        agent.session.add("seed")
        self.assertTrue(session.request())
        self.assertTrue(model.entered.wait(TIMEOUT))
        done = threading.Event()
        def do_chat():
            session.chat("foreground")
            done.set()
        thread = threading.Thread(target=do_chat)
        thread.start()
        time.sleep(0.15)
        self.assertFalse(done.is_set())  # foreground waits for sleep to exit
        session.pause()  # hold the fresh request from the successful chat
        release.set()
        thread.join(TIMEOUT)
        self.assertTrue(done.is_set())
        self.assertEqual(len(model.calls), 1)  # no retry
        self.assertTrue(session.status["pending"])
        session.resume()
        wait_for(self, lambda: session.last_outcome == "completed")
        self.assertEqual(len(model.calls), 2)

    def test_model_error_no_retry_and_cleanup(self):
        model = FakeModel(error=RuntimeError("boom"))
        session, agent, _ = self.make(model=model)
        session.start()
        agent.session.add("seed")
        session.request()
        wait_for(self, lambda: session.last_outcome == "error")
        time.sleep(0.1)
        self.assertEqual(len(model.calls), 1)
        self.assertTrue(session.close())
        self.assertTrue(agent.closed)

    def test_close_waits_for_active_chat(self):
        release = threading.Event()
        agent = FakeAgent(self.store, FakeModel(), block_event=release)
        session, _, _ = self.make(agent=agent)
        session.start()
        chat_thread = threading.Thread(target=lambda: session.chat("slow"))
        chat_thread.start()
        time.sleep(0.1)
        closed = threading.Event()
        def do_close():
            session.close()
            closed.set()
        close_thread = threading.Thread(target=do_close)
        close_thread.start()
        time.sleep(0.15)
        self.assertFalse(closed.is_set())
        release.set()
        chat_thread.join(TIMEOUT); close_thread.join(TIMEOUT)
        self.assertTrue(closed.is_set())
        self.assertTrue(agent.closed)

    def test_mapping_and_endpoint_change(self):
        model = FakeModel()
        agent = FakeAgent(self.store, model)
        agent.modules = MappingProxyType(agent.modules)
        session, _, _ = self.make(agent=agent)
        with self.assertRaises(RuntimeError):
            session.chat("before start")
        session.start()
        agent.session.add("private")
        model.base_url = "https://example.invalid/v1"
        session.request()
        wait_for(self, lambda: session.last_outcome == "error")
        self.assertFalse(model.calls)
        self.assertFalse(agent.session.calls)

    def test_chat_timeout_then_concurrent_close(self):
        from concurrent.futures import ThreadPoolExecutor
        release = threading.Event()
        agent = FakeAgent(self.store, FakeModel(), block_event=release)
        session, _, _ = self.make(agent=agent)
        session.start()
        with ThreadPoolExecutor(max_workers=3) as pool:
            chat = pool.submit(session.chat, "slow")
            wait_for(self, lambda: bool(agent.chat_calls))
            try:
                with self.assertRaises(TimeoutError):
                    session.close(timeout=0.05)
                self.assertFalse(agent.closed)
            finally:
                release.set()
            self.assertEqual(chat.result(TIMEOUT), "ok")
            closing = [pool.submit(session.close) for _ in range(2)]
            self.assertTrue(all(f.result(TIMEOUT) for f in closing))
        self.assertEqual(agent.close_calls, 1)

    def test_close_timeout_keeps_agent_alive_then_retry(self):
        release = threading.Event()
        model = FakeModel(on_call=lambda: release.wait(TIMEOUT))
        session, agent, _ = self.make(model=model)
        session.start()
        agent.session.add("seed")
        session.request()
        self.assertTrue(model.entered.wait(TIMEOUT))
        with self.assertRaises(TimeoutError):
            session.close(timeout=0.1)
        self.assertFalse(agent.closed)
        release.set()
        self.assertTrue(session.close(timeout=TIMEOUT))
        self.assertTrue(agent.closed)


if __name__ == "__main__":
    unittest.main()
