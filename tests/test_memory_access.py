import json
import tempfile
import unittest
from pathlib import Path

from pavcore import ModelModule
from pavcore.tools import InvocationContext
from pavcore.types import AgentError, ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.modules.memory import Memory
from pavlusha.services.memory_store import MemoryStore
from pavlusha.services.results import ShellResult
from pavlusha.services.sandbox import Capabilities

INDIVIDUAL = "chat:x"
SECRET = "secret material"


class Backend:
    capabilities = Capabilities("Example", "workspace")

    def start(self, workdir, access):
        pass

    def close(self):
        pass

    def run(self, command, **options):
        return ShellResult(command, False, 0, False, "unique output", "", 0, 13, 0)


def _ctx():
    return InvocationContext(session_id="session", turn_id=1, context_epoch=0, response={})


class MemoryAccessTests(unittest.TestCase):
    def worker_completion(self, *args, **kwargs):
        self.fail("Model must not run while validating memory storage")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.store = MemoryStore(self.root / "memory")
        self.addCleanup(self.store.close)
        self.global_scope = self.store.scope("global")
        self.individual_scope = self.store.scope(INDIVIDUAL)
        self.memory = Memory(self.store, INDIVIDUAL)

    def invoke(self, name, args):
        tool = next(t for t in self.memory.tools if t.name == name)
        return tool.invoke(args, _ctx())

    # --- constructor / shape ---
    def test_constructor_rejects_bad_individual_scope(self):
        for bad in ("", "   ", "global", " global ", "meta", " META ", None, 123, b"chat:x"):
            with self.subTest(bad=bad), self.assertRaises((TypeError, ValueError)):
                Memory(self.store, bad)
        with self.assertRaises(TypeError):
            Memory(object(), INDIVIDUAL)

    def test_only_three_read_only_non_programmatic_tools(self):
        self.assertEqual([t.name for t in self.memory.tools],
                         ["memory_list", "memory_search", "memory_read"])
        for tool in self.memory.tools:
            self.assertFalse(tool.programmatic)
            self.assertEqual(tool.arguments["properties"]["scope"], {"enum": ["global", "individual"]})
        read = next(t for t in self.memory.tools if t.name == "memory_read")
        self.assertNotIn("version", read.arguments["properties"])

    # --- bad scopes / unavailable entries ---
    def test_bad_scopes_never_disclose_other_scopes(self):
        private = self.store.scope("chat:private").create("private", SECRET)
        for bad in ("conversation", "chat:private", "chat:x", "GLOBAL", "", None, 1):
            with self.subTest(bad=bad):
                out = self.invoke("memory_read", {"scope": bad, "id": private["id"]})
                self.assertEqual(out.result, {"error": "Memory scope unavailable"})
                self.assertNotIn(SECRET, str(out.result))
        out = self.invoke("memory_search", {"scope": "chat:private", "query": "secret"})
        self.assertEqual(out.result, {"error": "Memory scope unavailable"})
        self.assertNotIn(SECRET, str(out.result))

    def test_cross_scope_read_is_unavailable(self):
        private = self.store.scope("chat:private").create("private", SECRET)
        for scope in ("global", "individual"):
            out = self.invoke("memory_read", {"scope": scope, "id": private["id"]})
            self.assertEqual(out.result, {"error": "Memory entry unavailable"})
            self.assertNotIn(SECRET, str(out.result))
        out = self.invoke("memory_read", {"scope": "individual", "id": "missing"})
        self.assertEqual(out.result, {"error": "Memory entry unavailable"})

    # --- bounds / bad queries ---
    def test_pagination_bounds(self):
        for args in ({"scope": "global", "limit": 0}, {"scope": "global", "limit": 51},
                     {"scope": "global", "limit": -1}, {"scope": "global", "limit": True},
                     {"scope": "global", "limit": "20"}, {"scope": "global", "offset": -1},
                     {"scope": "global", "offset": 2147483648}, {"scope": "global", "offset": 1.5},
                     {"scope": "global", "area": "bogus"}, {"scope": "global", "parent_id": ""}):
            with self.subTest(args=args):
                self.assertEqual(self.invoke("memory_list", args).result,
                                 {"error": "Invalid memory search"})
        for args in ({"scope": "global", "query": "x", "limit": 0},
                     {"scope": "global", "query": "x", "offset": -1}):
            with self.subTest(args=args):
                self.assertEqual(self.invoke("memory_search", args).result,
                                 {"error": "Invalid memory search"})
        entry = self.global_scope.create("t", "body")
        for offset in (-1, 2147483648, True, "0"):
            with self.subTest(offset=offset):
                self.assertEqual(self.invoke("memory_read", {"scope": "global", "id": entry["id"], "offset": offset}).result,
                                 {"error": "Invalid memory offset"})

    def test_bad_queries(self):
        for query in ("", "   ", None, 42):
            with self.subTest(query=query):
                self.assertEqual(self.invoke("memory_search", {"scope": "global", "query": query}).result,
                                 {"error": "Invalid memory search"})

    def test_pagination_and_literal_case_insensitive_search(self):
        self.global_scope.create("Alpha", "a.b literal")
        self.global_scope.create("Beta", "axb decoy")
        self.global_scope.create("Gamma", "GLOBAL FACT")
        page = self.invoke("memory_list", {"scope": "global", "limit": 1, "offset": 1}).result["entries"]
        self.assertEqual(len(page), 1)
        self.assertEqual(page[0]["title"], "Beta")
        hits = self.invoke("memory_search", {"scope": "global", "query": "a.b"}).result["entries"]
        self.assertEqual([h["title"] for h in hits], ["Alpha"])
        hits = self.invoke("memory_search", {"scope": "global", "query": "global fact"}).result["entries"]
        self.assertEqual([h["title"] for h in hits], ["Gamma"])

    def test_list_defaults_active_search_defaults_all(self):
        entry = self.global_scope.create("Archived note", "archived body")
        self.global_scope.update(entry["id"], entry["version"], archived=True)
        self.assertEqual(self.invoke("memory_list", {"scope": "global"}).result["entries"], [])
        hits = self.invoke("memory_search", {"scope": "global", "query": "archived"}).result["entries"]
        self.assertEqual([h["title"] for h in hits], ["Archived note"])

    def test_read_slices_and_exposes_no_metadata(self):
        entry = self.global_scope.create("Long", "x" * 9000, links=[], sources=[])
        out = self.invoke("memory_read", {"scope": "global", "id": entry["id"], "offset": 8000}).result
        self.assertEqual(set(out), {"id", "title", "version", "content", "characters"})
        self.assertEqual(out["content"], "x" * 1000)
        self.assertEqual(out["characters"], 9000)
        self.assertEqual(out["version"], 1)

    def test_workspace_database_rejected(self):
        unsafe = MemoryStore(self.work / "private")
        self.addCleanup(unsafe.close)
        with self.assertRaisesRegex(ValueError, "outside the workspace"):
            assemble(ModelModule(self), self.work, self.root / "session", "task",
                     backend=Backend(), project=False, shell=False,
                     extensions=lambda **kw: [Memory(unsafe, INDIVIDUAL)])

    def test_resume_cannot_change_private_scope_or_store(self):
        class Provider:
            def worker_completion(self, messages, **options):
                return ProviderTurn(json.dumps(dict(action="finish", summary="ok")), "", "stop")

        def agent(store, scope, resume):
            return assemble(ModelModule(Provider()), self.work, self.root / "session", "task",
                            backend=Backend(), project=False, shell=False, resume=resume,
                            extensions=lambda **kw: [Memory(store, scope)] if store else [])

        with agent(self.store, INDIVIDUAL, False) as first:
            self.assertEqual(first.chat("task"), "ok")
        same = MemoryStore(self.root / "memory")
        self.addCleanup(same.close)
        other = MemoryStore(self.root / "other")
        self.addCleanup(other.close)
        with agent(same, INDIVIDUAL, True) as resumed:
            self.assertEqual(resumed.modules["journal"].finished, "ok")
        for store, scope in ((same, "chat:private"), (other, INDIVIDUAL), (None, None)):
            with self.subTest(scope=scope), self.assertRaisesRegex(AgentError, "mismatch"):
                with agent(store, scope, True):
                    pass

    # --- real 0.15 harness (legacy_case.txt equivalent) ---
    def test_harness_cross_scope_secrecy_and_allowlist(self):
        private = self.store.scope("chat:private").create("private", SECRET)
        self.global_scope.create("Global fact")
        steps = iter([
            {"action": "memory_read", "scope": "individual", "id": private["id"]},
            {"action": "memory_search", "scope": "global", "query": "fact"},
            {"action": "finish", "summary": "ok"},
        ])
        requests = []

        class FakeProvider(Backend):
            def worker_completion(self, messages, **options):
                schema = options["response_format"]["json_schema"]["schema"]
                names = [s["properties"]["action"]["const"] for s in schema.get("anyOf", [schema])]
                requests.append((names, str(messages)))
                return ProviderTurn(json.dumps(next(steps)), "reasoning", "stop", prompt_tokens=100)

        provider = FakeProvider()
        agent = assemble(ModelModule(provider), self.work, self.root / "session", "test",
                         backend=provider, project=False, shell=False, request_trace=False,
                         reasoning_loop=False,
                         extensions=lambda **kw: [Memory(self.store, INDIVIDUAL)],
                         tool_allowlist=["memory_read", "memory_search", "finish"])
        with agent:
            self.assertEqual(agent.chat("test"), "ok")
        self.assertTrue(requests)
        for names, _ in requests:
            self.assertEqual(set(names), {"memory_read", "memory_search", "finish"})
            self.assertNotIn("memory_list", names)
        calls = str(requests)
        self.assertIn("Memory entry unavailable", calls)
        self.assertIn("Global fact", calls)
        self.assertNotIn(SECRET, calls)


if __name__ == "__main__":
    unittest.main()
