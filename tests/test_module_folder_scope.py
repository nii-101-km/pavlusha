import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pavcore import ModelModule, Module
from pavcore.types import ProviderTurn
from pavlusha.backends.bubblewrap import Bubblewrap
from pavlusha.backends.bubblewrap.folders import FolderPolicy
from pavlusha.loader import load_manifest
from pavlusha.services.sandbox import Capabilities


class Backend:
    capabilities = Capabilities("test", "/work", processes=True, read_files=True, workspace_tools=True)

    def start(self, workdir, access):
        self.access = access

    def close(self):
        pass


class Counter(Module):
    name = "counter"

    def start(self, modules):
        pass

    def close(self):
        pass


CALLS = []


def create(*, settings, context):
    CALLS.append(settings)
    return Counter()


class ModuleFolderScopeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / "work"
        (self.work / "data").mkdir(parents=True)
        self.session = self.root / "session"
        self.manifest = self.root / "manifest.json"
        self.folder_plan = FolderPolicy(("data",)).bind(self.work)

    def worker_completion(self, *args, **kwargs):
        return ProviderTurn(json.dumps(dict(action="finish", summary="done")), "", "stop")

    def plan(self, modules):
        self.manifest.write_text(json.dumps({"modules": modules}))
        plan, _ = load_manifest(self.manifest, self.work)
        return plan

    def restricted(self, plan, **options):
        return plan.assemble(
            ModelModule(self), self.work, self.session, "task",
            backend=Bubblewrap(folder_plan=self.folder_plan), **options,
        )

    def test_builtin_only_restricted(self):
        plan = self.plan([{"factory": "shell"}])
        self.assertEqual(plan.factories, ())
        with patch("pavlusha.loader.import_module") as imports:
            with self.restricted(plan, project=False) as agent:
                self.assertEqual(agent.chat("task"), "done")
        imports.assert_not_called()

    def test_external_factory_denied_before_import(self):
        CALLS.clear()
        plan = self.plan([{"factory": __name__ + ":create", "settings": {"items": [42]}}])
        self.assertTrue(plan.factories)
        with patch("pavlusha.loader.import_module") as imports:
            with self.assertRaisesRegex(ValueError, "Selected folders"):
                self.restricted(plan, project=False)
        imports.assert_not_called()
        self.assertEqual(CALLS, [])
        self.assertFalse(self.session.exists())

    def test_explicit_project_map_denied(self):
        plan = self.plan([{"factory": "project_map"}])
        with self.assertRaisesRegex(ValueError, "Selected folders"):
            self.restricted(plan, project=False)
        self.assertFalse(self.session.exists())

    def test_external_callback_unrestricted(self):
        CALLS.clear()
        plan = self.plan([{"factory": __name__ + ":create", "settings": {"items": [42]}}])
        with plan.assemble(
            ModelModule(self), self.work, self.session, "task", backend=Backend(), project=False
        ) as agent:
            self.assertIn("counter", agent.modules)
            self.assertEqual(agent.chat("task"), "done")
        self.assertEqual(CALLS, [{"items": [42]}])


if __name__ == "__main__":
    unittest.main()
