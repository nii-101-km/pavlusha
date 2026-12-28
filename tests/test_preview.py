import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavlusha import preview
from pavlusha.preview import PreviewError, preview as do_preview


def _write(tmp, name, modules, runtime=None):
    path = Path(tmp) / name
    path.write_text(json.dumps({"modules": modules, "runtime": runtime or {"preset": "glimmer-task"}}), encoding="utf-8")
    return path


class HelperTests(unittest.TestCase):
    def test_single_branch_schema(self):
        schema = {"properties": {"action": {"const": "finish"}}}
        self.assertEqual(preview._action_names(schema), ["finish"])

    def test_anyof_schema(self):
        schema = {"anyOf": [{"properties": {"action": {"const": n}}} for n in ("shell", "finish")]}
        self.assertEqual(preview._action_names(schema), ["shell", "finish"])

    def test_bad_schema_rejected(self):
        with self.assertRaises(PreviewError):
            preview._action_names({"anyOf": [{"properties": {}}]})

    def test_unsupported_module_rejected_before_assembly(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, "browser.json", [{"factory": "browser", "settings": {"config": "x"}}])
            with self.assertRaises(PreviewError):
                do_preview(path)

    def test_external_factory_and_server_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            ext = _write(tmp, "ext.json", [{"factory": "some_pkg:make"}])
            with self.assertRaises(PreviewError):
                do_preview(ext)
            srv = _write(tmp, "srv.json", [{"factory": "shell"}], {"llama_server": {"port": 1}})
            with self.assertRaises(PreviewError):
                do_preview(srv)


class RealPreviewTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name

    def _check_common(self, result):
        json.dumps(result, allow_nan=False)  # JSON-compatible
        self.assertIsInstance(result["system"], str)
        self.assertTrue(result["system"].strip())
        self.assertEqual(result["system_characters"], len(result["system"]))
        self.assertEqual(result["advertised"], preview._action_names(result["schema"]))
        self.assertTrue(set(result["available_now"]) <= set(result["advertised"]))
        self.assertTrue(set(result["advertised"]) <= set(result["declared"]))
        for tool in result["tools"]:
            self.assertEqual(tool["available_now"], tool["name"] in result["available_now"])

    def test_shell_and_finish_unrestricted(self):
        path = _write(self.tmp, "shell.json", [{"factory": "shell"}, {"factory": "finish"}])
        result = do_preview(path)
        self._check_common(result)
        self.assertIn("shell", result["advertised"])
        self.assertIn("finish", result["advertised"])
        self.assertEqual(result["available_now"], result["advertised"])

    def test_project_state_restricts_to_project_init(self):
        path = _write(self.tmp, "project.json", [
            {"factory": "project_state", "settings": {"review_every": 10}},
            {"factory": "shell"},
        ])
        result = do_preview(path)
        self._check_common(result)
        for name in ("project_init", "project_update", "project_review_complete", "finish", "shell"):
            self.assertIn(name, result["declared"])
            self.assertIn(name, result["advertised"])
        # restrict_turn on a fresh, uninitialized project state.
        self.assertEqual(result["available_now"], ["project_init"])

    def test_filesystem(self):
        path = _write(self.tmp, "fs.json", [{"factory": "filesystem"}])
        result = do_preview(path)
        self._check_common(result)
        self.assertTrue(result["advertised"])
        self.assertEqual(result["available_now"], result["advertised"])

    def test_no_network_or_dispatch(self):
        path = _write(self.tmp, "shell.json", [{"factory": "shell"}, {"factory": "finish"}])
        with patch("socket.socket", side_effect=AssertionError("network used")), \
             patch("socket.create_connection", side_effect=AssertionError("network used")):
            result = do_preview(path)  # probe raises before any dispatch
        self.assertIn("shell", result["advertised"])

    def test_full_glimmer_profile_without_starting_gui(self):
        path = Path(__file__).resolve().parents[1] / "examples/glimmer.full.config.json"
        with patch("subprocess.Popen", side_effect=AssertionError("process launched")), \
             patch("socket.create_connection", side_effect=AssertionError("network used")):
            result = do_preview(path)
        self.assertIn("gui_start", result["advertised"])
        self.assertEqual(result["available_now"], ["project_init"])

    def test_preview_matches_actual_first_request(self):
        from pavcore import ModelModule
        from pavlusha.assembly_config import load_assembly

        class Stop(Exception):
            pass

        class Capture:
            def worker_completion(self, messages, **options):
                self.system = messages[0]["content"]
                self.schema = options["response_format"]["json_schema"]["schema"]
                raise Stop

        path = _write(self.tmp, "project.json", [
            {"factory": name} for name in ("shell", "filesystem", "project_state",
                                          "processes", "project_map", "loop_detection")
        ], {"backend": "llama-cpp", "url": "http://localhost:9000/v1", "model": "demo",
            "network": False, "live": False, "request_trace": True})
        root = Path(self.tmp)
        work = root / "empty"
        work.mkdir()
        _, options, plan, _, _ = load_assembly(path, work)
        capture = Capture()
        with plan.assemble(ModelModule(capture), work, root / "session", "Preview", **options) as agent:
            with self.assertRaises(Stop):
                agent.chat("Preview")
        with patch("subprocess.Popen", side_effect=AssertionError("process launched")), \
             patch("pavcore.tools.TurnView.invoke", side_effect=AssertionError("tool called")), \
             patch("pavlusha.loader.import_module", side_effect=AssertionError("external factory")):
            result = do_preview(path)
        self.assertEqual(result["system"], capture.system)
        self.assertEqual(result["schema"], capture.schema)
        self.assertIn("shell", result["advertised"])
        self.assertEqual(result["available_now"], ["project_init"])

    def test_no_import_or_server_for_rejected_profiles(self):
        with patch("pavlusha.loader.import_module", side_effect=AssertionError("imported")), \
             patch("subprocess.Popen", side_effect=AssertionError("spawned")):
            for entry in [None, {"factory": []}, {"factory": "foreign:make"}]:
                with self.assertRaises(PreviewError):
                    do_preview(_write(self.tmp, "bad.json", [entry]))
            with self.assertRaises(PreviewError):
                do_preview(_write(self.tmp, "server.json", [], {
                    "preset": "glimmer-task", "llama_server_config": "private.json"}))

    def test_web_get_is_advertised_without_a_request(self):
        path = _write(self.tmp, "web.json", [
            {"factory": "web_get", "settings": {"allow_network": True}}])
        with patch("subprocess.Popen", side_effect=AssertionError("web request")):
            result = do_preview(path)
        self.assertIn("web_get", result["available_now"])
