import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from pavcore import ModelModule
from pavcore.types import AgentError, ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.services.browser import BrowserService, EventBuffer, validate_browser_diagnostics
from pavlusha.services.cdp import CdpDiagnosticsAdapter, local_endpoint, safe_url


class BrowserTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.config = self.root / "browser.json"

    def worker_completion(self, messages, **options):
        return ProviderTurn(json.dumps(next(self.actions)), "", "stop")

    def agent(self):
        return assemble(ModelModule(self), self.work, self.root / "session", "inspect",
                        project=False, browser_config=self.config)

    def test_require_exact_target(self):
        for config in ({}, dict(target_id="1", target_url="about:blank")):
            with self.assertRaises(ValueError):
                CdpDiagnosticsAdapter(config)
        for endpoint in ("https://example.com", "http://192.0.2.1:9222", "http://u:p@localhost"):
            with self.assertRaises(ValueError):
                local_endpoint(endpoint)
        self.assertEqual(safe_url("https://user:pass@example.org/path?key=hidden#x"),
                         "https://example.org/path")

    def test_workspace_cannot_supply_adapter(self):
        self.config.write_text(json.dumps(dict(adapter="module", path="work/module.py")))
        (self.work / "module.py").write_text("raise AssertionError()")
        with self.assertRaisesRegex(ValueError, "outside"):
            self.agent()
        path = self.work / "config.json"
        path.write_text("{}")
        with self.assertRaises(ValueError):
            BrowserService(path, self.work)

    def test_diagnostics_only(self):
        (self.root / "adapter.py").write_text("""
class Adapter:
    def describe(self): return dict(capabilities=["console", "evaluate"])
    def read(self, **kwargs): return dict(events=[dict(seq=1, text="ok")])
    def clear(self): return dict(cleared=1)
    def evaluate(self, **kwargs): raise AssertionError()
    def close(self): pass

def create_adapter(settings): return Adapter()
""")
        self.config.write_text(json.dumps(dict(adapter="module", path="adapter.py")))
        self.actions = iter([dict(action="browser_diagnostics"), dict(action="finish", summary="done")])
        with self.agent() as agent:
            service = agent.modules["browser_service"]
            self.assertNotIn("browser_evaluate", [t.name for t in agent.modules["browser"].tools])
            self.assertEqual(agent.chat("inspect"), "done")
            result = agent.session.read_history()[0]["result"]["value"]
            self.assertEqual(result["capabilities"], ["console"])
            self.assertEqual(result["events"][0]["text"], "ok")
        self.assertIsNone(service.session)

    def test_filter_and_buffer(self):
        buf = EventBuffer(2)
        for kind in ("console", "exception", "http_error"):
            buf.add(kind)
        events = buf.read(kinds=["http_error"])
        self.assertEqual(events["cursor"], 3)
        self.assertEqual(events["dropped"], 1)
        self.assertEqual(buf.clear()["cleared"], 2)
        with self.assertRaises(AgentError):
            validate_browser_diagnostics(dict(operation="clear", since=1))

    @unittest.skipUnless(os.getenv("PAVLUSHA_TEST_CHROMIUM"), "Optional isolated Chromium test")
    def test_real_cdp(self):
        profile = self.root / "profile"
        page = self.root / "index.html"
        page.write_text("<title>Diagnostic test</title><p>Local CDP</p>")
        process = subprocess.Popen([os.environ["PAVLUSHA_TEST_CHROMIUM"], "--headless", "--disable-gpu",
                                    "--no-first-run", "--disable-background-networking",
                                    "--remote-debugging-port=0", f"--user-data-dir={profile}", page.as_uri()],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        try:
            active = profile / "DevToolsActivePort"
            for _ in range(100):
                if active.exists() or process.poll() is not None:
                    break
                time.sleep(.1)
            port = int(active.read_text().splitlines()[0])
            endpoint = f"http://127.0.0.1:{port}"
            self.config.write_text(json.dumps(dict(adapter="cdp", endpoint=endpoint,
                                                   target_url=page.as_uri(), allow_evaluate=True)))
            self.actions = iter([dict(action="browser_evaluate", expression="console.log('marker'); document.title"),
                                 dict(action="browser_diagnostics", kinds=["console"]),
                                 dict(action="browser_diagnostics", operation="clear"),
                                 dict(action="finish", summary="done")])
            for i in range(30):
                try:
                    agent = self.agent()
                    break
                except AgentError as exc:
                    if i == 29 or "match exactly one" not in str(exc):
                        raise
                    time.sleep(.1)
            with agent:
                adapter = agent.modules["browser_service"].session.adapter
                agent.chat("inspect")
                results = [t["result"]["value"] for t in agent.session.read_history() if t["action"]]
                self.assertEqual(results[0]["value"], "Diagnostic test")
                self.assertIn("marker", [e["text"] for e in results[1]["events"]])
                self.assertGreaterEqual(results[2]["cleared"], 1)
            self.assertEqual(adapter.state, "closed")
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
