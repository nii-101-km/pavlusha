import base64
import json
import tempfile
import unittest
from pathlib import Path

from pavcore import ModelModule
from pavcore.model_backend import ProviderContextOverflow
from pavcore.tools import Observation
from pavcore.types import AgentError, ProviderTurn
from PIL import Image

from pavlusha.assembly import assemble
from pavlusha.services.observations import Observations

VIEW = dict(action="view_image", path="test.png")
FINISH = dict(action="finish", summary="done")
INIT = dict(action="project_init", work=[dict(objective="inspect", status="ACTIVE"),
                                        dict(objective="verify", status="PLANNED")])


def images(messages):
    return [part["image_url"]["url"] for m in messages if isinstance(m["content"], list)
            for part in m["content"] if part["type"] == "image_url"]


class VisualTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.directory = self.root / "session"
        self.path = self.work / "test.png"
        im = Image.new("RGBA", (12, 8), "red")
        im.putpixel((0, 0), (0, 0, 0, 0))
        im.save(self.path)
        self.frames = []

    def agent(self, *steps, project=False, **kwargs):
        self.steps = iter(steps)
        return assemble(ModelModule(self), self.work, self.directory, "inspect",
                        project=project, images=True, **kwargs)

    def worker_completion(self, messages, **options):
        self.frames.append(images(messages))
        step = next(self.steps)
        if isinstance(step, Exception):
            raise step
        return ProviderTurn(json.dumps(step), "", "stop")

    def test_metadata_and_resume_immutable(self):
        original = self.path.read_bytes()
        with self.agent(VIEW) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("inspect")
            value = agent.session.read_history()[0]["result"]["value"]
            self.assertEqual(value["transparent_pixels"], 1)
            self.assertEqual((value["width"], value["height"]), (12, 8))
            self.assertEqual((value["alpha_min"], value["alpha_max"]), (0, 255))
        self.path.unlink()
        self.assertNotIn("base64", (self.directory / "session.json").read_text())
        with self.agent(FINISH, resume=True) as agent:
            self.assertEqual(agent.chat("inspect"), "done")
        self.assertEqual(self.frames[0], [])
        self.assertEqual(self.frames[1], self.frames[2])
        self.assertEqual(base64.b64decode(self.frames[-1][0].split(",")[1]), original)

    def test_webp_jpeg_and_history(self):
        im = Image.new("RGB", (4, 5), "green")
        im.save(self.work / "a.webp")
        im.save(self.work / "b.jpg")
        with self.agent(dict(VIEW, path="/work/a.webp"), dict(VIEW, path="b.jpg"), FINISH) as agent:
            agent.chat("inspect")
            self.assertEqual(agent.session.read_history()[0]["result"]["value"]["format"], "WEBP")
        self.assertTrue(self.frames[-1][0].startswith("data:image/png;base64,"))
        self.assertTrue(self.frames[-1][1].startswith("data:image/jpeg;base64,"))

    def test_paths_formats_limits(self):
        (self.work / "link").symlink_to(self.root)
        (self.work / "alias").symlink_to(self.path)
        (self.root / "secret.png").write_bytes(self.path.read_bytes())
        (self.work / "bad").write_bytes(b"not an image")
        Image.new("RGB", (4097, 1)).save(self.work / "wide.png")
        with (self.work / "large").open("wb") as handle:
            handle.truncate(8 * 1024 * 1024 + 1)
        Image.new("RGB", (2, 2), "red").save(self.work / "animated.png", save_all=True,
                                             append_images=[Image.new("RGB", (2, 2), "blue")])
        paths = ["bad", "wide.png", "animated.png", "large", "alias", "link/secret.png",
                 "../secret.png", "/etc/passwd", ".", "missing", "/work/../secret.png"]
        with self.agent(*(dict(VIEW, path=p) for p in paths), FINISH) as agent:
            agent.chat("inspect")
            for turn in agent.session.read_history()[:len(paths)]:
                self.assertEqual(turn["result"]["value"]["error"], "image_read_error")
        self.assertFalse(any(self.frames))

    def test_review_then_compaction(self):
        with self.agent(INIT, VIEW, dict(action="project_review_complete", handoff="checked"),
                        project=True, history_high=2) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("inspect")
        self.assertEqual(list(map(len, self.frames)), [0, 0, 1, 0])

    def test_simple_short_window(self):
        with self.agent(VIEW, VIEW, VIEW, FINISH, history_high=1) as agent:
            agent.chat("inspect")
        self.assertEqual(list(map(len, self.frames)), [0, 1, 1, 1])
        self.assertEqual(len(list((self.directory / "observations").iterdir())), 1)

    def test_overflow_drops_image(self):
        with self.agent(VIEW, ProviderContextOverflow(), FINISH) as agent:
            agent.chat("inspect")
        self.assertEqual(list(map(len, self.frames)), [0, 1, 0])

    def test_modified_snapshot_refused(self):
        with self.agent(VIEW) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("inspect")
        next((self.directory / "observations").iterdir()).write_bytes(b"changed")
        with self.agent(FINISH, resume=True) as agent:
            with self.assertRaisesRegex(AgentError, "damaged"):
                agent.chat("inspect")

    def test_lifetimes(self):
        service = Observations(self.directory)
        service.owners = {"see": "camera", "other": "another"}
        service.capture(1, (Observation(text="one"), Observation(text="persistent", lifetime="until_replaced")))
        def step(n, tool):
            service.committed(dict(turn_id=n, action=dict(action=tool), response={"content": "ok"}))
            messages = []
            service.prepare_turn((), messages)
            return [m["content"][0]["text"] for m in messages]
        self.assertEqual(step(1, "see"), ["one", "persistent"])
        self.assertEqual(step(2, "other"), ["persistent"])
        self.assertEqual(step(3, "see"), [])

    def test_invalid_observations(self):
        service = Observations(self.directory)
        for values in [(Observation(image="https://invalid.example"),),
                       (Observation(image="data:image/jpeg;base64,AA=="),),
                       (Observation(text="test"),) * 5, (Observation(),)]:
            with self.assertRaises(AgentError):
                service.capture(1, values)

    def test_explicit_disable_and_default_project(self):
        for enabled in (False, None):
            with assemble(ModelModule(self), self.work, self.directory, "inspect", images=enabled) as agent:
                self.assertEqual("images" in agent.modules, enabled is None)
                self.assertEqual("observations" in agent.modules, enabled is None)

    def test_resume_without_images_refused(self):
        with self.agent(VIEW) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("inspect")
        with self.assertRaisesRegex(AgentError, "--images"):
            assemble(ModelModule(self), self.work, self.directory, "inspect",
                     project=False, resume=True, images=False)

    def test_invalid_attachment_path_rejected(self):
        service = Observations(self.directory)
        with self.assertRaisesRegex(AgentError, "reference"):
            service.restore({"1": [dict(lifetime="history", text="test",
                                        digest="../escape", mime="image/png")]}, 1)

    def test_token_window_preserves_new_attachment(self):
        from unittest.mock import patch

        with patch("pavlusha.services.retention.TokenWindow.count", return_value=500):
            with self.agent(VIEW, FINISH, history_high=1, context_tokens=1000,
                            token_window={"tokenizer_url": "http://localhost"}) as agent:
                agent.chat("inspect")
                self.assertEqual(agent.modules["context"].after, 1)
        self.assertEqual(len(self.frames[-1]), 1)
