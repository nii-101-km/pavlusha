"""Exercise the actual PavCore declarations with a mocked subprocess."""
import json
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pavlusha.modules import web_get
from pavlusha.modules.web_get import WebGet

URL = "https://example.test/page?q=1"
GOOD = {"status": 200, "media_type": "text/html", "text": "hello", "truncated": False}


def _module(network=True):
    return WebGet(SimpleNamespace(network=network))


def _completed(payload=GOOD, returncode=0):
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=json.dumps(payload).encode(), stderr=b"")


class WebGetTests(unittest.TestCase):
    def test_constructor_accepts_access_like_shell(self):
        self.assertIs(_module(True).access.network, True)
        m = WebGet(SimpleNamespace(network=False))
        self.assertIs(m.access.network, False)
        self.assertEqual(m.name, "web_get")
        self.assertEqual(m.tools[0].name, "web_get")

    def test_refuses_without_network_before_process(self):
        for bad in (False, None, 1, "yes", 0):
            with self.subTest(network=bad), mock.patch.object(web_get.subprocess, "run") as run:
                out = _module(bad).execute({"url": URL}, None)
                run.assert_not_called()
                self.assertIn("error", out.result)

    def test_refuses_invalid_url_before_process(self):
        for bad in ("http://localhost:bad/", "https://localhost:65536/", "ftp://x/", "https://user:pw@x/", "https://x/ a", "", 42, None):
            with self.subTest(url=bad), mock.patch.object(web_get.subprocess, "run") as run:
                out = _module(True).execute({"url": bad}, None)
                run.assert_not_called()
                self.assertIn("error", out.result)

    def test_safe_argv_no_work_home_shell_or_url(self):
        argv = _module(True)._build_argv(
            Path("/pkg/_web_get.py"),
            exists=lambda p: p in ("/usr/bin/python3", "/usr/lib", "/lib", "/lib64"),
            is_file=lambda p: p in ("/etc/hosts", "/etc/resolv.conf"),
        )
        self.assertEqual(argv[0], "/usr/bin/bwrap")
        self.assertIn("--unshare-all", argv)
        self.assertIn("--clearenv", argv)
        self.assertIn("--share-net", argv)
        self.assertIn("--tmpfs", argv)
        self.assertEqual(argv[-3:], ["/usr/bin/python3", "-ISB", "/get.py"])
        i = argv.index("/pkg/_web_get.py"); self.assertEqual((argv[i-1], argv[i+1]), ("--ro-bind", "/get.py"))
        joined = " ".join(argv)
        for forbidden in ("/work", str(Path.home()), URL):
            self.assertNotIn(forbidden, joined)
        for forbidden in ("--bind", "bash", "-c"):
            self.assertNotIn(forbidden, argv)
        self.assertNotIn("--setenv", argv)  # no HOME / host env injection
        self.assertNotIn("shell=True", joined)

    def test_success_uses_stdin_env_empty_and_timeout(self):
        with mock.patch.object(web_get.subprocess, "run", return_value=_completed()) as run:
            out = _module(True).execute({"url": URL}, None)
        self.assertEqual(out.result, GOOD)
        argv, kwargs = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(argv[-3:], ["/usr/bin/python3", "-ISB", "/get.py"])
        self.assertNotIn(URL, argv)
        self.assertEqual(json.loads(kwargs["input"]), {"url": URL})
        self.assertEqual(kwargs["env"], {})
        self.assertEqual(kwargs["timeout"], 15)
        self.assertTrue(kwargs["start_new_session"])
        self.assertTrue(kwargs["check"])
        self.assertTrue(kwargs["capture_output"])

    def test_timeout(self):
        with mock.patch.object(web_get.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("bwrap", 15)):
            out = _module(True).execute({"url": URL}, None)
        self.assertIn("timed out", out.result["error"].lower())

    def test_process_error_and_missing_bwrap(self):
        for exc in (subprocess.CalledProcessError(1, "bwrap"), FileNotFoundError("bwrap"), OSError("x")):
            with self.subTest(exc=exc), mock.patch.object(web_get.subprocess, "run", side_effect=exc):
                out = _module(True).execute({"url": URL}, None)
                self.assertIn("error", out.result)
                self.assertIn("No host fallback", out.result["error"])

    def test_malformed_output(self):
        for stdout in (b"not json", b"", b"[]", b'"text"', b"123"):
            with self.subTest(stdout=stdout):
                proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr=b"")
                with mock.patch.object(web_get.subprocess, "run", return_value=proc):
                    out = _module(True).execute({"url": URL}, None)
                self.assertIn("malformed", out.result["error"].lower())

    def test_oversized_output_refused(self):
        proc = subprocess.CompletedProcess(args=[], returncode=0,
                                           stdout=b"x" * (web_get.MAX_STDOUT_BYTES + 1), stderr=b"")
        with mock.patch.object(web_get.subprocess, "run", return_value=proc):
            out = _module(True).execute({"url": URL}, None)
        self.assertIn("too large", out.result["error"].lower())

    def test_missing_helper_no_fallback(self):
        with mock.patch.object(Path, "is_file", return_value=False), \
             mock.patch.object(web_get.subprocess, "run") as run:
            out = _module(True).execute({"url": URL}, None)
        run.assert_not_called()
        self.assertIn("No host fallback", out.result["error"])




class WebGetProfileTests(unittest.TestCase):
    def test_explicit_grant_and_real_dispatch(self):
        import tempfile
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from pavcore import ModelModule
        from pavcore.types import ProviderTurn
        from pavlusha.assembly_config import load_assembly

        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append(self.path)
                self.send_response(302 if self.path == "/redirect" else 200)
                self.send_header("Location", "/unexpected")
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"x" * 16001 if self.path == "/big" else b"\xff" * 16000)

        with tempfile.TemporaryDirectory() as root, HTTPServer(("127.0.0.1", 0), Handler) as server:
            work = Path(root) / "work"
            work.mkdir()
            path = Path(root) / "config.json"
            settings = {}
            profile = {"runtime": {"preset": "glimmer-task"},
                       "modules": [{"factory": "web_get", "settings": settings}, {"factory": "shell"}]}
            for bad in (None, False, 1, "true"):
                if bad is not None:
                    settings["allow_network"] = bad
                path.write_text(json.dumps(profile))
                with self.assertRaisesRegex(ValueError, "allow_network"):
                    load_assembly(path, work)
            settings["allow_network"] = True
            path.write_text(json.dumps(profile))
            _, options, plan, _, _ = load_assembly(path, work)
            routes = ["/redirect", "/big", "/unicode"]
            url = f"http://127.0.0.1:{server.server_port}"
            steps = iter([dict(action="web_get", url=url + r) for r in routes] +
                         [dict(action="finish", summary="done")])

            class Script:
                def worker_completion(self, messages, **kwargs):
                    return ProviderTurn(json.dumps(next(steps)), "", "stop")

            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with plan.assemble(ModelModule(Script()), work, Path(root) / "state", "test", **options) as agent:
                    self.assertFalse(agent.modules["sandbox"].access.network)
                    self.assertEqual(agent.chat("test"), "done")
                    results = [t["result"]["value"] for t in agent.session.read_history()[:3]]
                self.assertEqual(seen, routes)
                self.assertEqual(results[0]["redirect"], "/unexpected")
                self.assertTrue(results[1]["truncated"])
                self.assertEqual(len(results[1]["text"]), 16000)
                self.assertEqual(results[2]["text"], "\ufffd" * 16000)
            finally:
                server.shutdown()
                thread.join()
