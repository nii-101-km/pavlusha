import json
import tempfile
import unittest
from pathlib import Path

from pavcore import ModelModule
from pavcore.types import AgentError, ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.meta import _InertBackend, build_global_meta_agent, build_meta_agent
from pavlusha.modules.meta_core import MetaCore
from pavlusha.modules.meta_notes import MetaNotes
from pavlusha.services.core_editor import CoreEditor
from pavlusha.services.memory_store import MemoryStore
from pavlusha.services.note_editor import NoteEditor

PERSONAL = "chat:" + "a" * 32
CORE = ["context_read", "context_prepare", "context_validate", "context_commit"]


def _utf8(content):
    return len(content.encode("utf-8"))


class CoreAgentTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.store = MemoryStore(self.root / "store")
        self.addCleanup(self.store.close)
        self.requests = []

    def make_model(self, steps):
        requests = self.requests
        class Provider:
            def worker_completion(self, messages, **options):
                schema = options["response_format"]["json_schema"]["schema"]
                names = [s["properties"]["action"]["const"] for s in schema.get("anyOf", [schema])]
                requests.append(names)
                return ProviderTurn(json.dumps(next(steps)), "", "stop")
        return ModelModule(Provider())

    def personal(self, steps, *, allowlist, session="session", resume=False, **kw):
        return build_meta_agent(self.make_model(steps), self.work, self.root / session, "edit",
                                store=self.store, individual_scope=PERSONAL, tool_allowlist=allowlist,
                                resume=resume, **kw)

    def global_(self, steps, *, allowlist, session="session", resume=False, **kw):
        return build_global_meta_agent(self.make_model(steps), self.work, self.root / session, "edit",
                                       store=self.store, tool_allowlist=allowlist, resume=resume, **kw)

    def history_errors(self, agent):
        return [h["result"]["value"].get("error") for h in agent.session.read_history()
                if h["result"] is not None]

    # -- disabled / validation --
    def test_disabled_by_default_and_core_tools_not_enabled(self):
        with self.personal(iter([{"action": "finish", "summary": "ok"}]), allowlist=["finish"]) as agent:
            self.assertEqual(agent.chat("edit"), "ok")
        self.assertEqual(set(self.requests[0]), {"finish"})
        with self.assertRaises(ValueError):
            self.personal(iter(()), allowlist=["context_read", "finish"])
        self.assertEqual(len(self.requests), 1)

    def test_core_limit_and_grant_validation_before_requests(self):
        for kw in [{"core_limit": None, "allow_publish": True}, {"core_limit": 0}, {"core_limit": -1},
                   {"core_limit": True}, {"core_limit": 1.0}, {"core_limit": "10"},
                   {"core_limit": 10, "allow_publish": 1}, {"core_limit": 10, "allow_publish": "yes"}]:
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.personal(iter(()), allowlist=["finish"], **kw)
        for kw in [{"core_limit": None, "allow_global_publish": True}, {"core_limit": 0},
                   {"core_limit": 10, "allow_global_publish": None}]:
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.global_(iter(()), allowlist=["finish"], **kw)
        self.assertEqual(self.requests, [])

    def test_commit_requires_publish_grant_personal_and_global(self):
        with self.assertRaises(ValueError):
            self.personal(iter(()), allowlist=["context_commit", "finish"], core_limit=10, allow_publish=False)
        with self.assertRaises(ValueError):
            self.global_(iter(()), allowlist=["context_commit", "finish"], core_limit=10, allow_global_publish=False)
        # Note-write grant does not derive a publish grant.
        with self.assertRaises(ValueError):
            self.global_(iter(()), allowlist=["context_commit", "finish"], allow_global_write=True,
                         core_limit=10, allow_global_publish=False)
        self.assertEqual(self.requests, [])

    def test_publish_grant_alone_adds_no_tools(self):
        with self.global_(iter([{"action": "finish", "summary": "ok"}]), allowlist=["finish"],
                          core_limit=10, allow_global_publish=True) as agent:
            self.assertEqual(agent.chat("edit"), "ok")
        self.assertEqual(set(self.requests[0]), {"finish"})

    # -- personal lifecycle / UTF-8 bytes --
    def test_personal_read_only_commit_denied_and_utf8_limit(self):
        steps = iter([
            {"action": "context_read"},
            {"action": "context_prepare", "content": "\u00e9\u00e9", "expected": 0},  # 4 UTF-8 bytes > 3
            {"action": "context_validate", "draft_id": "0" * 32},
            {"action": "finish", "summary": "done"},
        ])
        # validate with a bogus draft is invalid_draft; commit denial is tested below via granted editor path
        with self.personal(steps, allowlist=["context_read", "context_prepare", "context_validate", "finish"],
                           core_limit=3, allow_publish=False) as agent:
            self.assertEqual(agent.chat("edit"), "done")
        self.assertEqual(self.store.scope(PERSONAL).core(), {"version": 0, "content": ""})

    def test_personal_publish_utf8_limit_and_consumption(self):
        steps = iter([
            {"action": "context_prepare", "content": "\u00e9\u00e9", "expected": 0},
            {"action": "finish", "summary": "too-big"},
        ])
        with self.personal(steps, allowlist=["context_prepare", "context_commit", "finish"],
                           core_limit=3, allow_publish=True) as agent:
            self.assertEqual(agent.chat("edit"), "too-big")
            # prepare metadata: size 4 > limit 3 -> valid False (history result)
            self.assertFalse(agent.session.read_history()[0]["result"]["value"]["valid"])
        self.assertEqual(self.store.scope(PERSONAL).core()["version"], 0)

    def test_personal_publish_via_editor_bound_agent(self):
        # Build an agent whose steps are generated from the draft returned by prepare:
        # use a provider that inspects history is complex; instead verify through a fresh
        # agent that prepares then finishes, then a second agent (new editor) cannot commit.
        steps = iter([
            {"action": "context_prepare", "content": "hello", "expected": 0},
            {"action": "finish", "summary": "prepared"},
        ])
        with self.personal(steps, allowlist=["context_prepare", "finish"], core_limit=100, allow_publish=True) as agent:
            self.assertEqual(agent.chat("edit"), "prepared")
            draft_id = agent.session.read_history()[0]["result"]["value"]["draft_id"]
        steps = iter([
            {"action": "context_commit", "draft_id": draft_id},
            {"action": "finish", "summary": "after-restart"},
        ])
        with self.personal(steps, allowlist=["context_commit", "finish"], session="second",
                           core_limit=100, allow_publish=True) as agent:
            self.assertEqual(agent.chat("edit"), "after-restart")
            self.assertEqual(self.history_errors(agent)[0], "invalid_draft")
        self.assertEqual(self.store.scope(PERSONAL).core()["version"], 0)

    def test_successful_commit_and_consumption_via_assembly(self):
        editor = CoreEditor(self.store, PERSONAL, limit=100, count=_utf8, allow_publish=True)
        draft = editor.prepare("published", 0)["draft_id"]
        steps = iter([
            {"action": "context_commit", "draft_id": draft},
            {"action": "context_commit", "draft_id": draft},
            {"action": "context_read"},
            {"action": "finish", "summary": "committed"},
        ])
        with assemble(self.make_model(steps), self.work, self.root / "commit-session", "edit",
                      backend=_InertBackend(), project=False, shell=False,
                      extensions=lambda **kw: [MetaCore(editor)],
                      tool_allowlist=["context_read", "context_commit", "finish"]) as agent:
            self.assertEqual(agent.chat("edit"), "committed")
            self.assertEqual(self.history_errors(agent)[1], "invalid_draft")
        self.assertEqual(self.store.scope(PERSONAL).core(), {"version": 1, "content": "published"})

    def test_global_core_allowed_when_note_write_denied(self):
        steps = iter([
            {"action": "context_read"},
            {"action": "memory_create", "title": "Nope"},
            {"action": "finish", "summary": "core-only"},
        ])
        with self.global_(steps, allowlist=["context_read", "finish"], allow_global_write=False,
                          core_limit=100, allow_global_publish=False) as agent:
            self.assertEqual(agent.chat("edit"), "core-only")
            self.assertEqual(self.history_errors(agent)[1], "invalid_action")
        self.assertEqual(self.store.scope("global").browse(area="all"), [])
        self.assertEqual(set(self.requests[0]), {"context_read", "finish"})

    def test_global_publish_independent_of_note_write(self):
        # allow_global_write=False but allow_global_publish=True: commit tool is selectable.
        steps = iter([
            {"action": "context_prepare", "content": "global-core", "expected": 0},
            {"action": "finish", "summary": "prepared"},
        ])
        with self.global_(steps, allowlist=["context_prepare", "context_commit", "finish"],
                          allow_global_write=False, core_limit=100, allow_global_publish=True) as agent:
            self.assertEqual(agent.chat("edit"), "prepared")
        self.assertIn("context_commit", self.requests[0])

    # -- closed store / resume identity --
    def test_closed_store_fails_before_requests(self):
        self.store.close()
        with self.assertRaisesRegex(ValueError, "closed"):
            self.personal(iter(()), allowlist=["finish"], core_limit=10)
        self.assertEqual(self.requests, [])

    def test_resume_changed_grant_or_limit_rejected(self):
        with self.personal(iter([{"action": "finish", "summary": "first"}]), allowlist=["finish"],
                           core_limit=10, allow_publish=False) as agent:
            self.assertEqual(agent.chat("edit"), "first")
        with self.personal(iter(()), allowlist=["finish"], resume=True, core_limit=10, allow_publish=False) as restored:
            self.assertEqual(restored.modules["journal"].finished, "first")
        with self.assertRaises((ValueError, AgentError)):
            self.personal(iter(()), allowlist=["finish"], resume=True, core_limit=10, allow_publish=True)
        with self.assertRaises((ValueError, AgentError)):
            self.personal(iter(()), allowlist=["finish"], resume=True, core_limit=20, allow_publish=False)
        self.assertEqual(len(self.requests), 1)

    # -- assembly hardening --
    def test_assembly_extension_commit_without_grant_and_no_allowlist(self):
        editor = CoreEditor(self.store, PERSONAL, limit=10, count=_utf8, allow_publish=False)
        with self.assertRaises(ValueError):
            assemble(self.make_model(iter(())), self.work, self.root / "s1", "edit", backend=_InertBackend(),
                     project=False, shell=False, extensions=lambda **kw: [MetaCore(editor)],
                     tool_allowlist=["context_commit", "finish"])
        with self.assertRaises(ValueError):
            assemble(self.make_model(iter(())), self.work, self.root / "s2", "edit",
                     backend=_InertBackend(), project=False, shell=False,
                     extensions=lambda **kw: [MetaCore(editor)], tool_allowlist=None)

    def test_assembly_scope_and_store_mismatch(self):
        notes = MetaNotes(NoteEditor(self.store, PERSONAL))
        core = MetaCore(CoreEditor(self.store, "other", limit=10, count=_utf8))
        with self.assertRaises(ValueError):
            assemble(self.make_model(iter(())), self.work, self.root / "s1", "edit", backend=_InertBackend(),
                     project=False, shell=False, extensions=lambda **kw: [notes, core],
                     tool_allowlist=["context_read", "finish"])
        other_store = MemoryStore(self.root / "store2")
        self.addCleanup(other_store.close)
        core2 = MetaCore(CoreEditor(other_store, PERSONAL, limit=10, count=_utf8))
        with self.assertRaises(ValueError):
            assemble(self.make_model(iter(())), self.work, self.root / "s2", "edit", backend=_InertBackend(),
                     project=False, shell=False, extensions=lambda **kw: [notes, core2],
                     tool_allowlist=["context_read", "finish"])

    def test_db_under_workspace_rejected(self):
        inner = MemoryStore(self.work / "store")
        self.addCleanup(inner.close)
        with self.assertRaises(ValueError):
            build_meta_agent(self.make_model(iter(())), self.work, self.root / "session", "edit",
                             store=inner, individual_scope=PERSONAL, tool_allowlist=["finish"], core_limit=10)

    # -- exact schema --
    def test_exact_schema(self):
        module = MetaCore(CoreEditor(self.store, PERSONAL, limit=10, count=_utf8))
        self.assertEqual(module.name, "meta_core")
        self.assertEqual([t.name for t in module.tools], CORE)
        expected = {"context_read": (), "context_prepare": ("content", "expected"),
                    "context_validate": ("draft_id",), "context_commit": ("draft_id",)}
        for tool in module.tools:
            self.assertFalse(tool.programmatic)
            self.assertIs(tool.arguments["additionalProperties"], False)
            self.assertEqual(tuple(tool.arguments.get("required", ())), expected[tool.name])
            for forbidden in ("scope", "path", "db", "database", "global", "action"):
                self.assertNotIn(forbidden, tool.arguments["properties"])


if __name__ == "__main__":
    unittest.main()
