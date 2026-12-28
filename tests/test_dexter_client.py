import io
import json
import os
import sys
import time
import types
import unittest
from unittest import mock

from pavlusha.backends.bubblewrap import _dexter_client as dc


def fake_msgpack():
    m = types.ModuleType("msgpack")
    m.packb = lambda obj, use_bin_type=True: json.dumps(obj).encode()
    m.unpackb = lambda data, raw=False: json.loads(data.decode())
    return m


class FakePointer:
    def __init__(self):
        self.played = []
        self.releases = 0

    def capture(self):
        return "frame"

    def state(self):
        return [0.0, 0.0, 0.0, 0.0, 0.0]

    def play(self, row):
        self.played.append(list(row))

    def release(self):
        self.releases += 1


class FakeWS:
    def __init__(
        self,
        batches,
        stride=2,
        hz=10,
        fail_ack_frame=None,
        bad_config=False,
        bad_session_actions=False,
    ):
        self.batches = list(batches)
        self.stride = stride
        self.hz = hz
        self.fail_ack_frame = fail_ack_frame
        self.bad_config = bad_config
        self.bad_session_actions = bad_session_actions
        self.sent = []
        self.queue = []
        self.timeouts = []
        self.session = None

    def send(self, data):
        msg = json.loads(data.decode())
        self.sent.append(msg)
        t = msg["type"]
        if t == "config":
            self.queue.append(
                {
                    "type": "server_config",
                    "protocol_version": 105 if self.bad_config else 106,
                    "control_hz": self.hz,
                    "image_schedule": {"request_stride": self.stride},
                    "combine": {"name": "play_steps"},
                }
            )
        elif t == "view":
            self.queue.append({"type": "view_set", "capture": dc.RECT})
        elif t == "warmup":
            self.queue.append({"type": "warmup_done"})
        elif t == "session_begin":
            self.session = msg["session_id"]
            self.queue.append({"type": "session_ready", "session_id": self.session})
        elif t == "obs":
            if self.fail_ack_frame == msg["frame_id"]:
                self.queue.append(TimeoutError("lost"))
            else:
                self.queue.append(
                    {
                        "type": "obs_ack",
                        "session_id": self.session,
                        "frame_id": msg["frame_id"],
                    }
                )
            if msg["request"]:
                status, rows = self.batches.pop(0)
                self.queue.append(
                    {
                        "type": "actions",
                        "session_id": "bad"
                        if self.bad_session_actions
                        else self.session,
                        "read_frame_id": msg["frame_id"],
                        "step_status": status,
                        "rows": rows,
                    }
                )
        elif t == "session_end":
            self.queue.append({"type": "session_ended", "session_id": self.session})

    def recv(self, timeout=3):
        self.timeouts.append(timeout)
        item = self.queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return json.dumps(item).encode()

    def kinds(self):
        return [m["type"] for m in self.sent]


def row(x=0.5, y=0.5, left=0, right=0, scroll=0):
    return [x, y, left, right, scroll]


class DriveTests(unittest.TestCase):
    def setUp(self):
        self._old = sys.modules.get("msgpack")
        sys.modules["msgpack"] = fake_msgpack()
        self._p1 = mock.patch.object(time, "monotonic", return_value=0.0)
        self._p1.start()
        self._p2 = mock.patch.object(time, "sleep", return_value=None)
        self._p2.start()

    def tearDown(self):
        self._p1.stop()
        self._p2.stop()
        if self._old is None:
            sys.modules.pop("msgpack", None)
        else:
            sys.modules["msgpack"] = self._old

    def test_drag_over_multiple_predictions(self):
        ws = FakeWS(
            [
                ("none", [row(left=1), row(x=0.6, left=1)]),
                ("complete", [row(x=0.7, left=1), row(x=0.8)]),
            ]
        )
        p = FakePointer()
        r = dc.drive(ws, p, "drag")
        self.assertEqual(r["status"], "complete")
        self.assertEqual(r["steps"], 2)
        self.assertEqual(len(p.played), 4)
        self.assertGreaterEqual(p.releases, 1)
        self.assertIn("session_end", ws.kinds())

    def test_scroll_success(self):
        ws = FakeWS([("complete", [row(scroll=1.0)])], stride=1)
        p = FakePointer()
        self.assertEqual(dc.drive(ws, p, "scroll")["status"], "complete")
        self.assertEqual(p.played, [row(scroll=1.0)])

    def test_invalid_batch_applies_nothing(self):
        ws = FakeWS([("complete", [row(left=1), [2, 0, 0, 0, 0]])])
        p = FakePointer()
        with self.assertRaises(ValueError):
            dc.drive(ws, p, "x")
        self.assertEqual(p.played, [])
        self.assertGreaterEqual(p.releases, 1)

    def test_double_press_across_predictions(self):
        ws = FakeWS(
            [("none", [row(left=1), row()]), ("complete", [row(left=1), row()])]
        )
        p = FakePointer()
        with self.assertRaises(ValueError):
            dc.drive(ws, p, "x")
        self.assertEqual(len(p.played), 2)  # only first batch

    def test_switch_and_mixed_invalid(self):
        for rows in ([row(left=1), row(right=1)], [row(left=1), row(scroll=1.0)]):
            ws = FakeWS([("complete", rows)])
            p = FakePointer()
            with self.assertRaises(ValueError):
                dc.drive(ws, p, "x")
            self.assertEqual(p.played, [])

    def test_mixed_same_row_rejected_before_first_motion(self):
        for mixed in (
            row(left=1, scroll=1),
            row(right=1, scroll=-0.5),
            row(left=1, right=1),
        ):
            p = FakePointer()
            with self.assertRaises(ValueError):
                dc.drive(FakeWS([("complete", [row(), mixed])]), p, "x")
            self.assertEqual(p.played, [])

    def test_cancel_during_drag(self):
        ws = FakeWS([("complete", [row(left=1), row()])])
        p = FakePointer()
        with mock.patch.object(time, "sleep", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                dc.drive(ws, p, "drag")
        self.assertEqual(p.played, [row(left=1)])
        self.assertEqual(p.releases, 1)

    def test_scroll_direction_change_invalid(self):
        ws = FakeWS(
            [("none", [row(scroll=1.0)]), ("complete", [row(scroll=-1.0)])], stride=1
        )
        p = FakePointer()
        with self.assertRaises(ValueError):
            dc.drive(ws, p, "x")
        self.assertEqual(len(p.played), 1)

    def test_impossible(self):
        ws = FakeWS([("impossible", [row(), row()])])
        p = FakePointer()
        r = dc.drive(ws, p, "x")
        self.assertEqual(r["status"], "impossible")
        self.assertEqual(p.played, [])

    def test_stale_frame(self):
        ws = FakeWS([("complete", [row(), row()])])
        orig = ws.send

        def send(data):
            orig(data)
            if json.loads(data.decode())["type"] == "obs":
                for q in ws.queue:
                    if isinstance(q, dict) and q.get("type") == "obs_ack":
                        q["frame_id"] += 1

        ws.send = send
        p = FakePointer()
        with self.assertRaises(ValueError):
            dc.drive(ws, p, "x")
        self.assertEqual(p.played, [])
        self.assertGreaterEqual(p.releases, 1)

    def test_bad_session_actions(self):
        ws = FakeWS([("complete", [row(), row()])], bad_session_actions=True)
        p = FakePointer()
        with self.assertRaises(ValueError):
            dc.drive(ws, p, "x")
        self.assertEqual(p.played, [])

    def test_bad_config(self):
        ws = FakeWS([], bad_config=True)
        p = FakePointer()
        with self.assertRaises(ValueError):
            dc.drive(ws, p, "x")
        self.assertNotIn("obs", ws.kinds())

    def test_late_action(self):
        calls = {"n": 0}

        def mono():
            calls["n"] += 1
            return 0.0 if calls["n"] <= 2 else 25.0

        with mock.patch.object(time, "monotonic", mono):
            ws = FakeWS([("complete", [row(), row()])])
            p = FakePointer()
            with self.assertRaises(ValueError):
                dc.drive(ws, p, "x")
        self.assertEqual(p.played, [])
        self.assertGreaterEqual(p.releases, 1)

    def test_lost_ack_after_press_cleanup_no_replay(self):
        ws = FakeWS(
            [("none", [row(left=1), row(left=1)]), ("complete", [row(), row()])],
            fail_ack_frame=2,
        )
        p = FakePointer()
        with self.assertRaises(TimeoutError):
            dc.drive(ws, p, "x")
        self.assertEqual(len(p.played), 2)
        self.assertGreaterEqual(p.releases, 1)
        self.assertEqual(
            ws.kinds().count("obs"), 3
        )  # frames 0,1,2 only; no replay after lost ack
        self.assertIn("session_end", ws.kinds())

    def test_rows_for_rejects_bad(self):
        for bad in (
            {"rows": [[True, 0, 0, 0, 0]]},
            {"rows": [[float("nan"), 0, 0, 0, 0]]},
            {"rows": []},
            {"rows": [[0, 0, 0, 0, 2]]},
        ):
            with self.assertRaises(ValueError):
                dc.rows_for(bad)


class MainTests(unittest.TestCase):
    def setUp(self):
        self.saved = {
            k: sys.modules.get(k)
            for k in list(sys.modules)
            if k.split(".")[0] in ("msgpack", "websockets", "Xlib", "PIL")
        }
        for k in list(sys.modules):
            if k.split(".")[0] in ("msgpack", "websockets", "Xlib", "PIL"):
                del sys.modules[k]
        sys.modules["msgpack"] = fake_msgpack()
        exc = types.ModuleType("websockets.exceptions")
        exc.ConnectionClosed = type("ConnectionClosed", (Exception,), {"rcvd": None})
        ws_pkg = types.ModuleType("websockets")
        ws_pkg.exceptions = exc
        sync = types.ModuleType("websockets.sync")
        client = types.ModuleType("websockets.sync.client")
        self.connect_calls = []

        class FakeWSObj:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def connect(endpoint, **kw):
            self.connect_calls.append((endpoint, kw))
            return FakeWSObj()

        client.connect = connect
        sync.client = client
        ws_pkg.sync = sync
        sys.modules.update(
            {
                "websockets": ws_pkg,
                "websockets.exceptions": exc,
                "websockets.sync": sync,
                "websockets.sync.client": client,
            }
        )
        # Fake Xlib / PIL
        xlib = types.ModuleType("Xlib")
        X = types.SimpleNamespace(
            ZPixmap=0, MotionNotify=1, ButtonPress=2, ButtonRelease=3
        )
        xlib.X = X
        ext = types.ModuleType("Xlib.ext")
        xtest = types.ModuleType("Xlib.ext.xtest")
        xtest.fake_input = lambda *a, **k: None
        ext.xtest = xtest
        xlib.ext = ext
        disp_mod = types.ModuleType("Xlib.display")

        class Geom:
            width = 800
            height = 600

        class Root:
            def get_geometry(self):
                return Geom()

            def query_tree(self):
                return types.SimpleNamespace(children=[object()])

            def query_pointer(self):
                return types.SimpleNamespace(root_x=0, root_y=0)

        class Screen:
            root = Root()

        class Display:
            def __init__(self):
                self.screen_ = Screen()

            def screen(self):
                return self.screen_

            def sync(self):
                pass

            def close(self):
                pass

        disp_mod.Display = Display
        xlib.display = disp_mod
        sys.modules.update(
            {
                "Xlib": xlib,
                "Xlib.X": X,
                "Xlib.ext": ext,
                "Xlib.ext.xtest": xtest,
                "Xlib.display": disp_mod,
            }
        )
        pil = types.ModuleType("PIL")
        pil.Image = types.SimpleNamespace(
            frombytes=lambda *a, **k: types.SimpleNamespace(
                resize=lambda *a, **k: types.SimpleNamespace(save=lambda *a, **k: None)
            ),
            Resampling=types.SimpleNamespace(BILINEAR=1),
        )
        sys.modules["PIL"] = pil
        self._env = mock.patch.dict(
            os.environ, {"DISPLAY": ":0", "XAUTHORITY": "/tmp/xauth"}, clear=False
        )
        self._env.start()

    def tearDown(self):
        self._env.stop()
        for k in list(sys.modules):
            if k.split(".")[0] in ("msgpack", "websockets", "Xlib", "PIL"):
                del sys.modules[k]
        sys.modules.update(self.saved)

    def run_main(self, payload, env=None):
        if env is not None:
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(sys, "stdin", io.StringIO(payload)):
                    return dc.main()
        with mock.patch.object(sys, "stdin", io.StringIO(payload)):
            return dc.main()

    def test_invalid_inputs(self):
        cases = [
            '{"port":true,"instruction":"hi"}',
            '{"port":0,"instruction":"hi"}',
            '{"port":65536,"instruction":"hi"}',
            '{"port":"1","instruction":"hi"}',
            '{"port":1,"instruction":"  "}',
            '{"port":1,"instruction":"a\\nb"}',
            '{"port":1,"instruction":"' + "x" * 301 + '"}',
            '{"port":1,"instruction":"hi","key":"a b"}',
            '{"port":1,"instruction":"hi","key":"caf\\u00e9"}',
            '{"port":1,"instruction":"hi","extra":1}',
            "not json",
            "[]",
        ]
        for c in cases:
            self.assertIn("error", self.run_main(c), c)
            self.assertEqual(self.connect_calls, [])
        self.assertIn(
            "error",
            self.run_main(
                '{"port":1,"instruction":"hi"}',
                env={"DISPLAY": ":abc", "XAUTHORITY": "x"},
            ),
        )
        self.assertIn(
            "error",
            self.run_main('{"port":1,"instruction":"hi"}', env={"DISPLAY": ":0"}),
        )

    def test_connect_args(self):
        with mock.patch.object(
            dc, "drive", return_value={"status": "complete", "steps": 1, "seconds": 0.0}
        ):
            r = self.run_main('{"port":1234,"instruction":"hi","key":"secret"}')
        self.assertEqual(r["status"], "complete")
        self.assertEqual(len(self.connect_calls), 1)
        ep, kw = self.connect_calls[0]
        self.assertEqual(ep, "ws://127.0.0.1:1234/ws")
        self.assertEqual(kw["additional_headers"], {"Authorization": "Bearer secret"})
        self.assertIsNone(kw["proxy"])
        self.assertIsNone(kw["compression"])
        self.assertEqual(
            (kw["open_timeout"], kw["close_timeout"], kw["max_size"]), (3, 0.5, 65536)
        )

    def test_interrupted_scroll_releases_wheel(self):
        from Xlib import X
        from Xlib.display import Display
        from Xlib.ext import xtest

        p = dc.Pointer(Display())
        with mock.patch.object(
            xtest, "fake_input", side_effect=[None, SystemExit, None]
        ) as send:
            with self.assertRaises(SystemExit):
                p.play(row(scroll=1))
            p.release()
            send.assert_called_with(p.display, X.ButtonRelease, 4)
        self.assertFalse(p.buttons)

    def test_pointer_wrong_size(self):
        class Geom:
            width = 1024
            height = 768

        class Root:
            def get_geometry(self):
                return Geom()

        class Screen:
            root = Root()

        with self.assertRaises(ValueError):
            dc.Pointer(types.SimpleNamespace(screen=lambda: Screen()))


if __name__ == "__main__":
    unittest.main()
