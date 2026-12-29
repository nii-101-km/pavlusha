"""Transient answer previews and cooperative pause at journal boundaries."""
import json
import re
import time

MAX_CLARIFICATION = 8000
MAX_PREVIEW = 4000
MAX_BUFFER = 16384
_PREFIX = re.compile(r'^\s*\{\s*"action"\s*:\s*"finish"\s*,\s*"summary"\s*:\s*"')
_RESET = {"request", "retry", "generation_retry", "action_completed"}


class LivePreviewParser:
    """Only decode a summary at the beginning of a finish response."""

    def __init__(self):
        self.reset()

    def reset(self):
        self._buf = ""
        self.preview = ""
        self._done = False

    def feed(self, kind, data):
        if kind in _RESET:
            self.reset()
        if kind != "content" or self._done:
            return self.preview
        text = data.get("text")
        if not isinstance(text, str):
            return self.preview
        self._buf += text[:MAX_BUFFER - len(self._buf)]
        self._done = len(self._buf) >= MAX_BUFFER
        match = _PREFIX.match(self._buf)
        if not match:
            return ""
        raw = self._buf[match.end()-1:]
        try:
            value, _ = json.JSONDecoder().raw_decode(raw)
            self._done = True
        except json.JSONDecodeError as error:
            # Drop an unfinished escape, never try to parse a later nested object.
            if error.msg.startswith("Invalid \\u"):
                raw = raw[:error.pos-1]
            elif raw.endswith("\\") and (len(raw)-len(raw.rstrip("\\"))) % 2:
                raw = raw[:-1]
            try:
                value = json.loads(raw + '"')
            except json.JSONDecodeError:
                return self.preview
        if value and 0xD800 <= ord(value[-1]) <= 0xDBFF:
            value = value[:-1]
        self.preview = value[:MAX_PREVIEW].encode("utf-8", "replace").decode()
        self._done |= len(value) >= MAX_PREVIEW
        return self.preview


class LiveOutput:
    def __init__(self, emit, interval=0.05):
        self.parser = LivePreviewParser()
        self.emit = emit
        self.interval = interval
        self.last = ""
        self.next_time = 0

    def __call__(self, kind, data):
        preview = self.parser.feed(kind, data)
        if preview == self.last:
            return
        now = time.monotonic()
        if not preview or now >= self.next_time:
            self.emit(preview)
            self.last = preview
            self.next_time = now + self.interval if preview else 0


class PauseSignals:
    """One bounded reply slot per run. Only the server writes before signalling."""

    def __init__(self, ctx):
        self.requested = ctx.Event()
        self.ready = ctx.Event()
        self.text = ctx.RawArray("B", MAX_CLARIFICATION * 4)
        self.size = ctx.RawValue("i", 0)

    def resume(self, encoded):
        self.text[:len(encoded)] = encoded
        self.size.value = len(encoded)
        self.ready.set()


class PauseController:
    def __init__(self, signals, cancelled, paused):
        self.signals = signals
        self.cancelled = cancelled
        self.paused = paused

    def should_cancel(self):
        return self.signals.requested.is_set()

    def take_pending(self):
        if not self.should_cancel():
            return False
        self.signals.requested.clear()
        return True

    def prompt_pause(self):
        self.paused()
        while not self.cancelled.is_set():
            if self.signals.ready.wait(0.05):
                text = bytes(self.signals.text[:self.signals.size.value]).decode()
                self.signals.ready.clear()
                return text
        return None
