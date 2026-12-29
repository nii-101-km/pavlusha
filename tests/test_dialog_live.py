import json, tempfile, threading, time, unittest
from pathlib import Path
from uuid import uuid4
from pavlusha_web.dialogs import Dialogs
from pavlusha_web.dialog_live import LivePreviewParser

class FakeLauncher:
    def __init__(self, root):
        self.data_dir=root/"state"; self.data_dir.mkdir(parents=True, exist_ok=True)
        self.sessions=self.data_dir/"sessions"; self.sessions.mkdir(exist_ok=True)
    def validate(self, data, require_task=False):
        return {k:data[k] for k in ("config","workdir","modules") if k in data} | {"task": data.get("task","")}
    def prepare_config(self, settings, dest):
        dest.mkdir(parents=True, exist_ok=True); return Path(settings["config"])

class LiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name); self.work=root/"work"; self.work.mkdir()
        self.config=root/"profile.json"; self.config.write_text(json.dumps({"runtime":{},"modules":[{"factory":"finish"}]}))
        self.app=FakeLauncher(root); self.ready=threading.Event(); self.release=threading.Event(); self.paused_seen=threading.Event()
        self.corrections=[]; self.mode="pause"  # pause | live | stoppaused
        def run(*args, **kwargs):
            self.ready.set()
            pc=kwargs.get("pause_controller"); cb=kwargs.get("live_callback")
            if self.mode=="live" and cb:
                cb("content", {"text": '{"action":"finish","summary":"Hel'})
                cb("content", {"text": 'lo \\u0041\\nwor'})
                cb("content", {"text": 'ld"}'})
                cb("content", {"text": '{"action":"finish","summary":"LEAK"}'})  # after done, ignored
            if pc:
                deadline=time.time()+5
                while time.time()<deadline:
                    if pc.take_pending():
                        self.paused_seen.set()
                        corr=pc.prompt_pause()
                        if corr is None: return ("stopped","") if kwargs.get("cancel_event") and kwargs["cancel_event"].is_set() else ("pending","")
                        self.corrections.append(corr); break
                    if self.release.is_set(): break
                    time.sleep(0.01)
            if not self.release.wait(5): raise TimeoutError
            return ("done","result")
        self.service=Dialogs(self.app, run); self.addCleanup(self.service.close); self.addCleanup(self.release.set)
        self.q=self.service.query
        self.req=dict(op="create", title="A", config=str(self.config), workdir=str(self.work), modules=["finish"], task="first", request_id=uuid4().hex)
        self.key=self.q(self.req)["id"]; self.send=dict(op="send", id=self.key, expected=0, request_id=uuid4().hex)
    def drain(self): self.service.pool.submit(lambda: None).result(timeout=3)
    def start(self):
        r=self.q(self.send); self.assertTrue(r["started"]); self.assertTrue(self.ready.wait(3)); return r["run_id"]
    def wait_paused(self):
        self.assertTrue(self.paused_seen.wait(3))
        for _ in range(50):
            if self.q(dict(op="get", id=self.key))["state"]=="paused": return
            time.sleep(0.02)
        self.fail("not paused")
    def test_pause_resume_once_and_stale(self):
        run=self.start()
        with self.assertRaises(ValueError): self.q(dict(op="pause", id=self.key, run_id=run, epoch=1))
        with self.assertRaises(ValueError): self.q(dict(op="pause", id=self.key, run_id=run, epoch=True))
        with self.assertRaises(ValueError): self.q(dict(op="pause", id=self.key, run_id=run, epoch=0, extra=1))
        self.assertEqual(self.q(dict(op="pause", id=self.key, run_id=run, epoch=0)), {"state":"pausing","epoch":1})
        self.wait_paused()
        self.assertEqual(self.q(dict(op="get", id=self.key))["epoch"],1)
        with self.assertRaises(ValueError): self.q(dict(op="pause", id=self.key, run_id=run, epoch=1))  # replay while paused
        with self.assertRaises(ValueError): self.q(dict(op="resume", id=self.key, run_id=run, epoch=0, text="x"))
        self.assertEqual(self.q(dict(op="resume", id=self.key, run_id=run, epoch=1, text="use B")), {"state":"running","epoch":1})
        with self.assertRaises(ValueError): self.q(dict(op="resume", id=self.key, run_id=run, epoch=1, text="again"))  # double submit
        with self.assertRaises(ValueError): self.q(dict(op="pause", id=self.key, run_id=run, epoch=0))  # stale replay after resume
        self.release.set(); self.drain()
        row=self.q(dict(op="get", id=self.key))
        self.assertEqual(row["state"],"done")
        self.assertEqual(self.corrections,["use B"])
        self.assertEqual([(m["role"],m["text"]) for m in row["messages"]], [("user","first"),("clarification","use B"),("assistant","result")])
        self.assertEqual(row["draft"],"")  # draft not overwritten by clarification
    def test_empty_resume_no_message(self):
        run=self.start(); self.q(dict(op="pause", id=self.key, run_id=run, epoch=0)); self.wait_paused()
        self.q(dict(op="resume", id=self.key, run_id=run, epoch=1, text="")); self.release.set(); self.drain()
        self.assertEqual([m["role"] for m in self.q(dict(op="get", id=self.key))["messages"]], ["user","assistant"])
    def test_paused_stop_unblocks(self):
        run=self.start(); self.q(dict(op="pause", id=self.key, run_id=run, epoch=0)); self.wait_paused()
        with self.assertRaises(ValueError):
            self.q(dict(op="stop", id=self.key, run_id=run, expected_state="paused", epoch=0))
        self.assertEqual(self.q(dict(op="stop", id=self.key, run_id=run, expected_state="paused", epoch=1)), {"state":"stopping"})
        self.drain()
        self.assertEqual(self.q(dict(op="get", id=self.key))["state"],"stopped")
    def test_live_snapshot_replace_and_inactive(self):
        self.mode="live"; run=self.start()
        for _ in range(50):
            live=self.q(dict(op="live", id=self.key, run_id=run))
            if live["preview"]: break
            time.sleep(0.02)
        self.assertEqual(live["preview"], "Hello A\nworld")
        self.assertGreaterEqual(live["seq"],1); self.assertEqual(live["epoch"],0)
        self.assertEqual(self.q(dict(op="live", id=self.key, run_id=uuid4().hex))["preview"],"")
        self.release.set(); self.drain()
        self.assertEqual(self.q(dict(op="live", id=self.key, run_id=run))["preview"],"")
    def test_parser_leaks_and_split_escapes(self):
        p=LivePreviewParser()
        self.assertEqual(p.feed("content", {"text": '{"action":"shell","summary":"secret"}'}), "")
        p.reset(); self.assertEqual(p.feed("content", {"text": '{"summary":"x","action":"finish"}'}), "")
        p.reset(); p.feed("content", {"text": '{"action":"finish","summary":"a\\'}); self.assertEqual(p.preview,"a")
        p.feed("content", {"text": 'u0041"}'}); self.assertEqual(p.preview,"aA")
        p.feed("request", {}); self.assertEqual(p.preview,"")
        p.feed("content", {"text": 'plain text'}); self.assertEqual(p.preview,"")

    def test_nested_tool_and_non_content_never_stream(self):
        parser = LivePreviewParser()
        payload = '{"action":"finish","summary":"hidden"}'
        for kind in ("reasoning", "request", "action_completed", "usage", "other"):
            self.assertEqual(parser.feed(kind, {"text": payload}), "")
        for prefix in ('{"action":"shell","arguments":', 'invalid', "X" * 17000):
            parser.reset()
            parser.feed("content", {"text": prefix})
            self.assertEqual(parser.feed("content", {"text": payload}), "")

    def test_fragmented_unicode_and_request_reset(self):
        parser = LivePreviewParser()
        text = 'Луна 🌒 "яркая"\n\\'
        packet = json.dumps(dict(action="finish", summary=text))
        for char in packet:
            preview = parser.feed("content", {"text": char})
            preview.encode()
            self.assertTrue(text.startswith(preview), repr(preview))
        self.assertEqual(parser.preview, text)
        self.assertEqual(parser.feed("generation_retry", {}), "")
        packet = json.dumps(dict(action="finish", summary="a" * 20000))
        self.assertEqual(len(parser.feed("content", {"text": packet})), 4000)
