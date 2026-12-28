"""Thread-safe sleep gate for a trusted private host.

The host explicitly calls :meth:`SleepGate.try_run` synchronously from
its own worker thread.  This module owns no threads, timers, loops,
model calls, session access, I/O, network, CLI or registration; it
only arbitrates between foreground use and one sleep callback at a
time.

A sleep callback is invoked at most once, without the gate lock held,
and only when the gate is not closed or paused, no sleep is active,
no foreground caller is active or waiting, and the injected monotonic
clock shows that ``idle_delay`` has elapsed since the last idle
restart (construction, the last foreground exit, or :meth:`resume`).

Foreground use reserves priority *before* waiting: a waiting
foreground caller already blocks fresh sleeps, cancels an active
sleep through that run's private :class:`threading.Event`, and waits
until the callback has actually exited before entering.  Concurrent
foreground callers are allowed; serialising them is the host's job.
"""

import threading
import time
from numbers import Real

__all__ = ["SleepGate"]


class SleepGate:
    """Gate one synchronous sleep callback against foreground use."""

    def __init__(self, idle_delay=60.0, *, clock=None):
        if isinstance(idle_delay, bool) or not isinstance(idle_delay, Real):
            raise TypeError("idle_delay must be a real number")
        idle_delay = float(idle_delay)
        if idle_delay != idle_delay or idle_delay in (float("inf"), float("-inf")):
            raise ValueError("idle_delay must be finite")
        if idle_delay < 0:
            raise ValueError("idle_delay must be >= 0")
        if clock is None:
            clock = time.monotonic
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._idle_delay = idle_delay
        self._clock = clock
        self._condition = threading.Condition(threading.Lock())
        self._closed = False
        self._paused = False
        # Active foreground callers plus foreground callers that have
        # reserved priority but are still waiting for a sleep to exit.
        self._foreground_count = 0
        self._active_event = None  # per-run Event, or None
        self._active_ident = None  # thread ident running the callback
        self._last_activity = self._clock()

    # -- read-only state -------------------------------------------------
    @property
    def idle_delay(self):
        return self._idle_delay

    @property
    def is_closed(self):
        with self._condition:
            return self._closed

    @property
    def is_paused(self):
        with self._condition:
            return self._paused

    @property
    def is_sleeping(self):
        with self._condition:
            return self._active_event is not None

    # -- sleep -----------------------------------------------------------
    def try_run(self, callback):
        """Run ``callback(should_cancel)`` once if eligible, else skip.

        Returns ``None`` when skipped (closed, paused, a sleep is
        already active -- including a re-entrant call from the active
        callback itself -- foreground use is active or waiting, or the
        idle delay has not elapsed).  Otherwise returns the callback's
        result and propagates its exceptions, always clearing the
        active-run state.  No automatic retry is performed.
        """
        if not callable(callback):
            raise TypeError("callback must be callable")
        with self._condition:
            if (
                self._closed
                or self._paused
                or self._active_event is not None
                or self._foreground_count > 0
                or self._clock() - self._last_activity < self._idle_delay
            ):
                return None
            event = threading.Event()
            self._active_event = event
            self._active_ident = threading.get_ident()
        try:
            return callback(event.is_set)
        finally:
            with self._condition:
                if self._active_event is event:
                    self._active_event = None
                    self._active_ident = None
                self._condition.notify_all()

    # -- foreground ------------------------------------------------------
    def foreground(self):
        """Return a context manager reserving foreground priority.

        Entering reserves priority before waiting, cancels an active
        sleep, and waits until that callback has actually exited.
        Exiting the last foreground caller restarts the idle delay.
        Entering from the active sleep callback raises ``RuntimeError``
        instead of deadlocking on itself.  Foreground use remains
        available after :meth:`close`; only sleep is stopped.
        """
        return _ForegroundContext(self)

    def _enter_foreground(self):
        with self._condition:
            if threading.get_ident() == self._active_ident and self._active_event is not None:
                raise RuntimeError("foreground cannot be entered from the active sleep callback")
            # Reserve priority before waiting so fresh sleeps are blocked
            # even while this caller is still waiting for a sleep to exit.
            self._foreground_count += 1
            try:
                if self._active_event is not None:
                    self._active_event.set()
                    while self._active_event is not None:
                        self._condition.wait()
            except BaseException:
                self._foreground_count -= 1
                self._condition.notify_all()
                raise

    def _exit_foreground(self):
        with self._condition:
            self._foreground_count -= 1
            if self._foreground_count == 0:
                self._last_activity = self._clock()
            self._condition.notify_all()

    # -- pause / resume / close ------------------------------------------
    def pause(self):
        """Prevent new sleeps and cancel an active sleep. Idempotent."""
        with self._condition:
            self._paused = True
            if self._active_event is not None:
                self._active_event.set()
            self._condition.notify_all()

    def resume(self):
        """Allow sleeps again and restart the idle delay. Idempotent.

        A closed gate stays closed: resume does not revive it.
        """
        with self._condition:
            if self._closed:
                return
            self._paused = False
            self._last_activity = self._clock()
            self._condition.notify_all()

    def close(self):
        """Permanently stop new sleeps and cancel an active sleep.

        Idempotent and non-blocking: it signals cancellation but does
        not wait for the callback to exit.  Waiting foreground callers
        still proceed once the callback actually exits.
        """
        with self._condition:
            self._closed = True
            if self._active_event is not None:
                self._active_event.set()
            self._condition.notify_all()


class _ForegroundContext:
    __slots__ = ("_gate",)

    def __init__(self, gate):
        self._gate = gate

    def __enter__(self):
        self._gate._enter_foreground()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._gate._exit_foreground()
        return False
