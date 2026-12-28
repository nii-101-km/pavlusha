import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from pavcore import ModelModule
from pavcore.tools import InvocationContext
from pavcore.types import AgentError, ProviderTurn
from unittest.mock import patch

from pavlusha.assembly import assemble
from pavlusha.modules.meta_notes import MetaNotes
from pavlusha.services.memory_store import MemoryStore
from pavlusha.services.note_editor import NoteEditor
from pavlusha.services.results import ShellResult
from pavlusha.services.sandbox import Capabilities

SCOPE = "chat:" + "a" * 32
KEYS = {"id", "title", "version", "archived", "deleted"}
NAMES = ["memory_create", "memory_update", "memory_move", "memory_link",
         "memory_archive", "memory_restore", "memory_versions", "memory_revert"]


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


class CountingEditor:
    def __init__(self, editor):
        self._editor = editor
        self.calls = []

    def invoke(self, name, args):
        self.calls.append((name, dict(args)))
        return self._editor.invoke(name, args)


class RaisingEditor:
    def __init__(self, exc):
        self._exc = exc

    def invoke(self, name, args):
        raise self._exc


class MetaNotesTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()  # synthetic in-memory store only
        self.addCleanup(self.store.close)
        self.editor = NoteEditor(self.store, SCOPE)
        self.scope = self.store.scope(SCOPE)
        self.notes = MetaNotes(self.editor)

    def invoke(self, name, args):
        tool = next(t for t in self.notes.tools if t.name == name)
        return tool.invoke(args, _ctx())

    # --- shape / schemas ---
    def test_constructor_requires_bound_editor(self):
        for bad in (None, object(), 42):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                MetaNotes(bad)

    def test_exactly_eight_non_programmatic_tools(self):
        self.assertEqual(self.notes.name, "meta_notes")
        self.assertEqual([t.name for t in self.notes.tools], NAMES)
        for tool in self.notes.tools:
            self.assertFalse(tool.programmatic)
            self.assertFalse(tool.accepts_tool_calls)
            self.assertIs(tool.arguments["additionalProperties"], False)
            self.assertEqual(tool.arguments["type"], "object")
            for forbidden in ("scope", "path", "db", "database", "global",
                              "delete", "publish", "sleep", "history"):
                self.assertNotIn(forbidden, tool.arguments["properties"])

    def test_required_fields_and_bounds(self):
        by_name = {t.name: t for t in self.notes.tools}
        self.assertEqual(by_name["memory_create"].arguments["required"], ["title"])
        self.assertEqual(set(by_name["memory_create"].arguments["properties"]),
                         {"title", "content", "parent_id", "links", "sources"})
        self.assertEqual(by_name["memory_update"].arguments["required"], ["id", "expected"])
        self.assertEqual(set(by_name["memory_update"].arguments["properties"]),
                         {"id", "expected", "title", "content", "sources"})
        self.assertEqual(by_name["memory_move"].arguments["required"],
                         ["id", "expected", "parent_id"])
        self.assertEqual(by_name["memory_link"].arguments["required"],
                         ["id", "expected", "links"])
        for name in ("memory_archive", "memory_restore"):
            self.assertEqual(by_name[name].arguments["required"], ["id", "expected"])
        self.assertEqual(by_name["memory_versions"].arguments["required"], ["id"])
        self.assertEqual(by_name["memory_revert"].arguments["required"],
                         ["id", "expected", "version"])
        title = by_name["memory_create"].arguments["properties"]["title"]
        self.assertEqual((title["minLength"], title["maxLength"]), (1, 256))
        content = by_name["memory_create"].arguments["properties"]["content"]
        self.assertEqual(content["maxLength"], 32000)
        self.assertNotIn("minLength", content)
        parent = by_name["memory_move"].arguments["properties"]["parent_id"]
        self.assertEqual(parent["anyOf"], [
            {"type": "string", "minLength": 1, "maxLength": 256}, {"type": "null"}])
        refs = by_name["memory_create"].arguments["properties"]["links"]
        self.assertEqual((refs["maxItems"], refs["uniqueItems"]), (64, True))
        self.assertEqual(refs["items"], {"type": "string", "minLength": 1, "maxLength": 256})
        for name, field in (("memory_update", "expected"), ("memory_revert", "version")):
            spec = by_name[name].arguments["properties"][field]
            self.assertEqual((spec["type"], spec["minimum"], spec["maximum"]),
                             ("integer", 1, 2147483647))
        offset = by_name["memory_versions"].arguments["properties"]["offset"]
        self.assertEqual((offset["minimum"], offset["maximum"]), (0, 2147483647))

    # --- behaviour through the tools ---
    def test_lifecycle_minimal_results(self):
        parent = self.invoke("memory_create", {"title": "Parent"}).result
        self.assertEqual(set(parent), KEYS)
        note = self.invoke("memory_create", {
            "title": "A", "content": "one", "parent_id": parent["id"],
            "sources": ["turn:1"]}).result
        upd = self.invoke("memory_update", {
            "id": note["id"], "expected": 1, "title": "B", "content": "changed"}).result
        self.assertEqual((upd["title"], upd["version"]), ("B", 2))
        moved = self.invoke("memory_move", {
            "id": note["id"], "expected": 2, "parent_id": None}).result
        self.assertEqual(moved["version"], 3)
        linked = self.invoke("memory_link", {
            "id": note["id"], "expected": 3, "links": [parent["id"]]}).result
        self.assertEqual(linked["version"], 4)
        self.assertTrue(self.invoke("memory_archive", {
            "id": note["id"], "expected": 4}).result["archived"])
        self.assertFalse(self.invoke("memory_restore", {
            "id": note["id"], "expected": 5}).result["archived"])
        versions = self.invoke("memory_versions", {"id": note["id"]}).result["versions"]
        self.assertEqual([v["version"] for v in versions], [6, 5, 4, 3, 2, 1])
        self.assertTrue(all(set(v) == {"version", "updated_at", "deleted"} for v in versions))
        reverted = self.invoke("memory_revert", {
            "id": note["id"], "expected": 6, "version": 1}).result
        self.assertEqual((reverted["title"], reverted["version"]), ("A", 7))
        self.assertEqual(self.store.scope("global").browse(area="all"), [])

    def test_conflict_mapped_separately_and_no_retry(self):
        counting = CountingEditor(self.editor)
        notes = MetaNotes(counting)
        tool = next(t for t in notes.tools if t.name == "memory_update")
        note = self.editor.invoke("memory_create", {"title": "A"})
        self.editor.invoke("memory_update", {"id": note["id"], "expected": 1, "title": "B"})
        out = tool.invoke({"id": note["id"], "expected": 1, "title": "lost"}, _ctx())
        self.assertEqual(out.result["error"], "version_conflict")
        self.assertIn("reread", out.result["detail"].lower())
        self.assertNotIn("Conflict", str(out.result))
        self.assertEqual(len(counting.calls), 1)  # exactly one delegation, no retry
        self.assertEqual(self.scope.read(note["id"])["title"], "B")

    def test_validation_errors_generic_and_no_leak(self):
        bad = [
            ("memory_create", {"title": ""}),
            ("memory_create", {"title": "x" * 257}),
            ("memory_create", {"title": "ok", "scope": "global"}),
            ("memory_create", {"title": "ok", "links": ["a", "a"]}),
            ("memory_update", {"id": "missing", "expected": 1, "title": "t"}),
            ("memory_update", {"id": "x", "expected": True, "title": "t"}),
            ("memory_update", {"id": "x", "expected": 1}),
            ("memory_versions", {"id": "x", "offset": -1}),
            ("memory_revert", {"id": "x", "expected": 1, "version": 0}),
        ]
        for name, args in bad:
            with self.subTest(name=name, args=str(args)[:50]):
                self.assertEqual(self.invoke(name, args).result, {"error": "invalid_edit"})
        self.assertEqual(self.scope.browse(area="all"), [])

    def test_unexpected_storage_and_io_failures_propagate(self):
        for exc in (sqlite3.Error("secret storage detail"), OSError("secret io detail")):
            with self.subTest(exc=type(exc).__name__):
                notes = MetaNotes(RaisingEditor(exc))
                tool = next(t for t in notes.tools if t.name == "memory_create")
                with self.assertRaises(type(exc)):
                    tool.invoke({"title": "A"}, _ctx())

    # --- real assemble harness with fake provider ---
    def test_harness_allowlist_denies_mutation_and_create_happens_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            store = MemoryStore()  # synthetic in-memory store only
            self.addCleanup(store.close)
            editor = NoteEditor(store, SCOPE)
            requests = []

            def make_agent(session_name, steps):
                class FakeProvider(Backend):
                    def worker_completion(self, messages, **options):
                        schema = options["response_format"]["json_schema"]["schema"]
                        names = [s["properties"]["action"]["const"]
                                 for s in schema.get("anyOf", [schema])]
                        requests.append(names)
                        return ProviderTurn(json.dumps(next(steps)), "reasoning", "stop",
                                            prompt_tokens=100)
                provider = FakeProvider()
                return assemble(ModelModule(provider), work, root / session_name, "test",
                                backend=provider, project=False, shell=False,
                                request_trace=False, reasoning_loop=False,
                                extensions=lambda **kw: [MetaNotes(editor)],
                                tool_allowlist=["memory_create", "finish"])

            existing = store.scope(SCOPE).create("Existing")
            denied = iter([{"action": "memory_archive", "id": existing["id"], "expected": 1},
                           {"action": "finish", "summary": "recovered"}])
            with patch.object(editor, "invoke", wraps=editor.invoke) as dispatch:
                with make_agent("session-denied", denied) as agent:
                    self.assertEqual(agent.chat("test"), "recovered")
                    self.assertEqual(agent.session.read_history()[0]["result"]["value"]["error"], "invalid_action")
                dispatch.assert_not_called()
            self.assertEqual(store.scope(SCOPE).read(existing["id"]), existing)

            allowed = iter([
                {"action": "memory_create", "title": "Once"},
                {"action": "finish", "summary": "ok"},
            ])
            with make_agent("session-allowed", allowed) as agent:
                self.assertEqual(agent.chat("test"), "ok")
            entries = store.scope(SCOPE).browse(area="all")
            self.assertEqual([(e["title"], e["version"]) for e in entries], [("Existing", 1), ("Once", 1)])
            self.assertTrue(requests)
            for names in requests:
                self.assertEqual(set(names), {"memory_create", "finish"})


    def session(self, root, editor, steps, resume=False):
        class Provider:
            def worker_completion(self, messages, **options):
                return ProviderTurn(json.dumps(next(steps)), "", "stop")

        work = root / "work"
        work.mkdir(exist_ok=True)
        return assemble(ModelModule(Provider()), work, root / "session", "edit",
                        backend=Backend(), project=False, shell=False, resume=resume,
                        extensions=lambda **kw: [MetaNotes(editor)],
                        tool_allowlist=["memory_create", "memory_update", "finish"])

    def test_resume_rejects_another_editor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steps = iter([dict(action="memory_create", title="once"), dict(action="finish", summary="ok")])
            with self.session(root, self.editor, steps) as agent:
                self.assertEqual(agent.chat("edit"), "ok")
            with self.session(root, self.editor, iter(()), True) as restored:
                self.assertEqual(restored.modules["journal"].finished, "ok")
            self.assertEqual(len(self.scope.browse()), 1)
            other = MemoryStore()
            self.addCleanup(other.close)
            for editor in (NoteEditor(self.store, "other"), NoteEditor(other, SCOPE)):
                with self.assertRaisesRegex(AgentError, "mismatch"):
                    with self.session(root, editor, iter(()), True):
                        self.fail("restored a different editor")

    def test_uncertain_commit_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            invoke = self.editor.invoke

            def lost_reply(name, args):
                invoke(name, args)
                raise OSError("reply lost after commit")

            with patch.object(self.editor, "invoke", side_effect=lost_reply) as dispatch:
                with self.session(root, self.editor, iter([dict(action="memory_create", title="once")])) as agent:
                    with self.assertRaisesRegex(OSError, "reply lost"):
                        agent.chat("edit")
                with self.assertRaisesRegex(AgentError, "Uncertain action"):
                    with self.session(root, self.editor, iter(()), True):
                        self.fail("resumed an uncertain write")
                dispatch.assert_called_once()
            self.assertEqual(len(self.scope.browse()), 1)

    def test_conflict_returned_to_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = self.scope.create("first")["id"]
            self.scope.update(key, 1, title="second")
            steps = iter([dict(action="memory_update", id=key, expected=1, title="stale"),
                          dict(action="finish", summary="conflict")])
            with self.session(Path(tmp), self.editor, steps) as agent:
                self.assertEqual(agent.chat("edit"), "conflict")
                self.assertEqual(agent.session.read_history()[0]["result"]["value"]["error"], "version_conflict")
            self.assertEqual(self.scope.read(key)["version"], 2)
            self.assertEqual(self.scope.read(key)["title"], "second")

    def test_no_implicit_authority_or_workspace_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()

            class Provider:
                def worker_completion(self, *args, **kwargs):
                    raise AssertionError("Unexpected generation")

            with self.assertRaisesRegex(ValueError, "explicit tool_allowlist"):
                assemble(ModelModule(Provider()), work, root / "session", "edit",
                         backend=Backend(), project=False, shell=False,
                         extensions=lambda **kw: [self.notes])
            for directory in (work, root / "session"):
                unsafe = MemoryStore(directory)
                try:
                    with self.assertRaisesRegex(ValueError, "outside"):
                        self.session(root, NoteEditor(unsafe, SCOPE), iter(()))
                finally:
                    unsafe.close()
