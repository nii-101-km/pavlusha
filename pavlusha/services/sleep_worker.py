"""Single explicit-start worker for one host-supplied sleep cycle.

This module owns exactly
one worker thread, created only by :meth:`SleepWorker.start`, and
processes only explicit :meth:`SleepWorker.request` calls.  It owns
no model, session, store, data, CLI, registration, recurring timer
or self-rescheduling loop.

Lifecycle decisions
-------------------
* Construction and import start no thread.  ``start()`` may be used
  once; a second call (or a call after ``close()``) raises
  ``RuntimeError``.
* ``request()`` coalesces: at most one request is pending.  A request
  made while a cycle is running queues at most one further cycle.
  Requests made before ``start()`` are held as the single pending
  request and processed after start; requests after ``close()`` are
  rejected (``False``).
* The worker waits on a condition when idle.  When a request is
  pending it asks the existing :class:`SleepGate` via ``try_run``.
  If the gate skips (idle delay not elapsed, paused, foreground
  active/waiting, or closed), the request is *kept* pending and the
  worker waits ``poll_interval`` on the condition -- blocking, not
  busy-looping -- before asking again.  The gate therefore remains
  the sole authority for idle/pause/foreground timing, including
  idle restart on foreground exit and on ``resume()``.
* The host callback runs inside ``gate.try_run`` and therefore
  outside both the gate lock and this worker's lock.  It is invoked
  at most once per request (one page).  Exceptions are not retried
  and are surfaced only as the generic ``"error"`` outcome; no raw
  exception text or type is stored or exposed.
* ``close()`` is idempotent in signalling but not in joining: it
  sets the closed flag, drops any pending request, wakes waits,
  calls ``gate.close()`` (cancelling an active cycle), and joins
  the worker for at most ``timeout`` seconds.  If the worker is
  still alive it raises ``TimeoutError`` and a later ``close()``
  (or ``join()``) retries the join.  Called from the worker thread
  itself it signals only and never joins itself, avoiding deadlock.
"""

import threading
from numbers import Real

from .sleep_gate import SleepGate
from .sleep_proposal import SleepProposalCancelled

__all__ = ["SleepWorker"]

# Bounded, generic status words only -- never exception details.
_STATUS_NOT_STARTED = "not_started"
_STATUS_IDLE = "idle"
_STATUS_PENDING = "pending"
_STATUS_RUNNING = "running"
_STATUS_CLOSED = "closed"

_OUTCOME_NONE = "none"
_OUTCOME_COMPLETED = "completed"
_OUTCOME_ERROR = "error"


def _validate_timeout(value, name):
    if isinstance(value, bool) or not isinstance(value, Real):
        raise TypeError(f"{name} must be a real number")
    value = float(value)
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError(f"{name} must be finite")
    if value > threading.TIMEOUT_MAX:
        raise ValueError(f"{name} exceeds the platform timeout")
    if value < 0:
        raise ValueError(f"{name} must be >= 0")
    return value


class SleepWorker:
    """Run one host-supplied ``cycle(should_cancel)`` per request."""

    def __init__(self, gate, cycle, *, poll_interval=0.05, join_timeout=5.0):
        if not isinstance(gate, SleepGate):
            raise TypeError("expected a SleepGate")
        if not callable(cycle):
            raise TypeError("cycle must be callable")
        poll_interval = _validate_timeout(poll_interval, "poll_interval")
        if poll_interval <= 0:
            raise ValueError("poll_interval must be > 0")
        self._gate = gate
        self._cycle = cycle
        self._poll_interval = poll_interval
        self._join_timeout = _validate_timeout(join_timeout, "join_timeout")
        self._condition = threading.Condition(threading.Lock())
        self._thread = None
        self._started = False
        self._closed = False
        self._pending = False
        self._request_seq = 0
        self._status = _STATUS_NOT_STARTED
        self._last_outcome = _OUTCOME_NONE

    # -- read-only state -------------------------------------------------
    @property
    def status(self):
        """One of: not_started, idle, pending, running, completed, cancelled, error, closed."""
        with self._condition:
            return self._status

    @property
    def last_outcome(self):
        """Generic last cycle outcome: none, completed, cancelled, or error."""
        with self._condition:
            return self._last_outcome

    @property
    def is_started(self):
        with self._condition:
            return self._started

    @property
    def is_closed(self):
        with self._condition:
            return self._closed

    @property
    def is_running(self):
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def pending(self):
        with self._condition:
            return self._pending

    # -- lifecycle -------------------------------------------------------
    def start(self):
        """Start the single worker thread.  May be called only once."""
        with self._condition:
            if self._closed:
                raise RuntimeError("worker is closed")
            if self._started:
                raise RuntimeError("worker already started")
            thread = threading.Thread(
                target=self._run, name="sleep-worker", daemon=True)
            # Keep close() from joining a thread before start succeeds.
            thread.start()
            self._thread = thread
            self._started = True
            self._status = _STATUS_PENDING if self._pending else _STATUS_IDLE

    def request(self):
        """Queue one cycle, coalescing with any pending request.

        Returns ``True`` if accepted (including when coalesced into
        an already-pending request) and ``False`` after ``close()``.
        """
        with self._condition:
            if self._closed:
                return False
            self._pending = True
            self._request_seq += 1
            if self._started and self._status != _STATUS_RUNNING:
                self._status = _STATUS_PENDING
            self._condition.notify_all()
            return True

    def close(self, timeout=None):
        """Signal cancellation, prevent future requests, join bounded.

        Idempotent in signalling; joining is retried on each call.
        Raises ``TimeoutError`` if the worker is still alive after
        ``timeout`` seconds (default: the ``join_timeout`` given at
        construction).  When called from the worker thread itself,
        signals only and returns without joining.
        """
        if timeout is None:
            timeout = self._join_timeout
        else:
            timeout = _validate_timeout(timeout, "timeout")
        with self._condition:
            self._closed = True
            self._pending = False
            self._status = _STATUS_CLOSED
            self._condition.notify_all()
        # Gate close cancels an active cycle and blocks new ones.
        # It is non-blocking and safe to call repeatedly.
        self._gate.close()
        return self.join(timeout=timeout)

    def join(self, timeout=None):
        """Join the worker thread for at most ``timeout`` seconds.

        Returns ``True`` if the thread has finished (or was never
        started), ``False`` if called from the worker thread itself.
        Raises ``TimeoutError`` if still alive after the bound.
        """
        if timeout is None:
            timeout = self._join_timeout
        else:
            timeout = _validate_timeout(timeout, "timeout")
        with self._condition:
            thread = self._thread
        if thread is None:
            return True  # never started (or start() not yet launched it)
        if threading.current_thread() is thread:
            return False  # never join ourselves
        thread.join(timeout)
        if thread.is_alive():
            raise TimeoutError("sleep worker did not stop within timeout")
        return True

    # -- worker loop -----------------------------------------------------
    def _run(self):
        while True:
            with self._condition:
                while not self._closed and not self._pending:
                    self._condition.wait()
                if self._closed:
                    self._status = _STATUS_CLOSED
                    return
                seq = self._request_seq
            ran = False

            def _invoke(should_cancel):
                nonlocal ran, seq
                with self._condition:
                    if self._closed:
                        return
                    ran = True
                    seq = self._request_seq
                    self._status = _STATUS_RUNNING
                return self._cycle(should_cancel)

            try:
                self._gate.try_run(_invoke)
                outcome = _OUTCOME_COMPLETED if ran else None
            except SleepProposalCancelled:
                outcome = "cancelled"
            except Exception:
                outcome = _OUTCOME_ERROR

            with self._condition:
                if self._closed:
                    return
                if outcome is None:
                    if self._gate.is_closed:
                        self._closed = True
                        self._pending = False
                        self._status = _STATUS_CLOSED
                        return
                    self._condition.wait(timeout=self._poll_interval)
                    continue
                self._pending = self._request_seq != seq
                self._last_outcome = outcome
                self._status = _STATUS_PENDING if self._pending else outcome
                self._condition.notify_all()
