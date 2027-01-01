"""Authenticated launcher commands. One worker process owns each active turn."""
import hashlib
import inspect
import json
import logging
import multiprocessing
import os
import threading
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pavcore import Cancelled
from pavcore.types import OutputLimitReached, StepLimitReached
from pavcore.model_backend import WorkerStreamInterrupted

from .permission_view import preview_snapshot
from .attachment_view import preview_attachment
from .dialog_store import Conflict, DialogStore
from .task_panel import TaskPanelCollector, TaskPanelStore, unavailable_snapshot
from .dialog_live import LiveOutput, PauseController, PauseSignals, MAX_CLARIFICATION


def _log_pending(reason):
    # Stable internal code only: never exception text, types, input, paths,
    # identifiers or message contents.
    logging.warning("dialog pending reason=%s", reason)


def _cancel_result(journal, session, cancel_event):
    """Only acknowledge cooperative cancellation at a durable safe boundary."""
    if not cancel_event.is_set() or not journal.confirmed_boundary(
        session.session_id, session.committed_turn_id
    ):
        return "pending", ""
    if journal.finished:
        return "done", journal.finished
    if journal.question:
        return "question", journal.question
    return "stopped", ""


def _worker(*args):
    from pavlusha.services.signals import termination_signals
    with termination_signals():
        _turn(*args)


def _turn(channel, profile, work, directory, original, message, resume, cancel_event, signals, run_id, core_binding=None, research_binding=None):
    from pavlusha.assembly_config import load_assembly
    from pavlusha.services.signals import PauseExit

    def emit(kind, value):
        channel.send_bytes(json.dumps([kind, value]).encode())

    output = LiveOutput(lambda text: emit("preview", text))
    controller = PauseController(signals, cancel_event, lambda: emit("paused", ""))
    collector = TaskPanelCollector(run_id)

    def publish_panel(reason=None):
        try:
            snapshot = collector.snapshot(agent)
            if reason:
                snapshot["pending_reason"] = reason
            emit("task_panel", snapshot)
        except Exception:
            logging.warning("Task panel snapshot unavailable")

    def on_event(kind, data):
        if collector.handle(kind, data, agent):
            publish_panel()
        return output(kind, data)

    state, text = "error", ""
    try:
        model, options, plan, key, _ = load_assembly(profile, work)
        options["request_trace"] = False
        with ExitStack() as stack:
            if research_binding is not None:
                from .research_binding import bind
                bind(stack, research_binding, model, plan, options, work, profile)
            if core_binding is not None:
                from .dialog_cores import bind_worker
                plan = bind_worker(stack, core_binding, model, plan, work, directory, options)
            state = "pending"
            agent = stack.enter_context(plan.assemble(
                model, work, directory, original, resume=resume,
                api_key=os.getenv(key, ""), api_key_env=key, **options))
            if core_binding and "memory_settings" in plan.options:
                if agent.modules["memory_database"].store.store_id != core_binding[1]:
                    raise ValueError("Memory store changed")
            publish_panel()
            journal = agent.modules["journal"]
            if resume and not journal.question:
                raise ValueError("No outstanding question")
            if cancel_event.is_set() and not resume:
                # The first chat has not even entered the kernel yet.
                state = "stopped"
            else:
                try:
                    agent.session.pause_controller = controller
                    agent.chat(message, on_event=on_event, should_cancel=cancel_event.is_set)
                except OutputLimitReached:
                    publish_panel("output_limit")
                    _log_pending("output_limit_unresolved")
                except StepLimitReached:
                    # Session may already have durably committed the final result
                    # before the limit module sees the same event. Never replay it.
                    session = agent.session
                    if (session.committed_turn_id > session.request_start
                            and journal.confirmed_boundary(session.session_id, session.committed_turn_id)):
                        if journal.finished:
                            state, text = "done", journal.finished
                        elif journal.question:
                            state, text = "question", journal.question
                    if state == "pending":
                        publish_panel("step_limit")
                        _log_pending("step_limit_unresolved")
                except (Cancelled, WorkerStreamInterrupted, PauseExit) as exc:
                    state, text = _cancel_result(journal, agent.session, cancel_event)
                    if state == "pending":
                        if isinstance(exc, WorkerStreamInterrupted):
                            _log_pending("stream_interrupted_unresolved")
                        elif isinstance(exc, PauseExit):
                            _log_pending("pause_unresolved")
                        else:
                            _log_pending("cancel_unresolved")
                else:
                    if journal.question:
                        state, text = "question", journal.question
                    elif journal.finished:
                        state, text = "done", journal.finished
                    else:
                        _log_pending("missing_terminal_response")
    except Exception:
        if state != "error":
            state, text = "pending", ""
            _log_pending("worker_exception_pending")
    channel.send_bytes(json.dumps([state, text], ensure_ascii=False).encode())
    channel.close()


def run_agent(profile, work, directory, original, message, resume, *, closing, cancel_event, control, core_binding=None, research_binding=None):
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    with reader, writer:
        child = ctx.Process(target=_worker, args=(writer, profile, work, directory, original, message, resume, cancel_event, control.signals, control.run, core_binding, research_binding))
        child.start()
        writer.close()
        try:
            while True:
                if closing.is_set():
                    child.terminate()
                    _log_pending("parent_closing")
                    return "pending", ""
                if not reader.poll(0.1):
                    continue
                try:
                    result = json.loads(reader.recv_bytes())
                except EOFError:
                    result = None
                    break
                if result[0] == "preview":
                    control.update(result[1])
                elif result[0] == "paused":
                    control.mark_paused()
                elif result[0] == "task_panel":
                    control.task_panel(result[1])
                else:
                    break
        finally:
            child.join()
            code = child.exitcode
            child.close()
        if code != 0:
            _log_pending("worker_exit_nonzero")
            return "pending", ""
        if isinstance(result, list) and len(result) == 2 and result[0] in ("done", "question", "pending", "error", "stopped") and isinstance(result[1], str):
            return result
        _log_pending("missing_terminal_response")
        return "pending", ""


class _RunControl:
    def __init__(self, service, key, run, cancel_event):
        self.service, self.key, self.run = service, key, run
        self.signals = PauseSignals(multiprocessing.get_context("spawn"))
        self.controller = PauseController(self.signals, cancel_event, self.mark_paused)
        self.live_callback = LiveOutput(self.update, interval=0)
        self.epoch = self.seq = 0
        self.preview = ""

    def update(self, text):
        with self.service.lock:
            if self.service.active.get(self.key) != "running":
                text = ""
            if text != self.preview:
                self.preview = text
                self.seq += 1

    def task_panel(self, value):
        # Only the parent owns the run-to-file mapping.
        if not self.service._task_panel_store.save(self.run, value):
            logging.warning("Task panel snapshot could not be saved")

    def mark_paused(self):
        with self.service.lock:
            if (self.service._active_run.get(self.key) == self.run
                    and self.service.active.get(self.key) == "pausing"):
                self.service.active[self.key] = "paused"
                self.update("")


class Dialogs:
    def __init__(self, launcher, runner=run_agent):
        self.launcher = launcher
        self.sleep = None
        self.store = DialogStore(launcher.data_dir / "dialogs")
        self._task_panel_store = TaskPanelStore(launcher.data_dir / "task_panel")
        self.closing = threading.Event()
        self._default_runner = runner is run_agent
        if self._default_runner:
            from functools import partial
            runner = partial(run_agent, closing=self.closing)
        self.runner = runner
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dialog")
        self.lock = threading.RLock()
        self.active = {}
        self._active_run = {}
        self._cancel_events = {}
        self._controls = {}
        self.closed = False

    def close(self):
        with self.lock:
            self.closed = True
            self.closing.set()
            if self.sleep:
                if self.sleep.auto:
                    self.sleep.auto.close()
                self.sleep.interrupt()
            for event in self._cancel_events.values():
                event.set()
        if self.sleep and self.sleep.auto:
            self.sleep.auto.join()
        self.pool.shutdown(wait=True)
        self.store.close()

    def _settings(self, data, *, create=False):
        values = self.launcher.validate(data, require_task=False)
        values.pop("task")
        work = Path(values["workdir"])
        root = self.launcher.data_dir
        if not work.is_dir() or root.is_relative_to(work) or work.is_relative_to(root):
            raise ValueError("Invalid working directory")
        profile = Path(values["config"]).read_bytes()
        values["digest"] = hashlib.sha256(profile).hexdigest()
        if "research" in data:
            from .research_binding import grant
            values["research"] = grant(self.launcher, data["research"], json.loads(profile),
                                       values["modules"], create)
        cores = getattr(self.launcher, "dialog_cores", None)
        if (create and cores is not None) or "core_store_id" in data:
            if cores is None or (not create and data["core_store_id"] != cores.store_id):
                raise ValueError("Original memory store unavailable")
            cores.validate_profile(json.loads(profile), values, self.launcher.sessions)
            values["core_store_id"] = cores.store_id
        return values

    def _status(self, row):
        if row["state"] == "running":
            row["state"] = self.active.get(row["id"], "pending")
        return row

    def _stop(self, data):
        if set(data) - {"epoch"} != {"op", "id", "run_id", "expected_state"}:
            raise ValueError("Invalid dialog request")
        if type(data.get("epoch", 0)) is not int:
            raise ValueError("Invalid dialog request")
        key, run_id, expected = data["id"], data["run_id"], data["expected_state"]
        if type(key) is not str or len(key) != 32 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError("invalid id")
        if type(run_id) is not str or len(run_id) != 32 or any(c not in "0123456789abcdef" for c in run_id):
            raise ValueError("invalid run_id")
        if type(expected) is not str or expected not in ("queued", "running", "pausing", "paused"):
            raise ValueError("invalid expected_state")
        row = self.store.get(key)  # raises for unknown id
        if row["run_id"] != run_id:
            raise ValueError("run does not match dialog")
        current = None
        ctrl = self._controls.get(run_id)
        if ctrl and ctrl.epoch != data.get("epoch", 0):
            raise ValueError("Stale stop request")
        if self._active_run.get(key) == run_id:
            current = self.active.get(key)
        elif row["state"] in ("cancelled", "stopped"):
            current = row["state"]
        # Idempotent repeats
        if current == "stopping":
            if expected in ("running", "pausing", "paused"):
                return {"state": "stopping"}
            raise ValueError("stale stop")
        if current == "cancelled":
            if expected == "queued":
                return {"state": "cancelled"}
            raise ValueError("stale stop")
        if current == "stopped":
            if expected in ("running", "pausing", "paused"):
                return {"state": "stopped"}
            raise ValueError("stale stop")
        if current == "queued":
            if expected != "queued":
                raise ValueError("stale stop")
            self.store.finish(key, run_id, "", "cancelled")
            self.active.pop(key, None)
            self._active_run.pop(key, None)
            self._cancel_events.pop(run_id, None)
            if self.sleep:
                self.sleep.activity()
            return {"state": "cancelled"}
        if current in ("running", "pausing", "paused"):
            if expected != current:
                raise ValueError("stale stop")
            self.active[key] = "stopping"
            self._controls[run_id].update("")
            self._cancel_events[run_id].set()
            return {"state": "stopping"}
        raise ValueError("stale stop")

    def _live(self, data):
        if set(data) != {"op", "id", "run_id"}:
            raise ValueError("Invalid live request")
        key, run = data["id"], data["run_id"]
        if type(key) is not str or type(run) is not str:
            raise ValueError("Invalid identifiers")
        if self._active_run.get(key) == run and run in self._controls:
            ctrl = self._controls[run]
            return dict(run_id=run, state=self.active[key], epoch=ctrl.epoch,
                        seq=ctrl.seq, preview=ctrl.preview)
        row = self._status(self.store.get(key))
        return dict(run_id=row["run_id"], state=row["state"], epoch=0, seq=0, preview="")

    def _change_pause(self, data):
        resume = data["op"] == "resume"
        keys = {"op", "id", "run_id", "epoch"}
        if resume:
            keys.add("text")
        if set(data) != keys:
            raise ValueError("Invalid pause request")
        key, run, epoch = data["id"], data["run_id"], data["epoch"]
        if type(key) is not str or type(run) is not str or type(epoch) is not int:
            raise ValueError("Invalid pause identifiers")
        ctrl = self._controls.get(run)
        expected = "paused" if resume else "running"
        if (ctrl is None or self._active_run.get(key) != run or self.active.get(key) != expected
                or epoch != ctrl.epoch):
            raise ValueError("Stale pause request")
        if resume:
            text = data["text"]
            if type(text) is not str or len(text) > MAX_CLARIFICATION:
                raise ValueError("Invalid clarification")
            encoded = text.encode()
            if text.strip():
                self.store.add_clarification(key, run, text)
            ctrl.signals.resume(encoded)
            self.active[key] = "running"
        else:
            ctrl.epoch += 1
            self.active[key] = "pausing"
            ctrl.update("")
            ctrl.signals.requested.set()
        return dict(state=self.active[key], epoch=ctrl.epoch)

    def _task(self, data):
        preview = data["op"] == "attachment"
        fields = {"op", "id", "run_id"}
        if preview:
            fields.add("attachment_id")
        if set(data) != fields:
            raise ValueError("Invalid task request")
        key, run_id = data["id"], data["run_id"]
        for v in (key, run_id):
            if type(v) is not str or len(v) != 32 or any(c not in "0123456789abcdef" for c in v):
                raise ValueError("invalid id")
        row = self.store.get(key)
        if row["run_id"] != run_id:
            raise ValueError("run does not match dialog")
        loaded = self._task_panel_store.load(run_id)
        snapshot = loaded or unavailable_snapshot(run_id)
        outputs = snapshot.pop("outputs", [])
        if preview:
            for item in outputs:
                if item["id"] == data["attachment_id"]:
                    return Path(row["settings"]["workdir"]), item
            raise ValueError("Attachment unavailable")
        if outputs:
            snapshot["files"] = [dict(id=o["id"], name=o["path"]) for o in outputs]
        return snapshot

    def query(self, data):
        if not isinstance(data, dict):
            raise ValueError("Invalid dialog request")
        if data.get("op") == "permissions" and set(data) == {"op", "id"}:
            with self.lock:
                if self.closed:
                    raise ValueError("Closed")
                settings = self.store.get(data["id"])["settings"]
            view = preview_snapshot(settings["config"], settings["modules"], settings["digest"])
            if "research" in settings and view["available"]:
                from pavlusha.modules.research import Research
                if self._settings(settings) != settings:
                    raise ValueError("Research grant unavailable")
                profile = json.loads(Path(settings["config"]).read_bytes())
                allowed = profile.get("tool_allowlist")
                module = Research(None, write=settings["research"]["write"])
                for tool in module.tools:
                    enabled = allowed is None or tool.name in allowed
                    view["tools"].append(dict(name=tool.name, advertised=enabled, available_now=enabled))
            return view
        if data.get("op") == "attachment":
            with self.lock:
                if self.closed:
                    raise ValueError("Closed")
                root, item = self._task(data)
            preview = preview_attachment(root, item["path"], revision=item["revision"])
            if preview is None:
                raise ValueError("Attachment unavailable")
            with self.lock:
                if self.closed or self._task(data) != (root, item):
                    raise ValueError("Attachment unavailable")
            return preview
        with self.lock:
            if self.closed:
                raise ValueError("Closed")
            op = data.get("op")
            keys = set(data) - {"op"}
            if op == "list" and keys <= {"archived"}:
                rows = self.store.list_dialogs(archived=data.get("archived", False))
                return {"items": [self._status(r) for r in rows]}
            if op == "create" and keys - {"research"} == {"title","config","modules","task","workdir","request_id"}:
                row = self.store.create(data["title"], self._settings(data, create=True), data["request_id"], draft=data["task"])
                return {"id": row["id"]}
            if op == "sleep" and self.sleep:
                return self.sleep.query(self.store.get(data.get("id")), data)
            if op in ("cores", "save_core", "notes"):
                if self.launcher.dialog_cores is None:
                    raise ValueError("Dialog cores disabled")
                return self.launcher.dialog_cores.query(self.store.get(data.get("id")), data)
            if op in ("pause", "resume"):
                return self._change_pause(data)
            if op == "live":
                return self._live(data)
            if op == "task":
                return self._task(data)
            if op == "stop":
                return self._stop(data)
            key = data.get("id")
            if op == "rename" and keys == {"id", "title", "expected"}:
                row = self.store.rename(key, data["title"], data["expected"])
                return {"id": key, "meta_version": row["meta_version"]}
            if op == "archive" and keys == {"id", "archived", "expected"}:
                if self.sleep and self.sleep.active and self.sleep.active[0] == key:
                    raise Conflict("Stop sleep before archiving")
                row = self.store.set_archived(key, data["archived"], data["expected"])
                if row["archived"] and self.sleep and self.sleep.auto:
                    self.sleep.auto.discard(key)
                return {"id": key, "meta_version": row["meta_version"]}
            if op == "get" and keys == {"id"}:
                row = self._status(self.store.get(key))
                row["settings"].pop("digest")
                if row["state"] == "pending":
                    panel = self._task_panel_store.load(row["run_id"])
                    if panel and "pending_reason" in panel:
                        row["pending_reason"] = panel["pending_reason"]
                if "research" in row["settings"]:
                    grant = row["settings"]["research"]
                    journal = self.launcher.research
                    available = (grant.pop("store") == getattr(journal, "store_id", None)
                                 and (not grant["write"] or self.launcher.research_agent_write))
                    row["research_access"] = "enabled" if available else "unavailable"
                if "core_store_id" in row["settings"]:
                    bound = row["settings"].pop("core_store_id")
                    cores = getattr(self.launcher, "dialog_cores", None)
                    available = cores is not None and cores.store_id == bound
                    row["core_access"] = "enabled" if available else "unavailable"
                    if available and self.sleep and not row["archived"]:
                        row["sleep_access"] = "enabled"
                    row["notes_access"] = "enabled" if available and cores.notes_enabled else "unavailable"
                ctrl = self._controls.get(row["run_id"])
                row["epoch"] = ctrl.epoch if ctrl else 0
                row["can_send"] = (row.get("core_access") != "unavailable" and not row["archived"]
                                   and row.get("research_access") != "unavailable"
                                   and row["state"] in ("idle", "done", "question", "cancelled", "stopped"))
                return row
            if op == "draft" and keys == {"id","expected","text"}:
                return {"draft_version": self.store.save_draft(key, data["text"], data["expected"])}
            if op == "send" and keys == {"id","expected","request_id"}:
                settings = self.store.get(key)["settings"]
                if self._settings(settings) != settings:
                    raise ValueError("Profile changed")
                run, started = self.store.begin(key, data["request_id"], data["expected"])
                if started:
                    if self.sleep:
                        self.sleep.interrupt()
                    self.active[key] = "queued"
                    self._active_run[key] = run
                    self.pool.submit(self._execute, key, run, settings)
                return {"run_id": run, "started": started}
            raise ValueError("Invalid dialog request")

    def _execute(self, key, run, settings):
        with self.lock:
            if self._active_run.get(key) != run or self.active.get(key) != "queued":
                return
            if self.closed:
                self.store.finish(key, run, "", "error")
                self.active.pop(key, None)
                self._active_run.pop(key, None)
                if self.sleep:
                    self.sleep.activity()
                return
            try:
                cancel_event = (multiprocessing.get_context("spawn").Event()
                                if self._default_runner else threading.Event())
                ctrl = _RunControl(self, key, run, cancel_event)
            except (OSError, RuntimeError):
                self.store.finish(key, run, "", "error")
                self.active.pop(key, None)
                self._active_run.pop(key, None)
                if self.sleep:
                    self.sleep.activity()
                return
            self.active[key] = "running"
            self._cancel_events[run] = cancel_event
            self._controls[run] = ctrl
        state, text = "error", ""
        try:
            session, original, message = self.store.session(key, run)
            if self._settings(settings) != settings:
                raise ValueError("Profile changed")
            profile = self.launcher.prepare_config(settings, self.launcher.sessions / run)
            state = "pending"
            if self._default_runner:
                options = dict(cancel_event=cancel_event, control=ctrl)
            else:
                options = dict(cancel_event=cancel_event, pause_controller=ctrl.controller,
                               live_callback=ctrl.live_callback)
                params = inspect.signature(self.runner).parameters
                if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    options = {k: v for k, v in options.items() if k in params}
            if "core_store_id" in settings:
                options["core_binding"] = (self.launcher.dialog_cores.directory, settings["core_store_id"], key)
            if "research" in settings:
                options["research_binding"] = (self.launcher.research.directory, settings["research"])
            state, text = self.runner(profile, Path(settings["workdir"]),
                                      self.launcher.sessions / session, original, message,
                                      run != session, **options)
            if (state not in ("done", "question", "pending", "error", "stopped")
                    or not isinstance(text, str) or len(text) > 100000):
                state, text = "pending", ""
                _log_pending("invalid_runner_result")
        except Exception:
            if state == "pending":
                _log_pending("runner_exception")
            else:
                logging.warning("dialog error reason=runner_exception")
        with self.lock:
            if state == "stopped" and not cancel_event.is_set():
                state, text = "pending", ""
                _log_pending("stopped_without_cancel")
            try:
                self.store.finish(key, run, text, state)
            except Exception:
                logging.error("Dialog result could not be saved")
            else:
                if (state == "done" and self.sleep and self.sleep.auto and
                        settings.get("core_store_id") == self.sleep.store.store_id):
                    self.sleep.auto.enqueue(key)
            finally:
                if self._active_run.get(key) == run:
                    self.active.pop(key, None)
                    self._active_run.pop(key, None)
                self._cancel_events.pop(run, None)
                self._controls.pop(run, None)
                if self.sleep:
                    self.sleep.activity()
