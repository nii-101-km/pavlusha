"""One explicit sleep page in the launcher's serial dialog queue."""
import multiprocessing
import threading
import time
from collections import deque
from uuid import uuid4
from types import SimpleNamespace

from pavlusha.services.sleep_proposal import SleepProposalCancelled
from pavlusha.services.sleep_session import _validate_base_url
from .auto_sleep import AutoSleep
from .dialog_sleep import run_dialog_sleep
from .dialog_store import Conflict, _check_id


def _infer(pipe, config, messages, response_format):
    # The disposable inference process never receives the database or journal.
    try:
        turn = config.build().worker_completion(
            messages, on_delta=lambda *_: None, response_format=response_format)
        if turn.finish_reason == "stop" and not turn.tool_calls and type(turn.content) is str:
            pipe.send_bytes(turn.content.encode())
    except Exception:
        # Never forward provider errors, prompts or raw model output to the UI.
        pass
    finally:
        pipe.close()


class LocalSleepModel:
    def __init__(self, config):
        _validate_base_url(config.url)
        if (config.backend == "perplexity-agent" or config.context_snapshot_dir
                or config.ninfer_snapshots):
            raise ValueError("Unsupported sleep configuration")
        self.config = config

    def worker_completion(self, messages, *, on_delta, should_cancel, response_format):
        ctx = multiprocessing.get_context("spawn")
        reader, writer = ctx.Pipe(duplex=False)
        with reader, writer:
            child = ctx.Process(target=_infer, args=(writer, self.config, messages, response_format))
            child.start()
            writer.close()
            try:
                deadline = time.monotonic() + 180
                while not should_cancel():
                    if reader.poll(.1):
                        content = reader.recv_bytes(131072).decode()
                        return SimpleNamespace(content=content, finish_reason="stop", tool_calls=None)
                    if time.monotonic() >= deadline:
                        raise TimeoutError
                raise SleepProposalCancelled("Stopped")
            finally:
                child.join(.2)
                if child.is_alive():
                    child.terminate()
                    child.join(2)
                if child.is_alive():
                    child.kill()
                    child.join()
                child.close()


class DialogSleep:
    """All control state is protected by Dialogs.lock. No automatic retries."""

    def __init__(self, dialogs, store, model):
        self.dialogs = dialogs
        self.store = store
        self.model = model
        self.active = None
        self.cancel = threading.Event()
        self.events = {}
        self.requests = set()
        self.last_page = {}
        self.auto = None
        self.automatic = False
        self.requeue = False

    def enable_auto(self, seconds):
        if self.auto is not None or self.dialogs.closed:
            raise RuntimeError("Cannot start scheduler")
        self.auto = AutoSleep(self.dialogs.lock, seconds,
                              lambda: self.active is not None or self._foreground(), self._dispatch)
        self.auto.start()

    def _foreground(self):
        meta = getattr(self.dialogs.launcher, "meta", None)
        return bool(self.dialogs.active or (meta and meta.active))

    def _dispatch(self, key):
        row = self.dialogs.store.get(key)
        if (row["state"] == "done" and not row["archived"] and not self.dialogs.closed
                and row["settings"].get("core_store_id") == self.store.store_id):
            self._start(row, uuid4().hex, automatic=True)

    def _start(self, row, request, *, automatic=False):
        key = row["id"]
        self.cancel.clear()
        self.active = (key, request)
        self.automatic = automatic
        self.requeue = automatic
        if not automatic:
            self.requests.add(self.active)
            if self.auto:
                self.auto.discard(key)
        self._record(key, "running")
        self.dialogs.pool.submit(self._execute, row)

    def activity(self):
        if self.auto:
            self.auto.activity()

    def _record(self, key, state):
        log = self.events.setdefault(key, deque(maxlen=20))
        log.appendleft(dict(state=state, at_ms=time.time_ns() // 1_000_000))

    def interrupt(self):
        if self.active is not None:
            self.cancel.set()

    def query(self, row, data):
        key = row["id"]
        if row["settings"].get("core_store_id") != self.store.store_id or row["archived"]:
            raise ValueError("Sleep unavailable")
        action = data.get("action")
        fields = {"op", "action", "id"}
        if action in ("run", "stop"):
            fields.add("request_id")
            request = _check_id(data.get("request_id"))
        if set(data) != fields or action not in ("status", "run", "stop", "pause_auto", "resume_auto"):
            raise ValueError("Invalid sleep request")
        if action in ("pause_auto", "resume_auto"):
            if not self.auto:
                raise ValueError("Automatic sleep disabled")
            if action == "pause_auto":
                self.auto.pause()
                if self.automatic:
                    self.interrupt()
            else:
                self.auto.resume()
        busy = self._foreground()
        eligible = row["state"] == "done"
        if action == "run" and (key, request) not in self.requests:
            if busy or self.active or not eligible:
                raise Conflict("Sleep unavailable")
            self._start(row, request)
        elif action == "stop" and self.active == (key, request):
            self.requeue = False
            self.interrupt()
        events = list(self.events.get(key, ()))
        own = self.active and self.active[0] == key
        if own:
            state = "stopping" if self.cancel.is_set() else "running"
        elif not eligible:
            state = "unavailable"
        elif busy or self.active:
            state = "busy"
        else:
            page = self.last_page.get(key)
            state = events[0]["state"] if page and page[0] == row["run_id"] else "ready"
        more = state in ("advanced", "published") and not self.last_page[key][1]
        auto = None
        if self.auto:
            auto = dict(paused=self.auto.paused, seconds=self.auto.seconds,
                        queued=self.auto.queued(key), active=bool(own and self.automatic))
        return dict(state=state, events=events, more=more, auto=auto,
                    request_id=self.active[1] if own else None,
                    can_run=eligible and not busy and self.active is None)

    def _execute(self, row):
        outcome, end = "error", False
        try:
            result = run_dialog_sleep(self.model, self.store, row, allow_publish=True,
                                      should_cancel=self.cancel.is_set)
            outcome, end = result.status, result.end
        except SleepProposalCancelled:
            outcome = "stopped"
        except Exception:
            pass
        finally:
            with self.dialogs.lock:
                self.last_page[row["id"]] = (row["run_id"], end)
                self._record(row["id"], outcome)
                self.active = None
                self.automatic = False
                if self.requeue and (outcome == "stopped" or
                                     (outcome in ("advanced", "published") and not end)):
                    self.auto.enqueue(row["id"])
                self.activity()
