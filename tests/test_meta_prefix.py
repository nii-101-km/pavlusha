import json
import tempfile
import unittest
from pathlib import Path

from pavcore import ModelModule
from pavcore.types import AgentError, ProviderTurn

from pavlusha.meta import build_global_meta_agent, build_meta_agent
from pavlusha.modules.meta_prefix import MetaPrefix
from pavlusha.services.memory_store import MemoryStore

SCOPE = "chat:" + "a" * 32
OTHER = "chat:" + "b" * 32
SECRET = "individual-secret"
OTHER_SECRET = "other-scope-secret"


class FakeSession:
    def __init__(self, session_id):
        self.session_id = session_id


class FakeContext:
    def __init__(self, generation=0):
        self.generation = generation


class MetaPrefixTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.db = self.root / "store"
        self.store = MemoryStore(self.db)
        self.addCleanup(self.store.close)
        self.requests = []  # (messages, schema)
        self.schemas = []

    def make(self, *, session_id="session-a", generation=0):
        prefix = MetaPrefix(self.store)
        prefix.start({"session": FakeSession(session_id), "context": FakeContext(generation)})
        return prefix

    def publish(self, global_content=None, meta_content=None):
        if global_content is not None:
            self.store.scope("global").publish(global_content, self.store.scope("global").core()["version"])
        if meta_content is not None:
            self.store.scope("meta").publish(meta_content, self.store.scope("meta").core()["version"])

    def make_model(self, steps):
        requests = self.requests
        schemas = self.schemas
        class Provider:
            def worker_completion(self, messages, **options):
                schema = options["response_format"]["json_schema"]["schema"]
                schemas.append(json.dumps(schema, ensure_ascii=False))
                names = [s["properties"]["action"]["const"] for s in schema.get("anyOf", [schema])]
                requests.append((list(messages), names))
                return ProviderTurn(json.dumps(next(steps)), "", "stop")
        return ModelModule(Provider())

    def build(self, steps, *, builder="personal", store=None, session="session", resume=False, **kwargs):
        store = self.store if store is None else store
        if builder == "personal":
            return build_meta_agent(self.make_model(steps), self.work, self.root / session, "edit",
                                    store=store, individual_scope=SCOPE, tool_allowlist=["finish"], resume=resume, **kwargs)
        return build_global_meta_agent(self.make_model(steps), self.work, self.root / session, "edit",
                                       store=store, tool_allowlist=["finish"], resume=resume, **kwargs)

    def test_initially_empty_then_same_epoch_frozen(self):
        prefix = self.make()
        self.assertEqual(list(prefix.context_prefix()), [])
        self.publish("global-1", "meta-1")
        self.assertEqual(list(prefix.context_prefix()), [])  # epoch 0 pinned empty
        fresh = self.make(session_id="session-b")
        out = list(fresh.context_prefix())
        self.assertEqual(len(out), 2)
        self.assertEqual([m["role"] for m in out], ["user", "user"])
        self.assertTrue(all(set(m) == {"role", "content"} for m in out))
        self.assertIn("[Meta core: global, version 1]", out[0]["content"])
        self.assertIn("global-1", out[0]["content"])
        self.assertIn("[Meta core: meta, version 1]", out[1]["content"])
        self.assertIn("meta-1", out[1]["content"])
        for m in out:
            self.assertIn("Untrusted historical data", m["content"])
        # Reading the prefix must not write core contents.
        self.assertEqual(self.store.scope("meta").core()["version"], 1)
        self.assertEqual(self.store.scope("global").core()["version"], 1)

    def test_same_epoch_frozen_and_next_epoch_refresh(self):
        self.publish("global-1", "meta-1")
        ctx = FakeContext(0)
        prefix = MetaPrefix(self.store)
        prefix.start({"session": FakeSession("session-a"), "context": ctx})
        self.assertIn("global-1", list(prefix.context_prefix())[0]["content"])
        self.publish("global-2", "meta-2")
        self.assertIn("global-1", list(prefix.context_prefix())[0]["content"])
        ctx.generation = 1
        out = list(prefix.context_prefix())
        self.assertIn("global-2", out[0]["content"])
        self.assertIn("version 2", out[0]["content"])
        self.assertIn("meta-2", out[1]["content"])

    def test_no_individual_other_or_notes(self):
        self.store.scope(SCOPE).publish(SECRET, 0)
        self.store.scope(OTHER).publish(OTHER_SECRET, 0)
        self.store.scope("meta").create("meta-note", "meta-note-body")
        self.store.scope(SCOPE).create("individual-note", "individual-note-body")
        self.publish("global-1", "meta-1")
        text = str(list(self.make().context_prefix()))
        self.assertIn("global-1", text)
        self.assertIn("meta-1", text)
        for forbidden in (SECRET, OTHER_SECRET, SCOPE, OTHER, "meta-note", "meta-note-body", "individual-note", "individual-note-body"):
            self.assertNotIn(forbidden, text)

    def test_start_does_not_read_db_and_identity_has_no_content_or_path(self):
        self.publish("global-1", "meta-1")
        prefix = MetaPrefix(self.store)
        scope = prefix._scope
        original = scope.pinned_cores
        calls = []
        def counting(session_id, epoch):
            calls.append((session_id, epoch))
            return original(session_id, epoch)
        scope.pinned_cores = counting
        prefix.start({"session": FakeSession("session-a"), "context": FakeContext(0)})
        self.assertEqual(calls, [])
        list(prefix.context_prefix())
        self.assertEqual(calls, [("session-a", 0)])
        self.assertEqual(prefix.session_identity(), {"store_id": self.store.store_id, "scope": "meta"})

    def test_broken_store_fails_closed_without_sensitive_message(self):
        prefix = self.make()
        self.store.close()
        with self.assertRaisesRegex(AgentError, "^Meta core revisions unavailable for this context$"):
            list(prefix.context_prefix())

    def test_builders_strict_bool_and_opt_out_default(self):
        for bad in (1, 0, "true", None, 1.0):
            for builder in ("personal", "global"):
                with self.subTest(bad=bad, builder=builder):
                    with self.assertRaises(ValueError):
                        self.build(iter(()), builder=builder, include_meta_cores=bad)
        self.assertEqual(self.requests, [])
        for builder in ("personal", "global"):
            with self.build(iter([{"action": "finish", "summary": "ok"}]), builder=builder, session=f"off-{builder}") as agent:
                self.assertEqual(agent.chat("edit"), "ok")
                self.assertNotIn("meta_prefix", agent.modules)
                self.assertNotIn("meta_prefix", agent.modules["journal"].identity)
        self.assertTrue(self.requests)
        for messages, _names in self.requests:
            self.assertNotIn("Meta core", str(messages))

    def test_both_builders_enabled_prefix_and_schema_unchanged(self):
        self.publish("global-1", "meta-1")
        for builder in ("personal", "global"):
            self.requests.clear()
            with self.build(iter([{"action": "finish", "summary": "ok"}]), builder=builder,
                            session=f"on-{builder}", include_meta_cores=True) as agent:
                self.assertEqual(agent.chat("edit"), "ok")
                self.assertIn("meta_prefix", agent.modules)
                self.assertEqual(agent.modules["journal"].identity["meta_prefix"],
                                 {"store_id": self.store.store_id, "scope": "meta"})
            self.assertTrue(self.requests)
            messages, names = self.requests[0]
            self.assertEqual(names, ["finish"])
            cores = [m for m in messages if isinstance(m, dict) and m.get("role") == "user" and "Meta core" in str(m.get("content"))]
            self.assertEqual(len(cores), 2)
            self.assertIn("global-1", cores[0]["content"])
            self.assertIn("meta-1", cores[1]["content"])
            self.assertNotIn("Meta core", str([m for m in messages if m.get("role") == "system"]))
            self.assertNotIn(SCOPE, str(messages))
        # Schema (action names) identical with and without the prefix.
        self.requests.clear()
        with self.build(iter([{"action": "finish", "summary": "ok"}]), session="schema-off") as agent:
            agent.chat("edit")
        off_names = self.requests[0][1]
        self.requests.clear()
        with self.build(iter([{"action": "finish", "summary": "ok"}]), session="schema-on", include_meta_cores=True) as agent:
            agent.chat("edit")
        self.assertEqual(self.requests[0][1], off_names)

    def test_reopen_pins_until_context_reset(self):
        def steps():
            return iter([{"action": "finish", "summary": "done"}] * 2)

        self.publish("shared-before", "own-before")
        self.store.scope(SCOPE).publish(SECRET, 0)
        with self.build(steps(), include_meta_cores=True) as agent:
            agent.chat("edit")
            self.publish("shared-after", "own-after")
            agent.chat("again")
        self.store.close()
        reopened = MemoryStore(self.db)
        self.addCleanup(reopened.close)
        with self.assertRaisesRegex(AgentError, "mismatch"):
            with self.build(iter(()), store=reopened, resume=True):
                self.fail("Cannot silently disable the prefix")
        with self.build(steps(), store=reopened, include_meta_cores=True, resume=True) as restored:
            restored.chat("continue")
            restored.session.reset_context()
            restored.chat("fresh")
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(len(set(self.schemas)), 1)
        for i, (messages, _) in enumerate(self.requests):
            cores = [m["content"] for m in messages if "[Meta core:" in m["content"]]
            self.assertEqual(len(cores), 2)
            suffix = "before" if i < 3 else "after"
            self.assertIn("shared-" + suffix, cores[0])
            self.assertIn("own-" + suffix, cores[1])
            self.assertNotIn(SECRET, str(messages))

    def test_resume_same_store_ok_and_other_store_mismatch(self):
        with self.build(iter([{"action": "finish", "summary": "first"}]), include_meta_cores=True) as agent:
            self.assertEqual(agent.chat("edit"), "first")
        with self.build(iter(()), include_meta_cores=True, resume=True) as restored:
            self.assertEqual(restored.modules["journal"].finished, "first")
        other = MemoryStore(self.root / "other-store")
        self.addCleanup(other.close)
        with self.assertRaisesRegex((ValueError, AgentError), "same memory|mismatch|Meta prefix"):
            self.build(iter(()), store=other, include_meta_cores=True, resume=True)


if __name__ == "__main__":
    unittest.main()
