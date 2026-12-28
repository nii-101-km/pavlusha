import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavlusha_web.__main__ import Launcher


class WebLauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.config = self.base / "config.json"
        self.config.write_text(
            json.dumps({"runtime": {"backend": "ninfer", "model": "qwen"}, "modules": []})
        )
        self.app = Launcher(self.base / "state")
        self.values = {
            "task": "Проверить; $(not a shell)",
            "config": str(self.config),
            "workdir": str(self.base / "work"),
        }

    def test_template_roundtrip_and_update(self):
        item = self.app.save_template({"name": "Модель", **self.values})
        self.assertEqual(self.app.list_templates(), [item])
        updated = self.app.save_template({**item, "task": "новая задача"})
        self.assertEqual(item["id"], updated["id"])
        self.assertEqual(len(self.app.list_templates()), 1)
        self.assertEqual(self.app.list_templates()[0]["task"], "новая задача")

    def test_launch_passes_config_and_task_as_arguments(self):
        with patch("pavlusha_web.__main__.subprocess.Popen") as popen:
            result = self.app.launch(self.values)
        args = popen.call_args.args[0]
        self.assertEqual(args[args.index("--config") + 1], str(self.config))
        self.assertEqual(args[-1], self.values["task"])
        self.assertNotIn("shell", popen.call_args.kwargs)
        self.assertTrue(result["session"].startswith(str(self.app.sessions)))
        self.assertFalse(Path(result["session"]).exists())

    def test_rejects_bad_paths_and_overlapping_session(self):
        with self.assertRaises(ValueError):
            self.app.launch({**self.values, "config": "relative.json"})
        with self.assertRaises(ValueError):
            self.app.launch({**self.values, "workdir": str(self.app.data_dir)})
        with self.assertRaises(ValueError):
            self.app.save_template({"name": "bad", "id": "../escape", **self.values})

    def test_selected_modules_preserve_settings_and_relative_paths(self):
        original = {
            "runtime": {"backend": "llama-cpp", "model": "qwen", "llama_server_config": "server.json"},
            "module_base_dir": "assets",
            "modules": [
                {"factory": "shell", "settings": {"x": 7}},
                {"factory": "images"},
            ],
        }
        self.config.write_text(json.dumps(original))
        chosen = [
            "shell",
            "project_map",
        ]
        with patch("pavlusha_web.__main__.subprocess.Popen") as popen:
            self.app.launch({**self.values, "modules": chosen})
        args = popen.call_args.args[0]
        derived = json.loads(Path(args[args.index("--config") + 1]).read_text())
        self.assertEqual(derived["modules"], [original["modules"][0], {"factory": chosen[1]}])
        self.assertEqual(derived["module_base_dir"], str(self.base / "assets"))
        self.assertEqual(derived["runtime"]["llama_server_config"], str(self.base / "server.json"))
        self.assertEqual(json.loads(self.config.read_text()), original)

    def test_interactive_needs_interactive_module(self):
        self.config.write_text(
            json.dumps({"runtime": {"model": "x", "interactive": True}, "modules": []})
        )
        with self.assertRaisesRegex(ValueError, "interactive"):
            self.app.launch({**self.values, "modules": []})

    def test_defaults_to_local_qwen_ninfer(self):
        local = self.base / "local"
        examples = self.base / "examples"
        local.mkdir()
        examples.mkdir()
        qwen = {"runtime": {"backend": "ninfer", "model": "qwen4-35b-a3b"}, "modules": []}
        for directory in (local, examples):
            (directory / "qwen4.ninfer.config.json").write_text(json.dumps(qwen))
        (local / "invalid.json").write_text("{}")
        (local / "other.json").write_text(json.dumps({"runtime": {"model": "other"}, "modules": []}))
        app = Launcher(self.base / "other-state", config_dirs=[local, examples])
        self.assertEqual(app.default_config(), str(local / "qwen4.ninfer.config.json"))

    def test_builtin_and_external_factory(self):
        entries = [
            {"factory": "interactive"},
            {"factory": "custom:build", "settings": {"key": 1}},
        ]
        self.config.write_text(json.dumps({"runtime": {"interactive": True}, "modules": entries}))
        catalog = self.app.module_catalog(self.config)
        self.assertEqual(
            [x["factory"] for x in catalog if x["enabled"]], ["interactive", "custom:build"]
        )
        with patch("pavlusha_web.__main__.subprocess.Popen") as popen:
            self.app.launch(dict(self.values, modules=["interactive", "custom:build"]))
        args = popen.call_args.args[0]
        self.assertEqual(args[4:7], ["-I", "-m", "pavlusha_web.terminal"])
        self.assertNotIn("env", popen.call_args.kwargs)
        self.assertEqual(
            json.loads(Path(args[args.index("--config") + 1]).read_text())["modules"], entries
        )
        with self.assertRaises(ValueError):
            self.app.launch(dict(self.values, modules=["interactive", entries[0]["factory"]]))

    def test_terminal(self):
        import sys

        from pavlusha_web import terminal

        args = ["--workdir", "/path with spaces", "--", "--task; $(no)"]
        for code, expected in [(17, 17), (OSError("test"), 1)]:
            with (
                patch.object(sys, "argv", ["terminal", *args]),
                patch("subprocess.call", side_effect=[code]) as call,
                patch("builtins.input", side_effect=EOFError),
                patch("builtins.print"),
            ):
                self.assertEqual(terminal.main(), expected)
                call.assert_called_once_with([sys.executable, "-I", "-m", "pavlusha", *args])
