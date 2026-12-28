import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pavcore import Kernel, KernelError, ModelModule
from pavcore.types import AgentError, ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.modules.shell import Shell
from pavlusha.services.results import ShellResult
from pavlusha.services.sandbox import Access, Capabilities, SandboxService, select_backend


class RecordingBackend:
    capabilities = Capabilities("PowerShell", r"C:\work")

    def __init__(self):
        self.calls = []

    def start(self, workdir, access):
        self.calls.append(("start", workdir, access))

    def run(self, command, **options):
        self.calls.append(("run", command, options))
        return ShellResult(command, False, 0, False, "42", "", 0, 2, 0)

    def process(self, operation, arguments):
        self.calls.append((operation, arguments))
        return {"process_id": "test"}

    def close(self):
        self.calls.append(("close",))


class SandboxTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.backend = RecordingBackend()

    def test_platform_independent_shell(self):
        actions = iter([dict(action="shell", command="Get-Content input", timeout=99),
                        dict(action="finish", summary="done")])
        requests = []

        class Model:
            def worker_completion(self, messages, **options):
                requests.append(messages)
                return ProviderTurn(json.dumps(next(actions)), "", "stop")

        with assemble(ModelModule(Model()), self.work, self.root / "session", "read",
                      project=False, backend=self.backend, timeout=7) as agent:
            self.assertEqual(agent.chat("read"), "done")
        self.assertIn("PowerShell", requests[0][0]["content"])
        self.assertIn(r"C:\work", requests[0][0]["content"])
        self.assertIn("42", str(requests[1]))
        self.assertEqual(self.backend.calls, [
            ("start", self.work, Access()),
            ("run", "Get-Content input", dict(timeout=7, gpu=False, kvm=False)),
            ("close",)])

    def test_optional_process_capability(self):
        with assemble(ModelModule(self), self.work, self.root / "session", "test",
                      backend=self.backend) as agent:
            self.assertNotIn("processes", agent.modules)
            sandbox = agent.modules["sandbox"]
            with self.assertRaises(AgentError):
                sandbox.process("process_start", {"command": "ignored"})
            with self.assertRaises(ValueError):
                sandbox.run("ignored", gpu=True)
        with self.assertRaises(AgentError):
            sandbox.run("ignored")
        self.assertEqual(len(self.backend.calls), 2)

    def worker_completion(self, *args, **kwargs):
        self.fail("Model must not be called")

    def test_process_permissions_and_dispatch(self):
        self.backend.capabilities = Capabilities("Example", "workspace", processes=True, network=True)
        with assemble(ModelModule(self), self.work, self.root / "session", "test",
                      backend=self.backend) as agent:
            proc = agent.modules["processes"]
            denied = proc.execute("process_start", dict(command="ignored", network=True))
            self.assertEqual(denied.result["error"], "process_network_not_granted")
            self.assertEqual(len(self.backend.calls), 1)
            proc.execute("process_start", dict(command="allowed"))
            self.assertEqual(self.backend.calls[-1][0], "process_start")
            self.assertFalse(self.backend.calls[-1][1]["network"])

    def test_unsupported_grant(self):
        with self.assertRaisesRegex(ValueError, "network"):
            SandboxService(self.backend, self.work, Access(network=True), 5)

    def test_no_host_fallback(self):
        with patch("sys.platform", "win32"), self.assertRaises(AgentError):
            select_backend()
        with self.assertRaises(AgentError):
            select_backend("host")
        with patch("shutil.which", return_value=None), self.assertRaisesRegex(AgentError, "bubblewrap"):
            assemble(ModelModule(self), self.work, self.root / "session", "test")

    def test_missing_service(self):
        with self.assertRaisesRegex(KernelError, "sandbox"):
            Kernel([Shell(self.backend.capabilities, Access())])

    def test_imports_without_linux_backend(self):
        subprocess.run([sys.executable, "-c", """
import sys
sys.modules['fcntl'] = None
import pavlusha.cli
assert not any(k.startswith('pavlusha.backends.bubblewrap') for k in sys.modules)
"""], check=True)
