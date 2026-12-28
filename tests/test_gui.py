import importlib.util
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from pavcore import ModelModule
from pavcore.types import ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.check_browser import check

GUI = sys.platform == "linux" and shutil.which("Xvfb") and importlib.util.find_spec("Xlib")
FINISH = dict(action="finish", summary="done")


@unittest.skipUnless(GUI, "Needs Linux, Xvfb and python-xlib")
class GuiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.frames = []

    def agent(self, *steps, **options):
        self.steps = iter(steps)
        return assemble(ModelModule(self), self.work, self.root / "session", "test",
                        project=False, gui=True, **options)

    def worker_completion(self, messages, **options):
        self.frames.append([m for m in messages if isinstance(m["content"], list)])
        return ProviderTurn(json.dumps(next(self.steps)), "", "stop")

    def test_network_separate(self):
        with self.agent(dict(action="gui_start", command="true", network=True), FINISH,
                        network=True) as agent:
            agent.chat("test")
            result = agent.session.read_history()[0]["result"]["value"]
            self.assertEqual(result["error"], "network_not_granted")
            self.assertFalse(any(self.frames))

    def test_validation(self):
        from pavlusha.backends.bubblewrap.gui import validate_gui_action, GuiError
        for action in (dict(action="click", x=800, y=0), dict(action="drag", x1=1, y1=1, x2=2, y2=-1),
                       dict(action="type_text", text="a\nb"), dict(action="hold_key", key="a", duration=3),
                       dict(action="press_key", key="a", modifiers=["alt", "alt"]),
                       dict(action="view_gui", delay=float("nan"))):
            with self.assertRaises(GuiError):
                validate_gui_action(action)

    @unittest.skipUnless(shutil.which("xev"), "Requires xev")
    def test_private_input_and_interruption(self):
        start = dict(action="gui_start", command="exec stdbuf -oL xev -geometry 600x400+0+0 > events", delay=.7)
        steps = [start, dict(action="click", x=120, y=150),
                 dict(action="type_text", text="Hi"), dict(action="press_key", key="enter"),
                 dict(action="hold_key", key="a", duration=.1), dict(action="double_click", x=90, y=110),
                 dict(action="right_click", x=100, y=80),
                 dict(action="drag", x1=100, y1=110, x2=180, y2=160), dict(action="view_gui")]
        with self.agent(*(dict(step, delay=step.get("delay", .1)) for step in steps)) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("test")
            runtime = agent.modules["gui_service"].display
            server, process = runtime.display.server, runtime.process
            self.assertEqual(list(map(len, self.frames)), [0] + [1]*len(steps))
            self.assertIn("YOUR CLICK", str(self.frames[2][0]["content"][0]))
            log = (self.work / "events").read_text()
            for mark in ("ButtonPress", "ButtonRelease", "button 3", "KeyPress", "KeyRelease", "Return", "180,160"):
                self.assertIn(mark, log, mark)
        self.assertIsNotNone(server.poll())
        self.assertIsNotNone(process.poll())
        with self.agent(FINISH, resume=True) as agent:
            self.assertEqual(agent.chat("test"), "done")
            self.assertEqual(self.frames[-1], [])

    @unittest.skipUnless(shutil.which("epiphany"), "Requires Epiphany")
    def test_browser(self):
        results = check()
        self.assertIn("click", [r.get("action") for r in results])
