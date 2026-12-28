import hashlib
import json
import os
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from pavcore import ModelModule
from pavcore.types import ProviderTurn

from pavlusha.assembly import assemble

XML = (
    '<mxfile><diagram name="Page"><mxGraphModel><root><mxCell id="0"/><mxCell id="1" parent="0"/>'
    '<mxCell id="2" value="Павлуша" style="rounded=1;fontSize=18;" vertex="1" parent="1">'
    '<mxGeometry x="40" y="40" width="160" height="70" as="geometry"/></mxCell>'
    "</root></mxGraphModel></diagram></mxfile>"
)
FINISH = dict(action="finish", summary="done")
SAVE = dict(action="drawio_save", output_path="схема.drawio", xml=XML)
EXPORT = dict(action="drawio_export", path="схема.drawio", output_path="out.png")
WRITE = dict(action="write_code_from_reasoning", destination="test.py", mode="create")


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.frames = []

    def agent(self, *steps, **options):
        self.steps = iter(steps)
        return assemble(
            ModelModule(self), self.work, self.root / "session", "test", project=False, **options
        )

    def worker_completion(self, messages, **options):
        self.frames.append(messages)
        step = next(self.steps)
        if callable(step):
            step = step(messages)
        action, content = step if isinstance(step, tuple) else (step, "")
        return ProviderTurn(json.dumps(action), content, "stop")

    def run_steps(self, *steps, **options):
        with self.agent(*steps, FINISH, **options) as agent:
            self.assertEqual(agent.chat("test"), "done")
            return [
                turn["result"]["value"]
                for turn in agent.session.read_history()
                if turn.get("action") and turn["action"]["action"] != "finish"
            ]

    def test_opt_in(self):
        with self.agent() as agent:
            for name in ("filesystem", "drawio", "reasoning_code"):
                self.assertNotIn(name, agent.modules)
        with self.assertRaisesRegex(ValueError, "requires --drawio"):
            self.agent(drawio_executable="/test")

    def test_files(self):
        text = "один\r\nдва\r\nдва\r\n"
        write = dict(action="write_file", path="текст.txt", text=text)
        edit = dict(action="replace_text", path=write["path"], old="один", new="раз")
        results = self.run_steps(
            write,
            write,
            dict(action="list_directory"),
            dict(action="read_file", path=write["path"], start=2, count=1),
            dict(action="find_text", path=write["path"], pattern="^два", limit=1),
            dict(edit, old="два"),
            dict(edit, revision="stale"),
            edit,
            filesystem=True,
        )
        self.assertIn("error", results[1])
        self.assertEqual(results[2]["entries"], [write["path"]])
        self.assertEqual(results[3]["lines"], ["2: два"])
        self.assertEqual(results[3], results[4])
        self.assertIn("error", results[5])
        self.assertIn("error", results[6])
        self.assertNotEqual(results[7]["revision"], results[0]["revision"])
        self.assertEqual((self.work / write["path"]).read_bytes(), text.replace("один", "раз").encode())

    def test_unique_match_and_revision(self):
        target = self.work / "source.txt"
        target.write_text("aaa")
        edit = dict(action="replace_text", path=target.name, old="aa", new="x")
        update = dict(edit, old="aaa", revision=hashlib.sha256(b"aaa").hexdigest())
        failed, saved = self.run_steps(edit, update, filesystem=True)
        self.assertIn("error", failed)
        self.assertEqual(saved["bytes"], 1)
        self.assertEqual(target.read_text(), "x")

    def test_links_and_invalid_input(self):
        target = self.work / "data"
        target.write_text("test")
        (self.work / "link").symlink_to(target)
        os.link(target, self.work / "hardlink")
        os.mkfifo(self.work / "pipe")
        results = self.run_steps(
            *(
                dict(action="read_file", path=p)
                for p in ("link", "hardlink", "pipe", "../other", "/etc/passwd")
            ),
            dict(SAVE, xml="<!DOCTYPE x>" + XML),
            dict(SAVE, xml="<mxfile/>"),
            SAVE,
            SAVE,
            filesystem=True,
            drawio=True,
        )
        self.assertTrue(all("error" in r for r in results[:-2]), results)
        self.assertEqual(results[-2]["pages"], 1)
        self.assertIn("error", results[-1])
        self.assertEqual((self.work / SAVE["output_path"]).read_text(), XML)

    @unittest.skipUnless(os.getenv("PAVLUSHA_TEST_DRAWIO"), "Optional draw.io Desktop export")
    def test_export(self):
        results = self.run_steps(
            SAVE,
            EXPORT,
            EXPORT,
            dict(action="view_image", path="out.png"),
            drawio=True,
            drawio_executable=os.environ["PAVLUSHA_TEST_DRAWIO"],
        )
        self.assertGreater(results[1]["bytes"], 100)
        self.assertIn("error", results[2])
        self.assertIn("data:image/png;base64,", str(self.frames[-1]))

    def test_blocks(self):
        def previous(messages):
            ref = re.search(r"([0-9a-f]{12}:1) \(turn 1\)", str(messages)).group(1)
            return dict(WRITE, block_ref=ref, destination="previous.py")

        results = self.run_steps(
            (dict(WRITE, block_index=2), "~~~\nfirst\n~~~\n~~~py\n  second\n~~~"),
            previous,
            (WRITE, "~~~\nrefused\n~~~"),
            (dict(WRITE, mode="overwrite"), "~~~\nnew\n~~~"),
            (WRITE, "~~~\nunfinished"),
            (WRITE, "~~~\na\n~~~\n~~~\nb\n~~~"),
            dict(WRITE, block_ref="expired"),
            reasoning_code=True,
        )
        self.assertEqual((self.work / "previous.py").read_text(), "first\n")
        self.assertEqual((self.work / "test.py").read_text(), "new\n")
        self.assertEqual(results[0]["bytes"], len("  second\n"))
        for index in (2, 4, 5, 6):
            self.assertIn("error", results[index])

    def test_expiry(self):
        with self.agent((WRITE, "~~~\nvalue\n~~~"), reasoning_code=True) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("test")
            ref = next(iter(agent.modules["reasoning_code"].store.blocks))
        results = self.run_steps(
            dict(WRITE, block_ref=ref, destination="old"), reasoning_code=True, resume=True
        )
        self.assertIn("expired", results[-1].get("error", ""), results)
        self.assertNotIn("Saved code block references", str(self.frames[-2]))

    def test_context_reset(self):
        with self.agent((WRITE, "~~~\nvalue\n~~~"), reasoning_code=True) as agent:
            with self.assertRaises(StopIteration):
                agent.chat("test")
            ref = next(iter(agent.modules["reasoning_code"].store.blocks))
            agent.session.reset_context()
            self.steps = iter([dict(WRITE, block_ref=ref, destination="old.py"), FINISH])
            self.assertEqual(agent.chat("test"), "done")
            self.assertFalse((self.work / "old.py").exists())
            self.assertNotIn("Saved code block references", str(self.frames[-2]))

    def test_compaction(self):
        self.run_steps((WRITE, "~~~\nvalue\n~~~"), reasoning_code=True, history_high=1)
        self.assertNotIn("Saved code block references", str(self.frames[-1]))
