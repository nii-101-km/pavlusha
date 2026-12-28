"""Linux XTEST client for Steelman Labs Dexter-1, binary protocol 106."""

import io
import json
import math
import os
import re
import signal
import sys
import time
from uuid import uuid4

# The private 800x600 display is scaled to a supported grid of the same aspect ratio.
RECT = dict(x=0, y=0, w=1024, h=768)
PROTOCOL = 106
MAX_STEPS = 64
WARMUP_SECONDS = 90
ACTION_SECONDS = 20
DISPLAY_SIZE = (800, 600)

_INVALID = {"error": "Invalid input."}
_GENERIC = {"error": "Check the local Dexter server, key and protocol 106."}
_TIMEOUT = {"error": "Dexter timed out. Check the display before retrying."}


def rows_for(message):
    if not isinstance(message, dict):
        raise ValueError
    rows = message.get("rows")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 16:
        raise ValueError
    for row in rows:
        if (
            not isinstance(row, list)
            or len(row) != 5
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in row)
            or any(not 0 <= v <= 1 for v in row[:4])
            or not -1 <= row[4] <= 1
        ):
            raise ValueError
    return rows


class _GestureTracker:
    """One gesture per call: one button press/hold/release, or one-direction scroll."""

    def __init__(self):
        self.button = None
        self.released = False
        self.scroll_dir = 0

    def validate_batch(self, rows):
        button, released, direction = self.button, self.released, self.scroll_dir
        for _, _, left, right, scroll in rows:
            left, right = left > 0.5, right > 0.5
            if abs(scroll) >= 0.5:
                if left or right or button or direction * scroll < 0:
                    raise ValueError
                direction = 1 if scroll > 0 else -1
            elif left or right:
                current = 1 if left else 3
                if (
                    (left and right)
                    or direction
                    or released
                    or button not in (None, current)
                ):
                    raise ValueError
                button = current
            elif button:
                released = True
        self.button, self.released, self.scroll_dir = button, released, direction


class Pointer:
    def __init__(self, display):
        self.display = display
        self.root = display.screen().root
        geometry = self.root.get_geometry()
        self.w, self.h = geometry.width, geometry.height
        if (self.w, self.h) != DISPLAY_SIZE:
            raise ValueError
        self.buttons = set()
        self.scroll = 0

    def capture(self):
        from PIL import Image
        from Xlib import X

        data = self.root.get_image(0, 0, self.w, self.h, X.ZPixmap, 0xFFFFFFFF)
        image = Image.frombytes("RGB", (self.w, self.h), data.data, "raw", "BGRX")
        buf = io.BytesIO()
        image.resize((RECT["w"], RECT["h"]), Image.Resampling.BILINEAR).save(
            buf, "JPEG", quality=90
        )
        return buf.getvalue()

    def state(self):
        pointer = self.root.query_pointer()
        scroll, self.scroll = self.scroll, 0
        return [
            pointer.root_x / self.w,
            pointer.root_y / self.h,
            float(1 in self.buttons),
            float(3 in self.buttons),
            float(scroll),
        ]

    def release(self):
        from Xlib import X
        from Xlib.ext import xtest

        for button in list(self.buttons):
            xtest.fake_input(self.display, X.ButtonRelease, button)
        self.buttons.clear()
        self.display.sync()

    def play(self, row):
        from Xlib import X
        from Xlib.ext import xtest

        x, y, left, right, scroll = row
        target = {button for button, value in ((1, left), (3, right)) if value > 0.5}
        if self.buttons - target:
            self.release()
        else:
            xtest.fake_input(
                self.display,
                X.MotionNotify,
                x=min(round(x * self.w), self.w - 1),
                y=min(round(y * self.h), self.h - 1),
            )
        for button in target - self.buttons:
            self.buttons.add(button)
            xtest.fake_input(self.display, X.ButtonPress, button)
        if abs(scroll) >= 0.5:
            button = 4 if scroll > 0 else 5
            self.buttons.add(button)
            xtest.fake_input(self.display, X.ButtonPress, button)
            xtest.fake_input(self.display, X.ButtonRelease, button)
            self.buttons.remove(button)
            self.scroll = scroll
        self.display.sync()


def drive(ws, pointer, instruction):
    import msgpack

    session = uuid4().hex
    session_started = False

    def send(kind, **data):
        ws.send(msgpack.packb(dict(type=kind, **data), use_bin_type=True))

    def receive(kind, timeout=3):
        data = msgpack.unpackb(ws.recv(timeout=timeout), raw=False)
        if not isinstance(data, dict) or data.get("type") != kind:
            raise ValueError
        if (
            kind in ("session_ready", "obs_ack", "actions", "session_ended")
            and data.get("session_id") != session
        ):
            raise ValueError
        return data

    def cleanup():
        try:
            pointer.release()
        except Exception:
            pass
        if session_started:
            try:
                send("session_end", session_id=session)
            except Exception:
                pass

    try:
        send(
            "config",
            protocol_version=PROTOCOL,
            package_version="0.2.0",
            platform="linux",
            features=[],
        )
        config = receive("server_config")
        hz = config.get("control_hz")
        schedule = config.get("image_schedule")
        stride = schedule.get("request_stride") if isinstance(schedule, dict) else None
        combine = config.get("combine")
        if (
            config.get("protocol_version") != PROTOCOL
            or type(config.get("protocol_version")) is not int
            or not isinstance(combine, dict)
            or combine.get("name") != "play_steps"
            or type(hz) is not int
            or not 1 <= hz <= 60
            or type(stride) is not int
            or not 1 <= stride <= 16
        ):
            raise ValueError
        send("view", wanted=RECT, display=RECT)
        if receive("view_set").get("capture") != RECT:
            raise ValueError
        send("warmup", frame=pointer.capture())
        receive("warmup_done", WARMUP_SECONDS)
        send("session_begin", session_id=session)
        session_started = True
        receive("session_ready")
        send("instruction", session_id=session, text=instruction, frame_id=0)
        started = time.monotonic()
        frame = steps = 0
        status = "limit"
        rows = None
        action = None
        gesture = _GestureTracker()
        while (
            frame < MAX_STEPS * stride and time.monotonic() - started < ACTION_SECONDS
        ):
            tick = time.monotonic()
            send(
                "obs",
                session_id=session,
                frame=pointer.capture(),
                state=pointer.state(),
                frame_id=frame,
                t=tick - started,
                request=frame % stride == 0,
            )
            ack = receive("obs_ack").get("frame_id")
            if type(ack) is not int or ack != frame:
                raise ValueError
            if frame % stride == 0:
                action = receive("actions", 5)
                if (
                    action.get("read_frame_id") != frame
                    or type(action.get("read_frame_id")) is not int
                ):
                    raise ValueError
                if time.monotonic() - started >= ACTION_SECONDS:
                    raise ValueError
                rows = rows_for(action)
                if len(rows) != stride or action.get("step_status") not in (
                    "none",
                    "complete",
                    "impossible",
                ):
                    raise ValueError
                gesture.validate_batch(rows)
                steps += 1
                if action["step_status"] == "impossible":
                    status = "impossible"
                    break
            if time.monotonic() - started >= ACTION_SECONDS:
                break
            pointer.play(rows[frame % stride])
            frame += 1
            if (
                frame % stride == 0
                and action is not None
                and action["step_status"] == "complete"
            ):
                status = "complete"
                break
            time.sleep(max(0, tick + 1 / hz - time.monotonic()))
        result = dict(
            status=status, steps=steps, seconds=round(time.monotonic() - started, 2)
        )
    except BaseException:
        cleanup()
        raise
    pointer.release()
    send("session_end", session_id=session)
    receive("session_ended")
    return result


def _validate_input(args):
    if not isinstance(args, dict) or set(args) - {"port", "instruction", "key"}:
        return None
    port, instruction = args.get("port"), args.get("instruction")
    key = args.get("key", "")
    if type(port) is not int or not 1 <= port <= 65535:
        return None
    if (
        not isinstance(instruction, str)
        or not 1 <= len(instruction) <= 300
        or not instruction.strip()
        or not instruction.isprintable()
    ):
        return None
    if not isinstance(key, str) or any(not 33 <= ord(c) <= 126 for c in key):
        return None
    return port, instruction, key


def main():
    try:
        import msgpack  # noqa: F401
        from websockets.exceptions import ConnectionClosed
        from websockets.sync.client import connect
        from Xlib.display import Display
    except ImportError:
        return {"error": "Install pavlusha[dexter]."}
    try:
        args = json.load(sys.stdin)
    except Exception:
        return dict(_INVALID)
    validated = _validate_input(args)
    if validated is None:
        return dict(_INVALID)
    port, instruction, key = validated
    if not os.environ.get("XAUTHORITY") or not re.fullmatch(
        r":\d+", os.environ.get("DISPLAY", "")
    ):
        return dict(_INVALID)
    headers = {"Authorization": "Bearer " + key} if key else {}
    endpoint = f"ws://127.0.0.1:{port}/ws"
    try:
        display = Display()
        try:
            pointer = Pointer(display)
            if not pointer.root.query_tree().children:
                return {
                    "error": "No application window on the private display. No input sent."
                }
            with connect(
                endpoint,
                additional_headers=headers,
                proxy=None,
                compression=None,
                open_timeout=3,
                close_timeout=0.5,
                max_size=65536,
            ) as ws:
                try:
                    return drive(ws, pointer, instruction)
                finally:
                    pointer.release()
        finally:
            display.close()
    except ConnectionRefusedError:
        return {"error": "Local Dexter server is not listening on the configured port."}
    except ConnectionClosed as exc:
        errors = {
            1008: "Dexter is busy with another session.",
            4401: "Dexter rejected the server key.",
            1011: "Dexter inference failed. Check the server log.",
        }
        code = exc.rcvd.code if getattr(exc, "rcvd", None) else None
        return {
            "error": errors.get(
                code, "Dexter disconnected. Check the display before retrying."
            )
        }
    except TimeoutError:
        return dict(_TIMEOUT)
    except Exception:
        return dict(_GENERIC)


def stop(signum, frame):
    raise SystemExit(1)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    try:
        print(json.dumps(main()))
    except TimeoutError:
        print(json.dumps(_TIMEOUT))
    except KeyboardInterrupt:
        print(json.dumps(_GENERIC))
    except Exception:
        print(json.dumps(_GENERIC))
