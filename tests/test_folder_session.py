import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pavcore import ModelModule
from pavcore.types import AgentError, ProviderTurn
from pavlusha.assembly import assemble
from pavlusha.backends.bubblewrap import Bubblewrap
from pavlusha.backends.bubblewrap.folders import FolderPolicy


class FolderSessionTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name) / "work"
        (self.work / "data").mkdir(parents=True)
        self.session = self.work.parent / "session"
        self.plan = FolderPolicy(("data",)).bind(self.work)

    def worker_completion(self, *args, **kwargs):
        return ProviderTurn(json.dumps(dict(action="finish", summary="done")), "", "stop")

    def agent(self, plan, **options):
        return assemble(ModelModule(self), self.work, self.session, "task",
                        backend=Bubblewrap(folder_plan=plan), **options)

    def test_map_default(self):
        with self.agent(self.plan) as agent:
            self.assertNotIn("project_map", agent.modules)
        with self.agent(None) as agent:
            self.assertIn("project_map", agent.modules)

    def test_host_operations_refused(self):
        for name, value in (("project_map", True), ("android9", {}), ("orchestration", {}),
                            ("extensions", lambda **kw: self.fail("extension ran"))):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Selected folders"):
                self.agent(FolderPolicy().bind(self.work), **{name: value})
        self.assertFalse(self.session.exists())

    def test_resume_scope(self):
        with self.agent(self.plan, project=False) as agent:
            self.assertEqual(agent.chat("task"), "done")
        with self.agent(self.plan, project=False, resume=True) as agent:
            self.assertEqual(agent.chat("task"), "done")
        for plan in (None, FolderPolicy().bind(self.work), FolderPolicy((), ("data",)).bind(self.work)):
            with self.subTest(plan=plan), self.assertRaisesRegex(AgentError, "mismatch"):
                with self.agent(plan, project=False, resume=True) as agent:
                    agent.chat("task")
