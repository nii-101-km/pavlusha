"""Idle scheduler for automatic dialog sleep.

Stdlib only. No file, network or model access: the host supplies
``busy`` and ``dispatch`` callbacks and owns CLI/UI/DB/permissions.
All state is guarded by the supplied ``threading.RLock`` (the same
lock as ``Dialogs.lock``) via a single ``threading.Condition``.
"""

import math
import threading
import time
from collections import deque

__all__ = ["AutoSleep"]

_HEX = frozenset("0123456789abcdef")


def _is_hex32(value):
    return type(value) is str and len(value) == 32 and all(c in _HEX for c in value)


class AutoSleep:
    """Dispatch queued dialog keys after a full idle delay.

    ``dispatch(key)`` is called once, under the supplied lock, for
    the oldest queued key when the queue is non-empty, not paused,
    ``busy()`` is false and the idle deadline has passed.  Dispatches
    are spaced by the full delay.  A failed dispatch is dropped
    (never retried) and never kills the worker thread.
    """

    def __init__(self, lock, seconds, busy, dispatch):
        if not isinstance(lock, type(threading.RLock())):
            raise TypeError("lock must be a threading.RLock")
        if type(seconds) is bool or not isinstance(seconds, (int, float)):
            raise TypeError("seconds must be a finite positive number")
        if not 0 < seconds <= threading.TIMEOUT_MAX or not math.isfinite(seconds):
            raise ValueError("seconds must be a finite positive number")
        if not callable(busy):
            raise TypeError("busy must be callable")
        if not callable(dispatch):
            raise TypeError("dispatch must be callable")
        self._lock = lock
        self._seconds = seconds
        self._busy = busy
        self._dispatch = dispatch
        self._cond = threading.Condition(lock)
        self._queue = deque()
        self._queued = set()
        self._deadline = None
        self._paused = False
        self._closed = False
        self._started = False
        self._thread = None

    @property
    def seconds(self):
        return self._seconds

    @property
    def paused(self):
        with self._lock:
            return self._paused

    def start(self):
        with self._lock:
            if self._started:
                raise RuntimeError("AutoSleep already started")
            if self._closed:
                raise RuntimeError("AutoSleep is closed")
            self._started = True
            self._thread = threading.Thread(
                target=self._run, name="pavlusha-auto-sleep", daemon=True)
            self._thread.start()

    def enqueue(self, key):
        if not _is_hex32(key):
            raise ValueError("Invalid dialog key")
        with self._lock:
            if self._closed or key in self._queued:
                return
            self._queued.add(key)
            self._queue.append(key)
            self._deadline = time.monotonic() + self._seconds
            self._cond.notify_all()

    def discard(self, key):
        if not _is_hex32(key):
            raise ValueError("Invalid dialog key")
        with self._lock:
            if key in self._queued:
                self._queued.discard(key)
                self._queue.remove(key)
                self._cond.notify_all()

    def queued(self, key):
        if not _is_hex32(key):
            raise ValueError("Invalid dialog key")
        with self._lock:
            return key in self._queued

    def activity(self):
        with self._lock:
            if self._closed:
                return
            self._deadline = time.monotonic() + self._seconds
            self._cond.notify_all()

    def pause(self):
        with self._lock:
            if self._closed:
                return
            self._paused = True
            self._cond.notify_all()

    def resume(self):
        with self._lock:
            if self._closed or not self._paused:
                return
            self._paused = False
            self._deadline = time.monotonic() + self._seconds
            self._cond.notify_all()

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._queue.clear()
            self._queued.clear()
            self._cond.notify_all()

    def join(self, timeout=None):
        # Must be called outside the lock (after close()).
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _is_busy(self):
        try:
            return bool(self._busy())
        except Exception:
            return True

    def _run(self):
        with self._cond:
            while not self._closed:
                if self._paused or not self._queue or self._is_busy():
                    self._cond.wait()
                    continue
                remaining = self._deadline - time.monotonic()
                if remaining > 0:
                    self._cond.wait(remaining)
                    continue
                key = self._queue.popleft()
                self._queued.discard(key)
                # Space the next dispatch by the full delay, even if
                # busy() stays false or dispatch() raises.
                self._deadline = time.monotonic() + self._seconds
                try:
                    self._dispatch(key)
                except Exception:
                    pass
