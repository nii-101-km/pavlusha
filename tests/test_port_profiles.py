import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavlusha.assembly_config import load_assembly
from pavlusha_web.__main__ import Launcher


def _examples_dir():
    here = Path(__file__).resolve().parent
    for candidate in (here, here.parent / "examples"):
        if (candidate / "nemochonk.task.config.json").is_file():
            return candidate
    raise AssertionError("ported examples not found")


EXAMPLES = _examples_dir()

# name -> (backend, url, model, temperature, max_tokens, reasoning_effort, action_format, context_tokens)
PRIORITY = {
    "nemochonk.task.config.json": (
        "ninfer",
        "http://127.0.0.1:18081/v1",
        "nano",
        0,
        8192,
        "high",
        "strict_tool",
        32768,
    ),
    "qwen4.task.config.json": (
        "ninfer",
        "http://127.0.0.1:8080/v1",
        "qwen4-35b-a3b",
        0,
        8192,
        "medium",
        "json_schema",
        32768,
    ),
    "glimmer.full.config.json": (
        "llama-cpp",
        "http://127.0.0.1:18087/v1",
        "glimmer",
        0,
        8192,
        "medium",
        "json_schema",
        32768,
    ),
    "qwen4.ninfer.config.json": (
        "ninfer",
        "http://127.0.0.1:8080/v1",
        "qwen4-35b-a3b",
        0.3,
        8192,
        "xhigh",
        "json_schema",
        32768,
    ),
}


class PortedProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.work = self.root / "work"
        self.work.mkdir()

    def test_unmanaged_examples_assemble_without_hardware_grants(self):
        import shutil

        # Use a private copy because collaboration creates its database beside the profile.
        examples = self.root / "examples"
        shutil.copytree(EXAMPLES, examples, ignore=shutil.ignore_patterns("*.sqlite*"))
        for path in sorted(examples.glob("*.config.json")):
            with self.subTest(name=path.name):
                config, options, plan, _, _ = load_assembly(path, self.work)
                if "llama_server" in options:
                    continue
                with patch("socket.create_connection", side_effect=AssertionError("network")), \
                     patch("pavlusha.services.browser.load_browser_adapter"), \
                     patch("subprocess.Popen", side_effect=AssertionError("process")), \
                     plan.assemble(config, self.work, self.root / path.stem, "check", **options) as agent:
                    self.assertNotIn("gpu_shell", agent.modules)

    def test_priority_profiles_load_without_server(self):
        for name, expected in PRIORITY.items():
            with self.subTest(name=name):
                config, options, plan, _, _ = load_assembly(EXAMPLES / name, self.work)
                backend, url, model, temp, max_tokens, effort, action_format, ctx = expected
                self.assertEqual(config.backend, backend)
                self.assertEqual(config.url, url)
                self.assertEqual(config.model, model)
                self.assertEqual(config.temperature, temp)
                self.assertEqual(config.max_tokens, max_tokens)
                self.assertEqual(config.reasoning_effort, effort)
                self.assertEqual(config.action_format, action_format)
                self.assertEqual(options["context_tokens"], ctx)
                self.assertTrue(plan.options["ask"])
                raw = json.loads((EXAMPLES / name).read_text(encoding="utf-8"))
                self.assertNotIn("ninfer_strict_action_tool", raw["runtime"])
                self.assertEqual(raw["runtime"]["interactive"], True)

    def test_reject_legacy_ninfer_profile(self):
        path = self.root / "old.json"
        cfg = json.loads((EXAMPLES / "nemochonk.task.config.json").read_text())
        runtime = cfg["runtime"]
        runtime.pop("action_format")
        runtime["ninfer_strict_action_tool"] = True
        path.write_text(json.dumps(cfg))
        with self.assertRaises(ValueError):
            load_assembly(path, self.work)
        runtime["action_format"] = "json_schema"
        path.write_text(json.dumps(cfg))
        with self.assertRaises(ValueError):
            load_assembly(path, self.work)

    def test_no_classic_strict_flag_anywhere(self):
        for path in EXAMPLES.glob("*.config.json"):
            with self.subTest(path=path.name):
                load_assembly(path, self.work)
                self.assertNotIn("ninfer_strict_action_tool", path.read_text(encoding="utf-8"))

    def test_web_task_profiles_and_default(self):
        app = Launcher(self.root / "state", config_dirs=[EXAMPLES])
        profiles = app.task_profiles()
        self.assertEqual(len(profiles), 3)
        self.assertEqual(
            set(profiles.values()),
            {
                str((EXAMPLES / "glimmer.full.config.json").resolve()),
                str((EXAMPLES / "nemochonk.task.config.json").resolve()),
                str((EXAMPLES / "qwen4.task.config.json").resolve()),
            },
        )
        self.assertEqual(app.default_config(), str((EXAMPLES / "qwen4.ninfer.config.json").resolve()))

    def test_module_catalog_and_launch_preserves_settings(self):
        app = Launcher(self.root / "state", config_dirs=[EXAMPLES])
        path = EXAMPLES / "nemochonk.task.config.json"
        before = path.read_text(encoding="utf-8")
        enabled = {m["factory"] for m in app.module_catalog(path) if m["enabled"]}
        self.assertIn("interactive", enabled)
        self.assertIn("project_state", enabled)
        chosen = [
            "shell",
            "interactive",
        ]
        with patch("pavlusha_web.__main__.subprocess.Popen") as popen:
            app.launch(
                {"task": "test", "config": str(path), "workdir": str(self.work), "modules": chosen}
            )
        args = popen.call_args.args[0]
        derived = json.loads(Path(args[args.index("--config") + 1]).read_text(encoding="utf-8"))
        self.assertEqual([m["factory"] for m in derived["modules"]], chosen)
        self.assertEqual(derived["runtime"], json.loads(before)["runtime"])
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_template_roundtrip_with_ported_profile(self):
        app = Launcher(self.root / "state", config_dirs=[EXAMPLES])
        item = app.save_template(
            {
                "name": "Nemo",
                "task": "t",
                "config": str(EXAMPLES / "nemochonk.task.config.json"),
                "workdir": str(self.work),
            }
        )
        self.assertEqual(app.list_templates(), [item])

    def test_collaboration_pair_shares_database_and_is_non_interactive(self):
        plans = {}
        for name, participant, partner in (
            ("collaboration.bonsai.config.json", "bonsai", "inkling"),
            ("collaboration.inkling.config.json", "inkling", "bonsai"),
        ):
            with self.subTest(name=name):
                config, options, plan, _, _ = load_assembly(EXAMPLES / name, self.work)
                self.assertFalse(plan.options["ask"])
                self.assertEqual(config.timeout, 600)
                self.assertEqual(options["max_steps"], 25)
                collab = plan.options["collaboration"]
                self.assertEqual((collab["participant"], collab["partner"]), (participant, partner))
                plans[name] = collab["database"]
        self.assertEqual(
            plans["collaboration.bonsai.config.json"], plans["collaboration.inkling.config.json"]
        )
        self.assertEqual(plans["collaboration.bonsai.config.json"], EXAMPLES / "collaboration.sqlite")

    def test_expert_and_browser_use_loader_relative_resolution(self):
        _, _, plan, _, _ = load_assembly(EXAMPLES / "inkling.bonsai.expert.config.json", self.work)
        self.assertEqual(plan.options["expert_config"], EXAMPLES / "inkling.bonsai.expert.json")
        self.assertEqual(plan.options["browser_config"], EXAMPLES / "browser.json")
        self.assertFalse(plan.options["ask"])
        self.assertTrue((EXAMPLES / "inkling.bonsai.expert.json").is_file())

    def test_orchestration_dependency_resolves_to_ported_qwen_native(self):
        _, _, plan, _, _ = load_assembly(EXAMPLES / "arishka-pavlusha.config.json", self.work)
        self.assertEqual(plan.options["orchestration"]["modules"], EXAMPLES / "qwen.native.config.json")
        self.assertTrue((EXAMPLES / "qwen.native.config.json").is_file())


if __name__ == "__main__":
    unittest.main()
