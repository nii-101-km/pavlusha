import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavcore import ModelModule
from pavcore.types import AgentError, ProviderTurn
from pavlusha.assembly_config import load_assembly
from pavlusha.loader import load_manifest
from pavlusha.preview import preview, PreviewError
from pavlusha.services.memory_store import MemoryStore


class MemoryProfileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.session = self.root / "session"
        self.db = self.root / "personal"
        self.path = self.root / "profile.json"
        self.requests = []

    def profile(self, *, runtime=True, **changes):
        settings = dict(directory="personal", individual_scope="test")
        settings.update(changes)
        data = dict(modules=[dict(factory="memory", settings=settings), dict(factory="finish")])
        if runtime:
            data["runtime"] = {"preset": "glimmer-task"}
        self.path.write_text(json.dumps(data))
        if runtime:
            return load_assembly(self.path, self.work)[2]
        return load_manifest(self.path, self.work)[0]

    def worker_completion(self, messages, **options):
        self.requests.append(messages)
        return ProviderTurn(json.dumps(next(self.steps)), "", "stop")

    def agent(self, plan, **options):
        return plan.assemble(ModelModule(self), self.work, self.session, "task", **options)

    def test_ordinary_profile_cannot_grant_maintenance(self):
        for name in ("memory_create", "memory_update", "memory_delete", "memory_revert", "context_commit"):
            self.profile()
            data = json.loads(self.path.read_text())
            data["tool_allowlist"] = ["finish", name]
            self.path.write_text(json.dumps(data))
            plan = load_assembly(self.path, self.work)[2]
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "subset"):
                self.agent(plan)
        self.assertFalse(self.db.exists())
        self.assertFalse(self.session.exists())

    def test_ordinary_agent_cannot_write_by_naming_a_meta_action(self):
        self.steps = iter([dict(action="memory_create", title="not authorized"),
                           dict(action="finish", summary="ok")])
        with self.agent(self.profile()) as agent:
            retries = []

            def observe(event, data):
                if event == "generation_retry":
                    retries.append(data["reason"])

            self.assertEqual(agent.chat("task", on_event=observe), "ok")
            self.assertEqual(retries, ["unknown_action"])
            actions = [t["action"]["action"] for t in agent.session.read_history() if t["action"]]
            self.assertEqual(actions, ["finish"])
            store = agent.modules["memory_database"].store
            for name in ("test", "global"):
                self.assertEqual(store.scope(name).browse(area="all"), [])
                self.assertEqual(store.scope(name).core()["version"], 0)

    def test_create_read_and_close(self):
        plan = self.profile()
        self.assertFalse(self.session.exists())
        self.assertFalse(self.db.exists())
        self.steps = iter([dict(action="memory_search", scope="individual", query="note"),
                           dict(action="finish", summary="ok")])
        with self.agent(plan) as agent:
            store = agent.modules["memory_database"].store
            scope = store.scope("test")
            scope.create("note found")
            scope.publish("private core", 0)
            self.assertEqual(agent.chat("task"), "ok")
        self.assertIn("note found", str(self.requests))
        self.assertNotIn("private core", str(self.requests))
        with self.assertRaises(sqlite3.ProgrammingError):
            scope.core()
        self.assertEqual(self.db.stat().st_mode & 0o077, 0)
        with self.agent(plan, resume=True) as restored:
            self.assertEqual(restored.modules["journal"].finished, "ok")

    def test_modules_explicit_prefix(self):
        plan = self.profile(runtime=False, include_cores=True)
        self.steps = iter([dict(action="finish", summary="ok")])
        with self.agent(plan, tool_allowlist=["finish"]) as agent:
            agent.modules["memory_database"].store.scope("test").publish("personal core", 0)
            self.assertEqual(agent.chat("task"), "ok")
        self.assertIn("personal core", str(self.requests))

    def test_invalid_before_sqlite(self):
        for changes in (dict(directory="work/mem"), dict(directory="session/mem"),
                        dict(include_cores=1), dict(individual_scope="global")):
            with self.subTest(changes=changes), patch("sqlite3.connect", side_effect=AssertionError):
                with self.assertRaises(ValueError):
                    self.agent(self.profile(**changes))
        self.assertFalse(self.session.exists())
        self.assertFalse(self.db.exists())

    def test_resume_missing_db_never_creates_replacement(self):
        with self.assertRaisesRegex(AgentError, "original memory database"):
            self.agent(self.profile(), resume=True)
        self.assertFalse(self.db.exists())

    def test_shared_system_mount_rejected_before_creation(self):
        with patch("pavlusha.backends.bubblewrap.sandbox._existing_system_paths", return_value=[str(self.root)]):
            with self.assertRaisesRegex(ValueError, "shared system"):
                self.agent(self.profile())
        self.assertFalse(self.db.exists())

    def test_preview_never_opens_memory(self):
        self.profile(include_cores=True)
        with patch("sqlite3.connect", side_effect=AssertionError), self.assertRaises(PreviewError):
            preview(self.path)
        self.assertFalse(self.db.exists())

    def test_failed_resume_closes_store(self):
        with self.agent(self.profile()) as agent:
            self.steps = iter([dict(action="finish", summary="ok")])
            agent.chat("task")
        stores = []

        def capture(path):
            stores.append(MemoryStore(path))
            return stores[-1]

        with patch("pavlusha.modules.memory.MemoryStore", side_effect=capture, filename=MemoryStore.filename):
            with self.assertRaisesRegex(AgentError, "mismatch"):
                self.agent(self.profile(individual_scope="other"), resume=True)
        self.assertEqual(len(stores), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            stores[0].scope("test").core()
