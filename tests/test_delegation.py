import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pavcore import ModelConfig
from pavcore.adapters import ChatProvider
from pavcore.types import AgentError, ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.loader import load_manifest
from pavlusha.services import orchestration_transfer as transfer
from pavlusha.services.sandbox import Capabilities


class Backend:
    capabilities = Capabilities("bash", "/work", workspace_tools=True)

    def start(self, *args):
        pass

    def close(self):
        pass

    def workspace(self, name, args, timeout):
        return {"ok": True}


class DelegationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.session = self.root / "session"
        self.model = ModelConfig.preset("glimmer-task")
        mock = patch("pavlusha.assembly.select_backend", side_effect=lambda name: Backend())
        mock.start()
        self.addCleanup(mock.stop)

    def agent(self, **kwargs):
        agent = assemble(
            self.model,
            self.work,
            self.session,
            "test",
            project=False,
            filesystem=True,
            orchestration=kwargs.pop("settings", {}),
            **kwargs,
        )
        self.addCleanup(agent.close)
        return agent

    def test_window_sees_running_on_first_launch_and_answer(self):
        agent = self.agent(ask=True, settings={"child_window": True})
        service = agent.modules["delegation"]
        seen = []

        def window(root, job):
            seen.append(json.loads((root / job / "result.json").read_text())["status"])
            return True

        actions = [dict(action="ask_user", question="price?"), dict(action="finish", summary="accepted")]
        with (
            patch("pavlusha.services.orchestration.open_child_window", side_effect=window),
            patch.object(
                ChatProvider,
                "worker_completion",
                side_effect=[ProviderTurn(json.dumps(a), "", "stop") for a in actions],
            ),
        ):
            child = service.run("child")
            self.assertEqual(child["status"], "question")
            self.assertEqual(service.run("42", child_id=child["child_id"])["status"], "finished")
        self.assertEqual(seen, ["running", "running"])

    def test_default_child_inherits_action_subset(self):
        agent = self.agent(tool_allowlist=["delegate_agent", "read_file", "finish"])
        requests = []
        steps = iter([dict(action="delegate_agent", task="child", inputs=[]),
                      dict(action="finish", summary="child done"),
                      dict(action="finish", summary="done")])

        def generate(messages, **opts):
            schema = opts["response_format"]["json_schema"]["schema"]
            requests.append({b["properties"]["action"]["const"] for b in schema.get("anyOf", [schema])})
            return ProviderTurn(json.dumps(next(steps)), "", "stop")

        with patch.object(ChatProvider, "worker_completion", side_effect=generate):
            self.assertEqual(agent.chat("test"), "done")
        self.assertEqual(requests[1], {"read_file", "finish"})
        self.assertEqual(requests[0], requests[2])

    def test_roundtrip(self):
        (self.work / "in").write_text("14")
        (self.work / "secret").write_text("unselected")
        agent = self.agent()
        steps = 0

        def generate(messages, **opts):
            nonlocal steps
            steps += 1
            if steps == 1:
                action = dict(action="delegate_agent", task="child", inputs=["in"])
            elif steps == 2:
                child = next((self.session / "children").glob("*/work"))
                self.assertEqual((child / "in").read_text(), "14")
                self.assertFalse((child / "secret").exists())
                self.assertNotIn("delegate_agent", str(opts["response_format"]))
                (child / "out").write_text("41")
                action = dict(action="finish", summary="created")
            elif steps == 3:
                result = agent.session.state["history"][-1]["result"]["value"]
                self.assertEqual(result["summary"], "created")
                self.assertFalse((self.work / "out").exists())
                action = dict(action="collect_agent", child_id=result["child_id"], paths=["out"])
            else:
                action = dict(action="finish", summary="done")
            return ProviderTurn(json.dumps(action), "", "stop")

        with patch.object(ChatProvider, "worker_completion", side_effect=generate):
            self.assertEqual(agent.chat("test"), "done")
        self.assertEqual((self.work / "out").read_text(), "41")

    def test_ask_answer_kv(self):
        agent = self.agent(ask=True)
        service = agent.modules["delegation"]
        model = agent.modules["model"]
        model.save_context = Mock(return_value="snap")
        model.restore_context = Mock()
        actions = [dict(action="ask_user", question="price?"), dict(action="finish", summary="42")]
        with patch.object(
            ChatProvider,
            "worker_completion",
            side_effect=[ProviderTurn(json.dumps(a), "", "stop") for a in actions],
        ):
            child = service.run("child")
            self.assertEqual(child["status"], "question")
            self.assertEqual(child["kv_status"], "restored")
            model.restore_context.assert_called_once_with("snap")
            with self.assertRaises(ValueError):
                service.collect(child["child_id"], ["."])
            model.restore_context.side_effect = AgentError("failed")
            result = service.run("42", child_id=child["child_id"])
            self.assertEqual(result["summary"], "42")
            self.assertEqual(result["kv_status"], "restore_failed_history_only")

    def test_background_and_restart(self):
        agent = self.agent()
        service = agent.modules["delegation"]
        with patch("pavlusha.background.launch") as launch:
            result = service.run("job", detach=True)
            directory, request, spec, thread, lock = launch.call_args.args
            self.assertIsNone(thread)
            self.assertEqual(result["status"], "started")
        agent.close()
        other = self.agent().modules["delegation"]
        self.assertEqual(other.status(directory.name)["status"], "unconfirmed")
        with self.assertRaises(ValueError):
            other.collect(directory.name, ["."])
        from pavlusha.background import run

        with patch.object(
            ChatProvider,
            "worker_completion",
            return_value=ProviderTurn('{"action":"finish","summary":"ok"}', "", "stop"),
        ):
            run(directory, request, spec, thread)
        self.assertEqual(other.status(directory.name)["summary"], "ok")
        with self.assertRaises(ValueError):
            other.status("../invalid")

    def test_paths_and_recursion(self):
        child = self.root / "profile.json"
        child.write_text(
            json.dumps(
                dict(runtime=dict(preset="glimmer-task"), modules=[dict(factory="orchestration")])
            )
        )
        with self.assertRaisesRegex(ValueError, "Recursive"):
            self.agent(settings=dict(config=child))
        child.rename(self.work / "bad.json")
        with self.assertRaisesRegex(ValueError, "outside"):
            self.agent(settings=dict(config=self.work / "bad.json"))

    def test_classic_manifest(self):
        (self.root / "modules.json").write_text('{"modules":[{"factory":"filesystem"}]}')
        path = self.root / "parent.json"
        path.write_text(
            json.dumps(
                {
                    "modules": [
                        dict(
                            factory="orchestration",
                            settings=dict(
                                modules="modules.json",
                                base_url="http://127.0.0.1:19838/v1",
                                model="test",
                            ),
                        )
                    ]
                }
            )
        )
        plan, _ = load_manifest(path, self.work)
        with plan.assemble(self.model, self.work, self.session, "test") as agent:
            service = agent.modules["delegation"]
            self.assertFalse(service.shared)
            self.assertEqual(service.pool.profiles["child"][0].model, "test")

    def test_transfer(self):
        child = self.root / "child"
        other = child / "work"
        other.mkdir(parents=True)
        (self.work / "a").write_text("a")
        (self.work / "b").write_text("b")
        transfer.prepare(self.work, child, [".", "a"])
        (other / "a").write_text("new")
        (other / "b").unlink()
        (other / "c").write_text("added")
        (self.work / "b").write_text("conflict")
        with self.assertRaisesRegex(AgentError, "conflict"):
            transfer.collect(self.work, child, ["."])
        self.assertEqual((self.work / "a").read_text(), "a")
        (self.work / "b").write_text("b")
        real = os.replace

        def fail(src, *args, **kwargs):
            if Path(src).name == "c":
                raise OSError("test")
            return real(src, *args, **kwargs)

        with patch("os.replace", side_effect=fail), self.assertRaises(OSError):
            transfer.collect(self.work, child, ["."])
        self.assertEqual((self.work / "a").read_text(), "a")
        self.assertEqual((self.work / "b").read_text(), "b")
        self.assertEqual(transfer.collect(self.work, child, ["."]), ["a", "b", "c"])
        self.assertEqual((self.work / "a").read_text(), "new")
        self.assertFalse((self.work / "b").exists())
        self.assertEqual((self.work / "c").read_text(), "added")

    def test_unsafe(self):
        (self.work / "link").symlink_to(self.root)
        for key in ["link", "../other", "/tmp", "."]:
            with self.assertRaises((OSError, AgentError)):
                transfer.inventory(self.work, [key])

    def test_detached_real_process(self):
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                body = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps({"action": "finish", "summary": "ok"})
                                },
                                "finish_reason": "stop",
                            }
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                profile = self.root / "separate.json"
                profile.write_text(
                    json.dumps(
                        dict(
                            runtime=dict(
                                preset="glimmer-task",
                                url=f"http://127.0.0.1:{server.server_port}/v1",
                                timeout=5,
                            ),
                            modules=[],
                        )
                    )
                )
                service = self.agent(settings=dict(config=profile)).modules["delegation"]
                child = service.run("finish", detach=True)
                for _ in range(100):
                    result = service.status(child["child_id"])
                    if result["status"] != "running":
                        break
                    time.sleep(0.1)
                self.assertEqual(result["status"], "finished", result)
                self.assertEqual(result["summary"], "ok")
            finally:
                server.shutdown()
                thread.join()
