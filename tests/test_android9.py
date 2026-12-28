"""Focused tests for the PavCore Android9 module on a stub sandbox.

No SDK, emulator, ADB server or host execution is used.  The stub
sandbox implements only ``run`` / ``process`` / ``read_file`` and records
calls so permission gates, ownership and cleanup can be asserted.
"""

import shlex
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from pavcore.tools import Outcome
from PIL import Image

from pavlusha.modules.android9 import Android9, create_extension


class FakeResult:
    def __init__(self, exit_code=0, stdout="", stderr="", timed_out=False):
        self.exit_code, self.stdout, self.stderr, self.timed_out = exit_code, stdout, stderr, timed_out

    def as_dict(self):
        return {
            "command": "",
            "network": False,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_seconds": 0.0,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "stdout_chars": len(self.stdout),
            "stderr_chars": len(self.stderr),
        }


class FakeSandbox:
    def __init__(self, files=None):
        self.access = SimpleNamespace(network=True, kvm=True)
        self.files = dict(files or {})
        self.run_calls, self.process_calls = [], []
        self.statuses = {}
        self._seq = 0
        self.device_state = False
        self.boot_value = "0"
        self.fail_input = False
        self.fail_screencap = False
        self.emulator_exits = False

    def run(self, command, *, timeout=None, gpu=False, kvm=False, network=None):
        self.run_calls.append(
            (command, {"timeout": timeout, "gpu": gpu, "kvm": kvm, "network": network})
        )
        if "; test -" in command:
            path = shlex.split(command.split("; test -", 1)[1])[1].removeprefix("/work/")
            return FakeResult(exit_code=int(path not in self.files))
        if command.startswith("rm -- "):
            self.files.pop(Path(command.split(" ", 2)[-1].strip("'\" ")).name, None)
            return FakeResult()
        if "screencap -p" in command:
            if self.fail_screencap:
                return FakeResult(exit_code=1, stderr="capture failed")
            buf = BytesIO()
            Image.new("RGB", (128, 64)).save(buf, format="PNG")
            self.files[Path(shlex.split(command)[-1]).name] = buf.getvalue()
            return FakeResult()
        if "uiautomator dump" in command:
            self.files[Path(command.rsplit(" > ", 1)[1].strip("'\" ")).name] = (
                b'<?xml version="1.0"?><hierarchy><node text="Fresh" bounds="[0,0][2,2]"/></hierarchy>'
            )
            return FakeResult()
        if "/dev/kvm" in command:
            return FakeResult(stdout="True\n" if kvm else "False\n")
        if "jdk_tools_available" in command:
            return FakeResult(stdout='{"jdk_tools_available": false}')
        if "input tap" in command or "input text" in command or "input keyevent" in command:
            return FakeResult(exit_code=1 if self.fail_input else 0)
        if "get-state" in command:
            return FakeResult(
                stdout="device\n" if self.device_state else "",
                stderr="" if self.device_state else "offline",
            )
        if "sys.boot_completed" in command:
            return FakeResult(stdout=self.boot_value + "\n")
        return FakeResult()

    def process(self, operation, arguments):
        self.process_calls.append((operation, dict(arguments)))
        if operation == "process_start":
            self._seq += 1
            pid = "P%d" % self._seq
            state = (
                "exited"
                if (
                    self.emulator_exits
                    and "emulator" in arguments.get("command", "")
                    and "nodaemon" not in arguments.get("command", "")
                )
                else "running"
            )
            self.statuses[pid] = state
            return {"process_id": pid, "state": state, "exit_code": None if state == "running" else 1}
        pid = arguments.get("process_id")
        if operation == "process_status":
            return {"process_id": pid, "state": self.statuses.get(pid, "running")}
        if operation == "process_stop":
            self.statuses[pid] = "exited"
            return {"process_id": pid, "state": "exited"}
        if operation == "process_logs":
            return {"process_id": pid, "output": "log", "truncated": False}
        raise AssertionError(operation)

    def read_file(self, path, limit):
        if path not in self.files:
            raise OSError("missing workspace file: " + path)
        return self.files[path][:limit]


READY_FILES = {
    "env/sdk/emulator/emulator": b"x",
    "env/sdk/platform-tools/adb": b"x",
    "env/sdk/cmdline-tools/latest/bin/sdkmanager": b"x",
    "env/sdk/cmdline-tools/latest/bin/avdmanager": b"x",
    "env/sdk/system-images/android-28/android-tv/x86/source.properties": b"x",
    "env/avd/tv28.ini": b"x",
    "env/avd/tv28.avd/config.ini": b"image.sysdir.1 = system-images/android-28/android-tv/x86/\n",
}


def make_module(tmp, files=None, **kw):
    kw.setdefault("allow_network", True)
    kw.setdefault("allow_kvm", True)
    module = Android9(Path(tmp), "env", **kw)
    module.start({"sandbox": FakeSandbox(files)})
    return module


class Android9Tests(unittest.TestCase):
    def test_validation_and_settings(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                Android9(Path(tmp), "../outside")
            with self.assertRaises(ValueError):
                Android9(Path(tmp), "env", "../bad")
            with self.assertRaises(ValueError):
                Android9(Path(tmp), system_image="../../bad")
            with self.assertRaises(ValueError):
                Android9(Path(tmp), allow_network="true")
            with self.assertRaises(ValueError):
                create_extension(settings={"unexpected": True}, context={"workdir": tmp})
            with self.assertRaises(ValueError):
                create_extension(settings={"allow_kvm": 1}, context={"workdir": tmp})
            self.assertEqual(
                create_extension(settings={}, context={"workdir": tmp}).system_image,
                "system-images;android-28;android-tv;x86",
            )

    def test_tools_registered_and_start_is_service_start(self):
        with TemporaryDirectory() as tmp:
            module = make_module(tmp)
            self.assertEqual(
                {t.name for t in module.tools},
                {
                    "android_check",
                    "android_build_check",
                    "android_prepare",
                    "android_start",
                    "android_status",
                    "android_logs",
                    "android_stop",
                    "android_view",
                    "android_hierarchy",
                    "android_tap_element",
                    "android_tap",
                    "android_text",
                    "android_key",
                    "android_adb",
                },
            )
            self.assertTrue(hasattr(module, "start_emulator"))
            self.assertTrue(hasattr(module, "stop_emulator"))

    def test_permissions_checked_before_side_effects(self):
        with TemporaryDirectory() as tmp:
            for network, kvm, error in (
                (False, False, "android_network_not_granted"),
                (False, True, "android_network_not_granted"),
                (True, False, "android_kvm_not_granted"),
            ):
                module = Android9(Path(tmp), "env", allow_network=network, allow_kvm=kvm)
                module.start({"sandbox": FakeSandbox()})
                self.assertEqual(module.start_emulator({})["error"], error)
                self.assertEqual(module.sandbox.run_calls, [])
                self.assertEqual(module.sandbox.process_calls, [])
            module = Android9(Path(tmp), "env")
            self.assertEqual(module.prepare({})["error"], "android_network_not_granted")

    def test_check_missing_and_ready(self):
        with TemporaryDirectory() as tmp:
            missing = make_module(tmp, files={})
            result = missing.check({})
            self.assertFalse(result["ready_to_start"])
            self.assertIn("adb", result["missing"])
            self.assertEqual(result["permissions"], {"network": True, "kvm": True})
            ready = make_module(tmp, files=READY_FILES)
            self.assertTrue(ready.check({})["ready_to_start"])
            self.assertTrue(ready.check({})["checks"]["avd_image_matches"])

    def test_lock_present_is_not_removed(self):
        with TemporaryDirectory() as tmp:
            files = dict(READY_FILES)
            files["env/avd/tv28.avd/hardware-qemu.ini.lock"] = b""
            module = make_module(tmp, files=files)
            result = module.start_emulator({})
            self.assertEqual(result["error"], "avd_lock_present")
            self.assertEqual(result["owner"], "unknown")
            self.assertIn("env/avd/tv28.avd/hardware-qemu.ini.lock", module.sandbox.files)
            self.assertEqual(module.sandbox.process_calls, [])

    def test_start_emulator_starts_owned_adb_then_emulator(self):
        with TemporaryDirectory() as tmp:
            module = make_module(tmp, files=READY_FILES)
            result = module.start_emulator({})
            self.assertIn("note", result)
            self.assertTrue(module.process_id and module.adb_process_id)
            starts = [a for op, a in module.sandbox.process_calls if op == "process_start"]
            self.assertEqual(len(starts), 2)
            self.assertIn("nodaemon server", starts[0]["command"])
            self.assertIn("-avd tv28", starts[1]["command"])
            self.assertTrue(starts[1]["kvm"] and starts[1]["network"])
            self.assertEqual(starts[1]["lifetime_seconds"], 86400)

    def test_failed_emulator_spawn_stops_owned_adb(self):
        with TemporaryDirectory() as tmp:
            module = make_module(tmp, files=READY_FILES)
            module.sandbox.emulator_exits = True
            self.assertEqual(module.start_emulator({})["error"], "emulator_start_failed")
            self.assertIsNone(module.process_id)
            self.assertIsNone(module.adb_process_id)
            self.assertTrue(any(op == "process_stop" for op, _ in module.sandbox.process_calls))

    def test_stop_and_close_stop_only_owned(self):
        with TemporaryDirectory() as tmp:
            module = make_module(tmp, files=READY_FILES)
            module.start_emulator({})
            module.stop_emulator({})
            self.assertIsNone(module.process_id)
            self.assertIsNone(module.adb_process_id)
            self.assertEqual(module.stop_emulator({}), {"state": "not_started"})

    def test_adb_quoting_and_agent_gating(self):
        with TemporaryDirectory() as tmp:
            module = make_module(tmp)
            module.adb({"args": ["shell", "echo", "$(touch /tmp/nope)"]})
            self.assertIn("'$(touch /tmp/nope)'", module.sandbox.run_calls[0][0])
            self.assertEqual(module.adb({"args": []})["error"], "invalid_adb_arguments")
            self.assertEqual(
                module.agent_adb({"args": ["shell", "getprop", "sys.boot_completed"]})["exit_code"], 0
            )
            self.assertEqual(
                module.agent_adb({"args": ["install", "/work/app.apk"]})["error"],
                "android_device_changes_not_granted",
            )
            self.assertEqual(
                module.agent_adb({"args": ["kill-server"]})["error"], "android_adb_command_not_allowed"
            )
            module.allow_device_changes = True
            self.assertEqual(module.agent_adb({"args": ["install", "/work/app.apk"]})["exit_code"], 0)

    def test_visual_tap_returns_observation_and_cleans_up(self):
        with TemporaryDirectory() as tmp:
            module = make_module(tmp)
            outcome = module.visual("tap", {"x": 32, "y": 40})
            self.assertEqual(outcome.result["image"]["width"], 128)
            self.assertEqual(len(outcome.observations), 1)
            self.assertTrue(outcome.observations[0].image.startswith("data:image/png;base64,"))
            self.assertIn("input tap 32 40", module.sandbox.run_calls[0][0])
            self.assertFalse(any(k.startswith(".android-screen-") for k in module.sandbox.files))
            self.assertTrue(any(c.startswith("rm -- ") for c, _ in module.sandbox.run_calls))

    def test_visual_failures_are_separate(self):
        with TemporaryDirectory() as tmp:
            module = make_module(tmp)
            module.sandbox.fail_input = True
            self.assertEqual(
                module.visual("tap", {"x": 1, "y": 2}).result["error"], "android_input_failed"
            )
            module.sandbox.fail_input = False
            module.sandbox.fail_screencap = True
            self.assertEqual(module.visual("view", {}).result["error"], "android_screenshot_failed")
            self.assertEqual(
                module.visual("tap", {"x": -1, "y": 2}).result["error"], "invalid_coordinates"
            )
            self.assertEqual(
                module.visual("text", {"text": "$(bad)"}).result["error"], "unsupported_text"
            )
            self.assertEqual(module.visual("key", {"key": "POWER"}).result["error"], "unsupported_key")

    def test_hierarchy_fresh_and_tap_element_uniqueness(self):
        with TemporaryDirectory() as tmp:
            module = make_module(tmp)
            self.assertEqual(module.hierarchy({})["nodes"][0]["text"], "Fresh")
            self.assertFalse(any(k.startswith(".android-ui-") for k in module.sandbox.files))
            node = {"text": "Settings", "bounds": "[0,0][100,40]"}
            original = module.hierarchy
            try:
                module.hierarchy = lambda args: {"nodes": []}
                self.assertEqual(
                    module.tap_element({"text": "Settings"}).result["error"], "element_not_found"
                )
                module.hierarchy = lambda args: {"nodes": [node, node]}
                self.assertEqual(
                    module.tap_element({"text": "Settings"}).result["error"], "element_ambiguous"
                )
            finally:
                module.hierarchy = original

    def test_owned_action_and_status(self):
        with TemporaryDirectory() as tmp:
            module = make_module(tmp)
            self.assertEqual(
                module.owned_action(lambda: Outcome({})).result["error"], "android_session_not_running"
            )
            module.process_id, module.adb_process_id = "P1", "P2"
            module.sandbox.statuses.update({"P1": "running", "P2": "running"})
            module.sandbox.device_state = True
            module.sandbox.boot_value = "0"
            state = module.status({})
            self.assertTrue(state["adb_visible"])
            self.assertFalse(state["boot_completed"])
            module.sandbox.statuses["P2"] = "exited"
            self.assertEqual(module.status({})["error"], "adb_server_not_running")

    def test_build_check_and_prepare(self):
        with TemporaryDirectory() as tmp:
            module = make_module(tmp, files={"env/sdk/cmdline-tools/latest/bin/sdkmanager": b"x"})
            self.assertFalse(module.build_check({})["jdk_tools_available"])
            self.assertEqual(module.build_check({"java_home": "relative"})["error"], "invalid_java_home")
            self.assertIn("completed", module.prepare({})["note"])
            bare = make_module(tmp, files={})
            self.assertEqual(bare.prepare({})["error"], "sdkmanager_missing")

    def test_profile_permissions_are_not_inferred(self):
        for grant in ("allow_network", "allow_kvm"):
            with TemporaryDirectory() as tmp:
                module = Android9(tmp, **{grant: True})
                fake = FakeSandbox()
                fake.access = SimpleNamespace(network=False, kvm=False)
                with self.assertRaisesRegex(ValueError, "requires runtime"):
                    module.start({"sandbox": fake})
                self.assertEqual(fake.run_calls, [])

    def test_offline_checks_with_networked_profile(self):
        with TemporaryDirectory() as tmp:
            module = make_module(tmp, files=READY_FILES)
            module.check({})
            module.build_check({})
            self.assertTrue(all(not opts["network"] for _, opts in module.sandbox.run_calls))
            self.assertEqual(sum(opts["kvm"] for _, opts in module.sandbox.run_calls), 1)

    def test_directory_lock_blocks_start(self):
        with TemporaryDirectory() as tmp:
            module = make_module(
                tmp, files={**READY_FILES, "env/avd/tv28.avd/hardware-qemu.ini.lock": None}
            )
            self.assertEqual(module.start_emulator({})["error"], "avd_lock_present")

    def test_assembly_and_sandbox_probe(self):
        import json

        from pavcore import ModelModule
        from pavcore.types import ProviderTurn

        from pavlusha.loader import load_manifest

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            for name, data in READY_FILES.items():
                target = work / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            (work / "env/sdk/platform-tools/adb").write_bytes(b"x" * 100000)
            manifest = root / "modules.json"
            manifest.write_text(
                json.dumps(
                    {
                        "modules": [
                            {
                                "factory": "android9",
                                "settings": {"env_dir": "env"},
                            }
                        ]
                    }
                )
            )
            plan, _ = load_manifest(manifest, work)
            steps = iter(
                [
                    dict(action="android_check"),
                    dict(action="android_build_check"),
                    dict(action="android_start"),
                    dict(action="finish", summary="done"),
                ]
            )

            class Provider:
                def worker_completion(self, messages, **options):
                    return ProviderTurn(json.dumps(next(steps)), "", "stop")

            with plan.assemble(ModelModule(Provider()), work, root / "session", "check") as agent:
                self.assertEqual(agent.chat("check"), "done")
                check, build, start, *_ = [
                    t["result"]["value"] for t in agent.session.read_history() if t["action"]
                ]
                self.assertTrue(check["checks"]["adb"])
                self.assertTrue(check["checks"]["avd_image_matches"])
                self.assertFalse(check["ready_to_start"])
                self.assertIn("jdk_tools_available", build)
                self.assertEqual(start["error"], "android_network_not_granted")
                self.assertIn("observations", agent.modules)
