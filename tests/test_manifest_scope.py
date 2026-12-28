import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavlusha.assembly_config import load_assembly
from pavlusha.loader import load_manifest
from pavlusha.preview import PreviewError, preview as do_preview

PROJECT = ["project_init", "project_update", "project_review_complete"]


_DEFAULT_RUNTIME = object()


def _write(tmp, name, modules, runtime=_DEFAULT_RUNTIME, **extra):
    path = Path(tmp) / name
    data = {"modules": modules, **extra}
    if runtime is _DEFAULT_RUNTIME:
        data["runtime"] = {"preset": "glimmer-task"}
    elif runtime is not None:
        data["runtime"] = runtime
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class ManifestScopeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.work = self.tmp / "work"
        self.work.mkdir()

    def _load(self, modules, **extra):
        return load_manifest(_write(self.tmp, "m.json", modules, runtime=None, **extra), self.work)

    def test_absent_leaves_previous_behavior(self):
        plan, _ = self._load([{"factory": "shell"}, {"factory": "finish"}])
        self.assertNotIn("tool_allowlist", plan.options)
        result = do_preview(_write(self.tmp, "p.json", [{"factory": "shell"}, {"factory": "finish"}]))
        self.assertIn("shell", result["advertised"])
        self.assertIn("finish", result["advertised"])
        self.assertEqual(result["available_now"], result["advertised"])

    def test_modules_and_config_pass_via_plan_options(self):
        plan, _ = self._load([{"factory": "shell"}, {"factory": "finish"}], tool_allowlist=["finish"])
        self.assertEqual(plan.options["tool_allowlist"], ["finish"])
        _, options, config_plan, _, _ = load_assembly(
            _write(self.tmp, "c.json", [{"factory": "shell"}, {"factory": "finish"}],
                   tool_allowlist=["finish"]), self.work)
        self.assertEqual(config_plan.options["tool_allowlist"], ["finish"])
        self.assertNotIn("tool_allowlist", options)

    def test_preview_declares_enabled_but_advertises_only_selected(self):
        result = do_preview(_write(self.tmp, "p.json", [{"factory": "shell"}, {"factory": "finish"}],
                                   tool_allowlist=["finish"]))
        self.assertIn("shell", result["declared"])
        self.assertIn("finish", result["declared"])
        self.assertEqual(result["advertised"], ["finish"])
        self.assertEqual(result["available_now"], ["finish"])
        self.assertEqual([t for t in result["tools"] if t["advertised"]],
                         [{"name": "finish", "declared": True, "advertised": True, "available_now": True}])

    def test_project_mandatory_grants_and_first_turn_phase(self):
        modules = [{"factory": "project_state", "settings": {"review_every": 10}},
                   {"factory": "shell"}]
        # Missing project grants (and finish) must fail in full validation.
        with self.assertRaises(PreviewError):
            do_preview(_write(self.tmp, "bad.json", modules, tool_allowlist=["shell"]))
        # All mandatory grants, shell excluded: declared but not advertised.
        result = do_preview(_write(self.tmp, "ok.json", modules,
                                   tool_allowlist=[*PROJECT, "finish"]))
        self.assertIn("shell", result["declared"])
        self.assertNotIn("shell", result["advertised"])
        self.assertEqual(result["available_now"], ["project_init"])
        # Shell granted too, but first turn still restricts to project_init.
        result = do_preview(_write(self.tmp, "ok2.json", modules,
                                   tool_allowlist=[*PROJECT, "shell", "finish"]))
        self.assertIn("shell", result["advertised"])
        self.assertEqual(result["available_now"], ["project_init"])

    def test_invalid_allowlist_values_rejected(self):
        for bad in [None, [], "finish", {"finish": True}, ["finish", "finish"],
                    ["bad-name"], [""], [123], [True], ["finish", None]]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self._load([{"factory": "finish"}], tool_allowlist=bad)

    def test_unknown_grant_rejected_by_full_validation(self):
        # Identifier-shaped but not enabled: loader accepts, preview/assemble rejects.
        plan, _ = self._load([{"factory": "shell"}, {"factory": "finish"}],
                             tool_allowlist=["finish", "no_such_tool"])
        self.assertEqual(plan.options["tool_allowlist"], ["finish", "no_such_tool"])
        with self.assertRaises(PreviewError):
            do_preview(_write(self.tmp, "u.json", [{"factory": "shell"}, {"factory": "finish"}],
                              tool_allowlist=["finish", "no_such_tool"]))

    def test_duplicate_json_keys_preserved(self):
        path = self.tmp / "dup.json"
        path.write_text('{"modules":[{"factory":"finish"}],"tool_allowlist":["finish"],'
                        '"tool_allowlist":["finish"]}', encoding="utf-8")
        with self.assertRaises(ValueError):
            load_manifest(path, self.work)
        path.write_text('{"modules":[],"modules":[],"tool_allowlist":["finish"]}', encoding="utf-8")
        with self.assertRaises(ValueError):
            load_manifest(path, self.work)

    def test_caller_conflict_rejected(self):
        plan, _ = self._load([{"factory": "finish"}], tool_allowlist=["finish"])
        with self.assertRaisesRegex(ValueError, "tool_allowlist"):
            plan.assemble(object(), self.work, self.tmp / "session", "task",
                          tool_allowlist=["finish"])

    def test_preview_matches_restricted_first_request(self):
        from pavcore import ModelModule
        from pavcore.types import ProviderTurn

        requests = []

        class Capture:
            def worker_completion(self, messages, **options):
                requests.append((messages[0]["content"], options["response_format"]["json_schema"]["schema"]))
                return ProviderTurn(json.dumps({"action": "finish", "summary": "done"}), "", "stop")

        source = Path(__file__).resolve().parents[1] / "examples/glimmer.task.config.json"
        data = json.loads(source.read_text())
        data["tool_allowlist"] = ["read_file", "list_directory", "finish"]
        path = self.tmp / "scoped.json"
        path.write_text(json.dumps(data))
        result = do_preview(path)
        _, options, plan, _, _ = load_assembly(path, self.work)
        with plan.assemble(ModelModule(Capture()), self.work, self.tmp / "session", "Preview", **options) as agent:
            self.assertEqual(agent.chat("Preview"), "done")
        self.assertEqual(requests, [(result["system"], result["schema"])])
        self.assertEqual(set(result["advertised"]), set(data["tool_allowlist"]))
        self.assertNotIn("ACTION write_file:", result["system"])

    def test_no_network(self):
        path = _write(self.tmp, "p.json", [{"factory": "shell"}, {"factory": "finish"}],
                      tool_allowlist=["finish"])
        with patch("socket.socket", side_effect=AssertionError("network used")), \
             patch("socket.create_connection", side_effect=AssertionError("network used")), \
             patch("subprocess.Popen", side_effect=AssertionError("process launched")):
            result = do_preview(path)
        self.assertEqual(result["advertised"], ["finish"])


if __name__ == "__main__":
    unittest.main()
