import json
import unittest
from pathlib import Path
from unittest.mock import patch

from pavlusha_web.permission_view import preview_permissions

SECRET = "private fixture text for redaction checks"

def _profile(modules=None, runtime=None, **extra):
    data = {"modules": modules if modules is not None else [
        {"factory": "shell", "settings": {"secret": SECRET, "timeout": 5}},
        {"factory": "filesystem"}],
        "runtime": runtime if runtime is not None else {"preset": "glimmer-task", "url": "http://secret.example/v1"}}
    data.update(extra)
    return json.dumps(data).encode()

class _FakePreview:
    def __init__(self, result=..., exc=None):
        self.result = result if result is not ... else {
            "system": SECRET, "schema": {"secret": SECRET},
            "tools": [{"name": "shell", "declared": True, "advertised": True, "available_now": True},
                      {"name": "finish", "declared": True, "advertised": True, "available_now": False},
                      {"name": "hidden", "declared": True, "advertised": False, "available_now": False}]}
        self.exc = exc; self.calls = []; self.captured = None; self.mode = None
    def __call__(self, path):
        self.calls.append(path); self.captured = Path(path).read_text(encoding="utf-8")
        self.mode = Path(path).stat().st_mode & 0o777
        if self.exc: raise self.exc
        return self.result

def _run(fake, profile, modules=None):
    with patch("pavlusha.preview.preview", fake):
        return preview_permissions(profile, modules)

class MockedTests(unittest.TestCase):
    def test_selection_preserves_settings_order_and_factory_fallback(self):
        fake = _FakePreview()
        result = _run(fake, _profile(), ["filesystem", "shell", "finish"])
        self.assertEqual(result, {"available": True, "tools": [
            {"name": "shell", "advertised": True, "available_now": True},
            {"name": "finish", "advertised": True, "available_now": False},
            {"name": "hidden", "advertised": False, "available_now": False}]})
        written = json.loads(fake.captured)
        self.assertEqual([m["factory"] for m in written["modules"]], ["filesystem", "shell", "finish"])
        self.assertEqual(written["modules"][1]["settings"], {"secret": SECRET, "timeout": 5})
        self.assertEqual(written["modules"][2], {"factory": "finish"})
        self.assertNotIn("module_base_dir", written)
        self.assertEqual(written["runtime"], {"preset": "glimmer-task", "url": "http://secret.example/v1"})
        self.assertEqual(len(fake.calls), 1)
    def test_none_selection_preserves_original(self):
        fake = _FakePreview(); _run(fake, _profile(), None)
        self.assertEqual(json.loads(fake.captured)["modules"], json.loads(_profile())["modules"])
    def test_existing_module_base_dir_and_runtime_preserved_for_preview_to_reject(self):
        # Helper must not strip them; fake preview sees them verbatim.
        fake = _FakePreview(); _run(fake, _profile(runtime={"llama_server": {"port": 1}}, module_base_dir="/secret/dir"), ["shell"])
        written = json.loads(fake.captured)
        self.assertEqual(written["module_base_dir"], "/secret/dir")
        self.assertEqual(written["runtime"], {"llama_server": {"port": 1}})
    def test_denied_and_unavailable_tools(self):
        fake = _FakePreview(result={"tools": [{"name": "shell", "advertised": True, "available_now": False},
                                              {"name": "finish", "advertised": False, "available_now": False}]})
        self.assertEqual(_run(fake, _profile(), None), {"available": True, "tools": [
            {"name": "shell", "advertised": True, "available_now": False},
            {"name": "finish", "advertised": False, "available_now": False}]})
    def test_private_data_excluded(self):
        result = _run(_FakePreview(), _profile(), None)
        self.assertNotIn(SECRET, json.dumps(result)); self.assertEqual(set(result), {"available", "tools"})
        self.assertTrue(all(set(t) == {"name", "advertised", "available_now"} for t in result["tools"]))
    def test_temp_cleanup_and_private_mode(self):
        fake = _FakePreview(); _run(fake, _profile(), None)
        self.assertFalse(Path(fake.calls[0]).exists()); self.assertEqual(fake.mode, 0o600)
    def test_preview_error_no_leak(self):
        self.assertEqual(_run(_FakePreview(exc=RuntimeError(SECRET)), _profile(), None), {"available": False, "tools": []})
    def test_invalid_preview_shape(self):
        for bad in [None, [], {"tools": "x"}, {"tools": [{"name": "bad name", "advertised": True, "available_now": True}]},
                    {"tools": [{"name": "shell", "advertised": 1, "available_now": True}]},
                    {"tools": [{"name": "x" * 129, "advertised": True, "available_now": True}]},
                    {"tools": [{"name": "caf\u00e9", "advertised": True, "available_now": True}]}]:
            self.assertEqual(_run(_FakePreview(result=bad), _profile(), None), {"available": False, "tools": []}, bad)
    def test_tool_cap_256(self):
        fake = _FakePreview(result={"tools": [{"name": f"tool_{i}", "advertised": True, "available_now": True} for i in range(300)]})
        result = _run(fake, _profile(), None); self.assertEqual(len(result["tools"]), 256)
    def test_malformed_inputs(self):
        cases = [
            ("not-bytes", None), (b"", None), (b"\xff", None), (b"[]", None), (b"{}", None),
            (b'{"modules": [{"factory": "shell"}, {"factory": "shell"}], "runtime": {}}', None),
            (b'{"modules": [{"factory": "shell"}], "modules": [], "runtime": {}}', None),
            (b'{"modules": [{"factory": "shell"}], "runtime": {"x": NaN}}', None),
            (b'{"modules": ["shell"], "runtime": {}}', None),
            (b'{"modules": [{"factory": 1}], "runtime": {}}', None),
            (b'{"modules": [], "runtime": []}', None),
            (_profile(), ["shell", "shell"]), (_profile(), "shell"), (_profile(), [1]), (_profile(), [""]),
            (_profile(), ("shell",)),
        ]
        for profile, modules in cases:
            fake = _FakePreview()
            self.assertEqual(_run(fake, profile, modules), {"available": False, "tools": []}, (profile, modules))
            self.assertEqual(fake.calls, [], (profile, modules))
        # Empty modules list is a valid shape; preview is consulted (fake succeeds).
        self.assertTrue(_run(_FakePreview(), b'{"modules": [], "runtime": {}}', None)["available"])

class RealPreviewTests(unittest.TestCase):
    def test_real_filesystem_and_finish(self):
        result = preview_permissions(_profile([{"factory": "filesystem"}, {"factory": "finish"}]), None)
        self.assertTrue(result["available"], result)
        by_name = {t["name"]: t for t in result["tools"]}
        for name in ("list_directory", "read_file", "find_text", "write_file", "replace_text"):
            self.assertTrue(by_name[name]["advertised"] and by_name[name]["available_now"])
        self.assertTrue(by_name["finish"]["advertised"] and by_name["finish"]["available_now"])
    def test_real_selection(self):
        result = preview_permissions(_profile([{"factory": "shell"}, {"factory": "filesystem"}]), ["filesystem"])
        self.assertTrue(result["available"])
        self.assertEqual({t["name"] for t in result["tools"]},
                         {"finish", "list_directory", "read_file", "find_text", "write_file", "replace_text"})

    def test_real_allowlist_without_connections_or_processes(self):
        profile = _profile([{"factory": "filesystem"}], tool_allowlist=["read_file", "finish"])
        with patch("socket.socket.connect") as connect, patch("subprocess.Popen") as popen:
            result = preview_permissions(profile, None)
        connect.assert_not_called()
        popen.assert_not_called()
        self.assertTrue(result["available"])
        for flag in ("advertised", "available_now"):
            self.assertEqual({t["name"] for t in result["tools"] if t[flag]}, {"read_file", "finish"})
        self.assertIn("write_file", {t["name"] for t in result["tools"]})

    def test_unsupported_external_profiles(self):
        for profile in [_profile([{"factory": "some_pkg:make"}]), _profile([{"factory": "shell"}], module_base_dir="/tmp/x"),
                        _profile([{"factory": "shell"}], runtime={"llama_server": {"port": 1}}),
                        _profile([{"factory": "browser"}])]:
            self.assertEqual(preview_permissions(profile, None), {"available": False, "tools": []})

if __name__ == "__main__":
    unittest.main()
