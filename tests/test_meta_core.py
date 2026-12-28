import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from pavcore import ModelModule
from pavcore.types import AgentError, ProviderTurn
from pavcore.tools import InvocationContext
from pavlusha.assembly import assemble
from pavlusha.meta import _InertBackend

from pavlusha.modules.meta_core import MetaCore
from pavlusha.services.core_editor import CoreEditor, GlobalCoreEditor
from pavlusha.services.memory_store import MemoryStore

NAMES = ["context_read", "context_prepare", "context_validate", "context_commit"]
_MAX_INTEGER = 2**63 - 1


def _len_count(content):
    return len(content)


def _ctx():
    return InvocationContext(session_id="session", turn_id=1, context_epoch=0, response={})


class MetaCoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = MemoryStore(self._tmp.name)  # synthetic temp store only
        self.addCleanup(self.store.close)

    def _editor(self, scope="alice", **kwargs):
        kwargs.setdefault("limit", 100)
        kwargs.setdefault("count", _len_count)
        return CoreEditor(self.store, scope, **kwargs)

    def _global(self, **kwargs):
        kwargs.setdefault("limit", 100)
        kwargs.setdefault("count", _len_count)
        return GlobalCoreEditor(self.store, **kwargs)

    def _module(self, editor=None):
        return MetaCore(editor if editor is not None else self._editor(allow_publish=True))

    def invoke(self, module, name, args):
        tool = next(t for t in module.tools if t.name == name)
        return tool.invoke(args, _ctx())

    # --- construction / declarations ---
    def test_constructor_requires_bound_core_editor(self):
        for bad in (None, object(), 42, self.store):
            with self.subTest(bad=type(bad).__name__), self.assertRaises(TypeError):
                MetaCore(bad)
        # A duck-typed fake is not a pre-bound editor.
        class Fake:
            def read(self, version=None): pass
            def prepare(self, content, expected): pass
            def validate(self, draft): pass
            def commit(self, draft): pass
        with self.assertRaises(TypeError):
            MetaCore(Fake())
        self.assertIsInstance(MetaCore(self._editor()), MetaCore)
        self.assertIsInstance(MetaCore(self._global()), MetaCore)

    def test_exactly_four_non_programmatic_tools(self):
        module = self._module()
        self.assertEqual(module.name, "meta_core")
        self.assertEqual([t.name for t in module.tools], NAMES)
        for tool in module.tools:
            self.assertFalse(tool.programmatic)
            self.assertFalse(tool.accepts_tool_calls)
            self.assertIs(tool.arguments["additionalProperties"], False)
            self.assertEqual(tool.arguments["type"], "object")
            for forbidden in ("scope", "path", "db", "database", "global",
                              "delete", "publish", "sleep", "history", "action"):
                self.assertNotIn(forbidden, tool.arguments["properties"])

    def test_exact_required_fields_and_bounds(self):
        by_name = {t.name: t for t in self._module().tools}
        self.assertEqual(by_name["context_read"].arguments["required"], [])
        self.assertEqual(set(by_name["context_read"].arguments["properties"]), {"version"})
        self.assertEqual(by_name["context_prepare"].arguments["required"],
                         ["content", "expected"])
        self.assertEqual(set(by_name["context_prepare"].arguments["properties"]),
                         {"content", "expected"})
        for name in ("context_validate", "context_commit"):
            self.assertEqual(by_name[name].arguments["required"], ["draft_id"])
            self.assertEqual(set(by_name[name].arguments["properties"]), {"draft_id"})
        version = by_name["context_read"].arguments["properties"]["version"]
        self.assertEqual((version["type"], version["minimum"], version["maximum"]),
                         ("integer", 0, _MAX_INTEGER))
        expected = by_name["context_prepare"].arguments["properties"]["expected"]
        self.assertEqual((expected["type"], expected["minimum"], expected["maximum"]),
                         ("integer", 0, _MAX_INTEGER))
        content = by_name["context_prepare"].arguments["properties"]["content"]
        self.assertEqual((content["type"], content["minLength"], content["maxLength"]),
                         ("string", 1, 32000))
        draft = by_name["context_validate"].arguments["properties"]["draft_id"]
        self.assertEqual((draft["type"], draft["minLength"], draft["maxLength"], draft["pattern"]),
                         ("string", 32, 32, r"^[0-9a-f]{32}$"))

    # --- lifecycle ---
    def test_successful_lifecycle_only_read_returns_content(self):
        module = self._module()
        self.assertEqual(self.invoke(module, "context_read", {}).result,
                         {"version": 0, "content": ""})
        self.assertEqual(self.invoke(module, "context_read", {"version": 0}).result,
                         {"version": 0, "content": ""})
        prepared = self.invoke(module, "context_prepare",
                               {"content": "hello\nworld", "expected": 0}).result
        self.assertEqual(set(prepared), {"draft_id", "valid", "size", "limit", "current", "expected"})
        self.assertNotIn("content", prepared)
        self.assertTrue(prepared["valid"])
        self.assertEqual((prepared["size"], prepared["limit"], prepared["current"], prepared["expected"]),
                         (11, 100, 0, 0))
        self.assertRegex(prepared["draft_id"], r"^[0-9a-f]{32}$")
        validated = self.invoke(module, "context_validate", {"draft_id": prepared["draft_id"]}).result
        self.assertEqual(validated, prepared)
        self.assertNotIn("content", validated)
        committed = self.invoke(module, "context_commit", {"draft_id": prepared["draft_id"]}).result
        self.assertNotIn("content", committed)
        self.assertEqual((committed["version"], committed["current"]), (1, 1))
        self.assertEqual(self.invoke(module, "context_read", {}).result,
                         {"version": 1, "content": "hello\nworld"})
        self.assertEqual(self.invoke(module, "context_read", {"version": 0}).result,
                         {"version": 0, "content": ""})

    def test_global_editor_lifecycle(self):
        module = self._module(self._global(allow_global_publish=True))
        prepared = self.invoke(module, "context_prepare", {"content": "shared", "expected": 0}).result
        self.assertTrue(prepared["valid"])
        self.assertEqual(self.invoke(module, "context_commit", {"draft_id": prepared["draft_id"]}).result["version"], 1)
        self.assertEqual(self.invoke(module, "context_read", {}).result,
                         {"version": 1, "content": "shared"})
        self.assertEqual(self.store.scope("alice").core(), {"version": 0, "content": ""})

    # --- denials ---
    def test_permission_denial_distinct_and_draft_not_consumed(self):
        for editor in (self._editor(), self._global()):  # both default to no grant
            with self.subTest(editor=type(editor).__name__):
                module = self._module(editor)
                prepared = self.invoke(module, "context_prepare", {"content": "secret", "expected": 0}).result
                self.assertTrue(prepared["valid"])
                self.assertEqual(self.invoke(module, "context_commit", {"draft_id": prepared["draft_id"]}).result,
                                 {"error": "permission_denied"})
                self.assertTrue(self.invoke(module, "context_validate", {"draft_id": prepared["draft_id"]}).result["valid"])
                self.assertEqual(self.invoke(module, "context_read", {}).result,
                                 {"version": 0, "content": ""})

    # --- strict runtime validation before editor calls ---
    def test_runtime_validation_rejects_before_editor_call(self):
        editor = self._editor(allow_publish=True)
        module = self._module(editor)
        bad = [
            ("context_read", {"version": True}), ("context_read", {"version": -1}),
            ("context_read", {"version": 1.0}), ("context_read", {"version": "0"}),
            ("context_read", {"version": None}), ("context_read", {"version": _MAX_INTEGER + 1}),
            ("context_read", {"scope": "global"}), ("context_read", {"version": 0, "extra": 1}),
            ("context_prepare", {"content": "ok"}), ("context_prepare", {"expected": 0}),
            ("context_prepare", {"content": "", "expected": 0}),
            ("context_prepare", {"content": "x" * 32001, "expected": 0}),
            ("context_prepare", {"content": 123, "expected": 0}),
            ("context_prepare", {"content": "ok", "expected": True}),
            ("context_prepare", {"content": "ok", "expected": -1}),
            ("context_prepare", {"content": "ok", "expected": 0, "scope": "alice"}),
            ("context_validate", {}), ("context_validate", {"draft_id": "0" * 31}),
            ("context_validate", {"draft_id": "0" * 33}), ("context_validate", {"draft_id": "A" * 32}),
            ("context_validate", {"draft_id": "g" * 32}), ("context_validate", {"draft_id": 42}),
            ("context_validate", {"draft_id": "0" * 32, "extra": 1}),
            ("context_commit", {"draft_id": "0" * 32 + "\n"}),
            ("context_commit", {"draft_id": "0" * 32, "expected": 0}),
        ]
        with patch.object(editor, "read", wraps=editor.read) as m_read, \
             patch.object(editor, "prepare", wraps=editor.prepare) as m_prepare, \
             patch.object(editor, "validate", wraps=editor.validate) as m_validate, \
             patch.object(editor, "commit", wraps=editor.commit) as m_commit:
            for name, args in bad:
                with self.subTest(name=name, args=str(args)[:60]):
                    self.assertEqual(self.invoke(module, name, args).result,
                                     {"error": "invalid_context"})
            for mock in (m_read, m_prepare, m_validate, m_commit):
                mock.assert_not_called()
        # Non-dict arguments are also rejected without an editor call.
        with patch.object(editor, "read", wraps=editor.read) as m_read:
            self.assertEqual(self.invoke(module, "context_read", None).result,
                             {"error": "invalid_context"})
            m_read.assert_not_called()

    def test_editor_value_errors_are_generic_and_do_not_leak(self):
        module = self._module()
        # Control characters / blank content are rejected by the editor.
        for content in ("", "   ", "a\x00b", "a\x7fb"):
            with self.subTest(content=repr(content)):
                self.assertEqual(self.invoke(module, "context_prepare", {"content": content, "expected": 0}).result,
                                 {"error": "invalid_context"})
        # Unknown version is an editor ValueError, mapped generically.
        self.assertEqual(self.invoke(module, "context_read", {"version": 99}).result,
                         {"error": "invalid_context"})
        # Unknown (well-formed) draft IDs are expired/unknown drafts.
        for name in ("context_validate", "context_commit"):
            out = self.invoke(module, name, {"draft_id": "0" * 32}).result
            self.assertEqual(out["error"], "invalid_draft")
            self.assertIn("prepare", out["detail"].lower())
            self.assertNotIn("Unknown draft", str(out))

    # --- conflicts ---
    def test_stale_conflict_mapped_separately_and_no_retry(self):
        first, second = self._editor(allow_publish=True), self._editor(allow_publish=True)
        first_module, second_module = self._module(first), self._module(second)
        d1 = self.invoke(first_module, "context_prepare", {"content": "first", "expected": 0}).result
        d2 = self.invoke(second_module, "context_prepare", {"content": "second", "expected": 0}).result
        self.assertEqual(self.invoke(first_module, "context_commit", {"draft_id": d1["draft_id"]}).result["version"], 1)
        self.assertFalse(self.invoke(second_module, "context_validate", {"draft_id": d2["draft_id"]}).result["valid"])
        with patch.object(second, "commit", wraps=second.commit) as commit:
            out = self.invoke(second_module, "context_commit", {"draft_id": d2["draft_id"]}).result
        self.assertEqual(out["error"], "version_conflict")
        self.assertIn("reread", out["detail"].lower())
        self.assertNotIn("Conflict", str(out))
        commit.assert_called_once()
        self.assertEqual(self.store.scope("alice").core(), {"version": 1, "content": "first"})

    def test_prepare_with_stale_expected_conflicts_on_commit(self):
        module = self._module()
        prepared = self.invoke(module, "context_prepare", {"content": "stale", "expected": 5}).result
        self.assertFalse(prepared["valid"])
        self.assertEqual(self.invoke(module, "context_commit", {"draft_id": prepared["draft_id"]}).result["error"],
                         "version_conflict")

    # --- supersession / replay / isolation ---
    def test_supersession_and_replay_rejected(self):
        module = self._module()
        old = self.invoke(module, "context_prepare", {"content": "old", "expected": 0}).result
        new = self.invoke(module, "context_prepare", {"content": "new", "expected": 0}).result
        self.assertNotEqual(old["draft_id"], new["draft_id"])
        self.assertEqual(self.invoke(module, "context_validate", {"draft_id": old["draft_id"]}).result["error"], "invalid_draft")
        self.assertEqual(self.invoke(module, "context_commit", {"draft_id": old["draft_id"]}).result["error"], "invalid_draft")
        self.assertEqual(self.invoke(module, "context_commit", {"draft_id": new["draft_id"]}).result["version"], 1)
        # Replay of the committed draft is rejected; version stays 1.
        self.assertEqual(self.invoke(module, "context_validate", {"draft_id": new["draft_id"]}).result["error"], "invalid_draft")
        self.assertEqual(self.invoke(module, "context_commit", {"draft_id": new["draft_id"]}).result["error"], "invalid_draft")
        self.assertEqual(self.invoke(module, "context_read", {}).result, {"version": 1, "content": "new"})

    def test_draft_from_other_editor_instance_rejected(self):
        owner, other = self._editor(allow_publish=True), self._editor(allow_publish=True)
        prepared = self.invoke(self._module(owner), "context_prepare", {"content": "mine", "expected": 0}).result
        self.assertEqual(self.invoke(self._module(other), "context_validate", {"draft_id": prepared["draft_id"]}).result["error"], "invalid_draft")
        self.assertEqual(self.invoke(self._module(other), "context_commit", {"draft_id": prepared["draft_id"]}).result["error"], "invalid_draft")
        self.assertEqual(self.invoke(self._module(owner), "context_commit", {"draft_id": prepared["draft_id"]}).result["version"], 1)

    def test_cross_scope_isolation(self):
        alice = self._module(self._editor("alice", allow_publish=True))
        bob = self._module(self._editor("bob", allow_publish=True))
        d = self.invoke(alice, "context_prepare", {"content": "alice core", "expected": 0}).result
        self.invoke(alice, "context_commit", {"draft_id": d["draft_id"]})
        self.assertEqual(self.invoke(bob, "context_read", {}).result, {"version": 0, "content": ""})
        d = self.invoke(bob, "context_prepare", {"content": "bob core", "expected": 0}).result
        self.invoke(bob, "context_commit", {"draft_id": d["draft_id"]})
        self.assertEqual(self.invoke(alice, "context_read", {}).result["content"], "alice core")
        self.assertEqual(self.invoke(bob, "context_read", {}).result["content"], "bob core")

    # --- propagation / lost reply ---
    def test_unexpected_storage_and_io_failures_propagate(self):
        editor = self._editor(allow_publish=True)
        module = self._module(editor)
        for exc in (sqlite3.Error("secret storage detail"), OSError("secret io detail"), RuntimeError("boom")):
            with self.subTest(exc=type(exc).__name__):
                with patch.object(editor, "read", side_effect=exc):
                    with self.assertRaises(type(exc)):
                        self.invoke(module, "context_read", {})

    def test_oversized_draft_remains_available(self):
        module = self._module(self._editor(limit=2, allow_publish=True))
        draft = self.invoke(module, "context_prepare", {"content": "abc", "expected": 0}).result
        args = {"draft_id": draft["draft_id"]}
        self.assertEqual(self.invoke(module, "context_commit", args).result, {"error": "draft_too_large"})
        self.assertEqual(self.invoke(module, "context_validate", args).result, draft)
        self.assertEqual(self.store.scope("alice").core()["version"], 0)

    def test_os_permission_failure_propagates(self):
        editor = self._editor(allow_publish=True)
        module = self._module(editor)
        with patch.object(editor, "commit", side_effect=PermissionError("storage unavailable")):
            with self.assertRaises(PermissionError):
                self.invoke(module, "context_commit", {"draft_id": "a" * 32})

    def test_lost_commit_reply_blocks_session_resume(self):
        root = Path(self._tmp.name)
        work = root / "work"
        work.mkdir()
        editor = self._editor(allow_publish=True)
        draft = editor.prepare("once", 0)
        commit = editor.commit
        steps = iter([dict(action="context_commit", draft_id=draft["draft_id"])])

        class Provider:
            def worker_completion(self, messages, **options):
                return ProviderTurn(json.dumps(next(steps)), "", "stop")

        def build(resume=False):
            return assemble(ModelModule(Provider()), work, root / "session", "edit",
                            backend=_InertBackend(), project=False, shell=False, resume=resume,
                            extensions=lambda **kw: [MetaCore(editor)],
                            tool_allowlist=["context_prepare", "context_commit", "finish"])

        def lose_reply(handle):
            commit(handle)
            raise OSError("reply lost")

        with patch.object(editor, "commit", side_effect=lose_reply) as dispatch:
            with build() as agent:
                with self.assertRaisesRegex(OSError, "reply lost"):
                    agent.chat("edit")
            with self.assertRaisesRegex(AgentError, "Uncertain action"):
                with build(True):
                    self.fail("restored uncertain publication")
            dispatch.assert_called_once()
        self.assertEqual(editor.read(), {"version": 1, "content": "once"})

    def test_no_double_commit_on_lost_reply(self):
        editor = self._editor(allow_publish=True)
        module = self._module(editor)
        prepared = self.invoke(module, "context_prepare", {"content": "once", "expected": 0}).result
        original_commit = editor.commit
        def lost_reply(draft):
            original_commit(draft)  # publish succeeds, then the reply is lost
            raise OSError("reply lost after commit")
        with patch.object(editor, "commit", side_effect=lost_reply) as dispatch:
            with self.assertRaisesRegex(OSError, "reply lost"):
                self.invoke(module, "context_commit", {"draft_id": prepared["draft_id"]})
        dispatch.assert_called_once()
        self.assertEqual(self.invoke(module, "context_read", {}).result, {"version": 1, "content": "once"})
        # The draft was consumed by the successful publish; a retry is an
        # expired draft, not a second publish.
        self.assertEqual(self.invoke(module, "context_commit", {"draft_id": prepared["draft_id"]}).result["error"], "invalid_draft")
        self.assertEqual(self.invoke(module, "context_read", {}).result["version"], 1)


if __name__ == "__main__":
    unittest.main()
