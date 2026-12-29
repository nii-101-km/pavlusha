"""Private opt-in trusted-host wrapper for one dedicated local agent.

``SleepSession`` is constructed only by a trusted host that has already
assembled a dedicated local agent.  It derives the managed memory
store, individual scope, session and model solely from that agent;
callers never supply a scope, store or endpoint.  Construction
validates the explicit publish grant and the local model endpoint
before creating the gate/worker and starts no thread.  Ownership of
the agent transfers to this wrapper only after :meth:`start`
succeeds.  Foreground chat runs under :class:`SleepGate` and queues
at most one :class:`SleepWorker` request after a successful chat.
The worker invokes :func:`run_sleep_once` for exactly one page per
request: no loops, scheduling or automatic retries.
"""

import threading
from collections.abc import Mapping
from time import monotonic
from .memory_store import MemoryStore
from numbers import Real
from urllib.parse import urlsplit

from .sleep_cycle import run_sleep_once
from .sleep_gate import SleepGate
from .sleep_worker import SleepWorker

__all__ = ["SleepSession"]

_MAX_SCOPE_LENGTH = 128
_ALLOWED_PATHS = ("", "/", "/v1")


def _validate_number(value, name, *, minimum):
    if isinstance(value, bool) or not isinstance(value, Real):
        raise TypeError(f"{name} must be a real number")
    value = float(value)
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError(f"{name} must be finite")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _validate_scope(value):
    if type(value) is not str:
        raise TypeError("individual_scope must be a string")
    if value != value.strip() or not value.strip():
        raise ValueError("individual_scope must be a nonempty string")
    if len(value) > _MAX_SCOPE_LENGTH:
        raise ValueError("individual_scope is too long")
    if not all(char.isprintable() for char in value):
        raise ValueError("individual_scope must be printable")
    if value.casefold() in {"global", "meta"}:
        raise ValueError("individual_scope must not be global or meta")
    return value


def _validate_base_url(value):
    """Require a direct plain-HTTP literal-loopback URL, no lookup."""
    if type(value) is not str or not value:
        raise TypeError("model base_url must be a nonempty string")
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise ValueError("model base_url must not contain whitespace or control characters")
    if "\\" in value or "?" in value or "#" in value:
        raise ValueError("model base_url must not contain backslash, query or fragment")
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise ValueError("model base_url is invalid") from None
    if parsed.scheme != "http":
        raise ValueError("model base_url must use plain http")
    if parsed.query or parsed.fragment:
        raise ValueError("model base_url must not contain query or fragment")
    if parsed.path not in _ALLOWED_PATHS:
        raise ValueError("model base_url path must be empty, / or /v1")
    netloc = parsed.netloc
    if not netloc or "@" in netloc:
        raise ValueError("model base_url must not contain credentials")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("model base_url must not contain credentials")
    # Literal host plus explicit numeric port only; no DNS, no aliases.
    if netloc.startswith("[::1]:"):
        port_text = netloc[len("[::1]:"):]
    elif netloc.startswith("127.0.0.1:"):
        port_text = netloc[len("127.0.0.1:"):]
    else:
        raise ValueError("model base_url must be a literal loopback host with an explicit port")
    if not port_text.isdigit():
        raise ValueError("model base_url port must be numeric")
    try:
        port = int(port_text)
    except ValueError:
        raise ValueError("model base_url port is invalid") from None
    if not 1 <= port <= 65535:
        raise ValueError("model base_url port is out of range")
    # Cross-check the parsed view agrees (rejects e.g. 127.0.0.1:080x).
    try:
        if parsed.hostname not in ("127.0.0.1", "::1") or parsed.port != port:
            raise ValueError("model base_url host/port mismatch")
    except ValueError:
        raise ValueError("model base_url host/port is invalid") from None
    return value


class SleepSession:
    """Explicit-start sleep wrapper around one dedicated local agent."""

    def __init__(self, agent, *, allow_publish=False, core_limit, idle_delay=60, join_timeout=5,
                 allow_note_write=False, allow_refutation=False):
        # Grant and numeric limits first, before any worker/gate exists.
        if allow_publish is not True:
            raise ValueError("allow_publish must be True")
        if type(allow_note_write) is not bool or type(allow_refutation) is not bool:
            raise ValueError("Note grants must be boolean")
        if allow_refutation and not allow_note_write:
            raise ValueError("Refutation requires note writing")
        self._allow_note_write = allow_note_write
        self._allow_refutation = allow_refutation
        if isinstance(core_limit, bool) or type(core_limit) is not int:
            raise TypeError("core_limit must be an int")
        if core_limit <= 0:
            raise ValueError("core_limit must be > 0")
        idle_delay = _validate_number(idle_delay, "idle_delay", minimum=0)
        join_timeout = _validate_number(join_timeout, "join_timeout", minimum=0)
        if agent is None:
            raise TypeError("agent is required")
        modules = getattr(agent, "modules", None)
        if not isinstance(modules, Mapping):
            raise TypeError("agent.modules must be a mapping")
        memory_database = modules.get("memory_database")
        if memory_database is None:
            raise ValueError("agent has no memory_database module")
        store = getattr(memory_database, "store", None)
        feature = getattr(memory_database, "feature", None)
        config = getattr(feature, "config", None) if feature is not None else None
        scope = getattr(config, "individual_scope", None) if config is not None else None
        scope = _validate_scope(scope)
        if not isinstance(store, MemoryStore):
            raise ValueError("Managed memory store required")
        store.ensure_open()
        session = getattr(agent, "session", None)
        if session is None or not callable(getattr(session, "read_history", None)):
            raise TypeError("agent.session must provide read_history")
        model = modules.get("model")
        if model is None or not callable(getattr(model, "worker_completion", None)):
            raise TypeError("agent.modules['model'] must provide worker_completion")
        self._endpoint = _validate_base_url(getattr(model, "base_url", None))
        self._agent = agent
        self._store = store
        self._scope = scope
        self._session = session
        self._model = model
        self._core_limit = core_limit
        self._join_timeout = join_timeout
        self._condition = threading.Condition(threading.Lock())
        self._started = False
        self._closing = False
        self._closed = False
        self._owns_agent = False
        self._finalizer = None
        self._chat_ident = None
        self._gate = SleepGate(idle_delay=idle_delay)
        self._worker = SleepWorker(self._gate, self._cycle, join_timeout=join_timeout)

    # -- state -----------------------------------------------------------
    @property
    def is_started(self):
        with self._condition:
            return self._started

    @property
    def is_closed(self):
        with self._condition:
            return self._closed

    @property
    def is_closing(self):
        with self._condition:
            return self._closing

    @property
    def owns_agent(self):
        with self._condition:
            return self._owns_agent

    @property
    def status(self):
        with self._condition:
            closing, closed, started = self._closing, self._closed, self._started
        return {
            "started": started,
            "closing": closing,
            "closed": closed,
            "worker": self._worker.status,
            "last_outcome": self._worker.last_outcome,
            "pending": self._worker.pending,
            "paused": self._gate.is_paused,
            "sleeping": self._gate.is_sleeping,
        }

    @property
    def last_outcome(self):
        return self._worker.last_outcome

    # -- lifecycle -------------------------------------------------------
    def start(self):
        with self._condition:
            if self._closed or self._closing:
                raise RuntimeError("sleep session is closed")
            if self._started:
                raise RuntimeError("sleep session already started")
            self._check_endpoint()
            self._store.ensure_open()
            self._worker.start()
            self._started = True
            self._owns_agent = True
        return self

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def _check_endpoint(self):
        if _validate_base_url(self._model.base_url) != self._endpoint:
            raise ValueError("Local model endpoint changed")

    def _cycle(self, should_cancel):
        self._check_endpoint()
        return run_sleep_once(
            self._model, self._store, self._scope, self._session,
            core_limit=self._core_limit, allow_publish=True,
            allow_note_write=self._allow_note_write, allow_refutation=self._allow_refutation,
            should_cancel=should_cancel)

    def chat(self, text, *, on_event=None, should_cancel=None):
        if type(text) is not str:
            raise TypeError("text must be a string")
        if on_event is not None and not callable(on_event):
            raise TypeError("on_event must be callable or None")
        if should_cancel is not None and not callable(should_cancel):
            raise TypeError("should_cancel must be callable or None")
        ident = threading.get_ident()
        with self._condition:
            if self._closed or self._closing:
                raise RuntimeError("sleep session is closed")
            if not self._started or self._chat_ident is not None:
                raise RuntimeError("Sleep session not started or chat already active")
            self._chat_ident = ident
        try:
            with self._gate.foreground():
                self._check_endpoint()
                result = self._agent.chat(text, on_event=on_event, should_cancel=should_cancel)
                # Only a successful chat queues exactly one request.
                with self._condition:
                    closing = self._closing
                if not closing:
                    self._worker.request()
            return result
        finally:
            with self._condition:
                self._chat_ident = None
                self._condition.notify_all()

    def request(self):
        with self._condition:
            if not self._started or self._closed or self._closing:
                return False
        return self._worker.request()

    def pause(self):
        with self._condition:
            if self._closed:
                raise RuntimeError("sleep session is closed")
        self._gate.pause()

    def resume(self):
        with self._condition:
            if self._closed:
                raise RuntimeError("sleep session is closed")
        self._gate.resume()

    def close(self, timeout=None):
        """Stop the worker before closing the agent; retry join on timeout.

        Returns True when fully closed, False when deferred because
        called from a chat or worker callback.  Raises TimeoutError
        when the worker does not stop in time; the agent is then left
        alive and a later close() retries the join.
        """
        if timeout is None:
            timeout = self._join_timeout
        else:
            timeout = _validate_number(timeout, "timeout", minimum=0)
        if timeout > threading.TIMEOUT_MAX:
            raise ValueError("Timeout exceeds platform limit")
        deadline = monotonic() + timeout
        ident = threading.get_ident()
        with self._condition:
            if self._closed:
                return True
            if self._finalizer == ident:
                return False
            self._closing = True
        # Signal before waiting for a chat: it may itself be waiting for
        # the worker to release the foreground gate.
        if not self._worker.close(timeout=timeout):
            return False
        with self._condition:
            if self._chat_ident == ident:
                return False
            if not self._condition.wait_for(
                lambda: self._chat_ident is None and self._finalizer is None,
                timeout=max(0, deadline - monotonic()),
            ):
                raise TimeoutError("Sleep session still in use")
            if self._closed:
                return True
            self._finalizer = ident
        try:
            if self._owns_agent:
                self._agent.close()
        except BaseException:
            with self._condition:
                self._finalizer = None
                self._condition.notify_all()
            raise
        with self._condition:
            self._closed = True
            self._closing = False
            self._owns_agent = False
            self._finalizer = None
            self._condition.notify_all()
        return True
