import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pavcore import ModelConfig
from pavcore.adapters import LlamaCppAdapter, ManagedLlamaServer
from pavcore.types import AgentError, ProcessCleanupError, ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.assembly_config import load_assembly
from pavlusha.services.results import ShellResult
from pavlusha.services.sandbox import Capabilities

GPU = "GPU-12345678-0000-0000-0000-123456789abc"
DONE = dict(action="finish", summary="done")


class Backend:
    capabilities = Capabilities("Bash", "/work", gpu=True, kvm=True, programmatic=True)

    def __init__(self):
        self.commands = []

    def start(self, workdir, access):
        self.access = access

    def run(self, command, **kwargs):
        self.commands.append((command, kwargs))
        return ShellResult(command, False, 0, False, "ok", "", 0, 2, 0)

    def close(self):
        pass


class GpuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.session = self.root / "session"
        self.model = ModelConfig("llama-cpp", "http://127.0.0.1:8080/v1", "local")
        self.backend = Backend()
        binary = self.root / "llama-server"
        binary.touch(mode=0o700)
        weights = self.root / "test.gguf"
        weights.touch()
        self.server = {"argv": [str(binary), "-m", str(weights)]}

    def agent(self, **kwargs):
        return assemble(
            self.model,
            self.work,
            self.session,
            "test",
            backend=self.backend,
            project=False,
            timeout=10,
            **kwargs,
        )

    def turns(self, *actions):
        return patch.object(
            LlamaCppAdapter,
            "worker_completion",
            side_effect=[ProviderTurn(json.dumps(action), "", "stop") for action in actions],
        )

    def test_scoped_device(self):
        with (
            self.turns(dict(action="shell_gpu", command="memory", kvm=True, timeout=30), DONE),
            self.agent(gpu_shell=dict(gpu_uuid=GPU, allow_kvm=True)) as agent,
        ):
            self.assertEqual(self.backend.access.gpu_uuid, GPU)
            tools = {t.name: t for t in agent.modules["actions"].available}
            self.assertNotIn("shell_released", tools)
            self.assertNotIn("gpu", tools["shell"].arguments["properties"])
            self.assertNotIn("kvm", tools["shell"].arguments["properties"])
            self.assertFalse(tools["shell_gpu"].programmatic)
            with self.assertRaises(ValueError):
                agent.modules["sandbox"].run("bad", gpu=True)
            self.assertEqual(agent.chat("test"), "done")
        self.assertEqual(self.backend.commands, [("memory", dict(timeout=10, gpu=True, kvm=True))])

    def test_release_sequence_and_resume(self):
        events = []

        def start(server):
            events.append("start")
            server.process = Mock()
            server.process.poll.return_value = None

        def stop(server):
            events.append("stop")
            server.process = None

        old = self.backend.run

        def command(*args, **kwargs):
            events.append("run")
            return old(*args, **kwargs)

        self.backend.run = command
        with (
            patch.object(ManagedLlamaServer, "start", start),
            patch.object(ManagedLlamaServer, "stop", stop),
            patch.object(ManagedLlamaServer, "_confirm_model") as confirm,
            patch.object(
                ManagedLlamaServer, "_save_kv", side_effect=lambda: events.append("save") or (1,)
            ),
            patch.object(
                ManagedLlamaServer, "_restore_kv", side_effect=lambda snapshot: events.append("restore")
            ),
            self.turns(dict(action="shell_released", command="memory", gpu=True), DONE),
        ):
            opts = dict(llama_server=dict(self.server, preserve_kv=True), gpu_shell={}, gpu_uuid=GPU)
            with self.agent(**opts) as agent:
                self.assertEqual(agent.chat("test"), "done")
            with self.agent(resume=True, **opts) as agent:
                self.assertEqual(agent.modules["journal"].finished, "done")
            self.assertEqual(confirm.call_count, 2)
        self.assertEqual(events, ["start", "save", "stop", "run", "start", "restore", "stop"])
        self.assertTrue(self.backend.commands[0][1]["gpu"])

    def test_cleanup_error_prevents_reload(self):
        self.backend.run = Mock(side_effect=ProcessCleanupError("uncertain"))

        def start(server):
            server.process = Mock()
            server.process.poll.return_value = None

        with (
            patch.object(ManagedLlamaServer, "start", autospec=True, side_effect=start) as starts,
            patch.object(ManagedLlamaServer, "stop") as stop,
            patch.object(ManagedLlamaServer, "_confirm_model"),
            self.turns(dict(action="shell_released", command="work")),
            self.agent(llama_server=self.server, gpu_shell={}) as agent,
        ):
            with self.assertRaises(ProcessCleanupError):
                agent.chat("test")
            self.assertEqual(starts.call_count, 1)
            stop.assert_called_once()
            state = json.loads((self.session / "session.json").read_text())["state"]
            self.assertEqual(state["pending"]["action"], "shell_released")

    def test_block_invalid(self):
        for settings in ({}, {"gpu_uuid": "0"}, {"gpu_uuid": None}, {"allow_kvm": 1}, {"extra": True}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.agent(gpu_shell=settings)
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            self.agent(gpu_shell=dict(gpu_uuid=GPU), gpu_uuid=GPU[:-1] + "d")
        with self.assertRaisesRegex(ValueError, "Unavailable programmatic"):
            self.agent(gpu_shell=dict(gpu_uuid=GPU), programmatic={"allowed_tools": ["shell_gpu"]})
        with self.assertRaisesRegex(ValueError, "host"):
            self.agent(llama_server=dict(argv=self.server["argv"] + ["--host", "0.0.0.0"]))
        path = self.work / "server.json"
        path.write_text(json.dumps(self.server))
        with self.assertRaisesRegex(ValueError, "outside"):
            self.agent(llama_server=path)
        with self.assertRaisesRegex(ValueError, "outside"):
            self.agent(
                llama_server=dict(argv=self.server["argv"] + ["--mmproj", str(self.work / "data")])
            )
        with self.assertRaisesRegex(ValueError, "llama-cpp"):
            assemble(
                ModelConfig.preset("glimmer-task"),
                self.work,
                self.session,
                "test",
                llama_server=self.server,
                backend=self.backend,
            )

    def test_attached_server_left_alone(self):
        with (
            patch("socket.create_connection"),
            patch("subprocess.Popen") as popen,
            self.assertRaisesRegex(AgentError, "occupied"),
        ):
            self.agent(llama_server=self.server)
        popen.assert_not_called()

    def test_manifest(self):
        path = self.root / "manifest.json"
        (self.root / "server.json").write_text(json.dumps(self.server))
        for setting in (dict(llama_server=self.server), dict(llama_server_config="server.json")):
            path.write_text(
                json.dumps(
                    dict(
                        runtime=dict(self.model.to_dict(), **setting),
                        modules=[{"factory": "gpu_shell"}],
                    )
                )
            )
            config, options, plan, _, _ = load_assembly(path, self.work)
            options["backend"] = self.backend
            with (
                patch.object(ManagedLlamaServer, "start"),
                plan.assemble(config, self.work, self.session, "test", **options) as agent,
            ):
                tools = {t.name: t for t in agent.modules["actions"].available}
                self.assertEqual(set(tools), {"shell_released", "finish"})
                self.assertNotIn("gpu", tools["shell_released"].arguments["properties"])
                self.assertFalse(tools["shell_released"].programmatic)

    def test_restore_failure_stops_and_keeps_pending(self):
        def start(server):
            server.process = Mock()
            server.process.poll.return_value = None

        with (
            patch.object(ManagedLlamaServer, "start", start),
            patch.object(ManagedLlamaServer, "stop"),
            patch.object(ManagedLlamaServer, "_confirm_model"),
            patch.object(ManagedLlamaServer, "_save_kv", return_value=(1,)),
            patch.object(ManagedLlamaServer, "_restore_kv", side_effect=AgentError("bad snapshot")),
            self.turns(dict(action="shell_released", command="work"), DONE),
            self.agent(llama_server=dict(self.server, preserve_kv=True), gpu_shell={}) as agent,
        ):
            with self.assertRaisesRegex(AgentError, "restoration failed"):
                agent.chat("test")
        self.assertEqual(len(self.backend.commands), 1)
        state = json.loads((self.session / "session.json").read_text())["state"]
        self.assertEqual(state["pending"]["command"], "work")

    def test_cli_separate_server(self):
        from pavlusha.cli import main

        server = self.root / "server.json"
        server.write_text(json.dumps(self.server))
        model = self.root / "model.json"
        self.model.save(model)
        with (
            patch.object(ManagedLlamaServer, "start") as start,
            patch.object(ManagedLlamaServer, "stop") as stop,
            patch("pavlusha.assembly.select_backend", return_value=self.backend),
            patch("builtins.print"),
            self.turns(DONE),
        ):
            main(
                [
                    "--model-config",
                    str(model),
                    "--llama-server-config",
                    str(server),
                    "--gpu-shell",
                    "--workdir",
                    str(self.work),
                    "--session-dir",
                    str(self.session),
                    "--simple",
                    "test",
                ]
            )
            start.assert_called_once()
            stop.assert_called_once()

    def test_child_control_through_orchestration(self):
        def start(server):
            server.process = Mock()
            server.process.poll.return_value = None

        child = Backend()
        with (
            patch.object(ManagedLlamaServer, "start", autospec=True, side_effect=start) as starts,
            patch.object(ManagedLlamaServer, "stop") as stop,
            patch.object(ManagedLlamaServer, "_confirm_model"),
            patch.object(ManagedLlamaServer, "_save_kv", return_value=(1,)),
            patch.object(ManagedLlamaServer, "_restore_kv") as restored,
            patch.object(LlamaCppAdapter, "save_context", return_value="outer"),
            patch.object(LlamaCppAdapter, "restore_context") as parent_restore,
            patch("pavlusha.assembly.select_backend", return_value=child),
            self.turns(dict(action="shell_released", command="echo test"), DONE),
        ):
            with self.agent(
                llama_server=dict(self.server, preserve_kv=True),
                enable_server_control=True,
                gpu_shell={"gpu_uuid": GPU},
                orchestration={},
            ) as agent:
                control = agent.modules["model_server"].control_path
                self.assertTrue(control.is_socket())
                report = agent.modules["delegation"].run("child")
                self.assertEqual(report["status"], "finished", report)
                self.assertEqual(report["kv_status"], "restored")
                self.assertEqual(starts.call_count, 2)
                self.assertEqual(stop.call_count, 1)
                restored.assert_called_once_with((1,))
                parent_restore.assert_called_once_with("outer")
                self.assertEqual(child.commands[0][0], "echo test")
                self.assertIsNone(child.access.gpu_uuid)
                self.assertFalse(child.access.kvm)
                self.assertFalse(child.access.network)
            self.assertFalse(control.exists())
            self.assertEqual(stop.call_count, 2)

    def test_server_flags(self):
        for opts in [
            dict(keep_server=True),
            dict(enable_server_control=True),
            dict(enable_server_control=True, llama_server=self.server),
            dict(server_control_path="socket", llama_server=self.server),
        ]:
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.agent(**opts)
        path = self.root / "config.json"
        for key in ["enable_server_control", "keep_server"]:
            path.write_text(json.dumps(dict(runtime={"preset": "glimmer-task", key: 1}, modules=[])))
            with self.assertRaisesRegex(ValueError, key):
                load_assembly(path, self.work)
