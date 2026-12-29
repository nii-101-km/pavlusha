"""One authoritative snapshot. Restore services from committed actions only."""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from pavcore import Module
from pavcore.types import AgentError


class Journal(Module):
    name = "journal"
    requires = ("context",)

    def __init__(self, directory, workdir, task, *, resume, project, visual=False):
        if visual:
            self.requires = (*self.requires, "observations")
        self.directory = Path(directory).resolve()
        self.path = self.directory / "session.json"
        self.identity = dict(version=1, workdir=str(workdir), task=task, project=project)
        self.resume = resume
        self.lock = None
        self.listeners = []
        self.finished = None
        self.question = None
        self.pause = None

    def start(self, modules):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = (self.directory / ".lock").open("a")
        if os.name == "nt":
            import msvcrt

            self.lock.seek(0)
            msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.observations = modules.get("observations")
        self.project_state = modules.get("project_state")
        self.console = modules.get("live_console")
        context = modules["context"]
        self.window = context if hasattr(context, "restore_window") else None
        self.listeners = [
            m.committed for m in modules.values()
            if m is not self.window and m is not self.project_state and hasattr(m, "committed")
        ]

    def record_reasoning_loop(self, data):
        # Diagnostic metadata only. Interrupted output must never be replayed as a turn.
        with (self.directory / "reasoning-loops.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(data, allow_nan=False) + "\n")

    def close(self):
        if self.lock:
            self.lock.close()

    def publish(self, turn, *, replay=False):
        if self.project_state is not None and not replay:
            self.project_state.committed(turn)
        if turn.get("action"):
            result = turn["result"]
            self.question = result["summary"] if result.get("paused") else None
        if (turn.get("result") or {}).get("finished"):
            self.finished = turn["result"]["summary"]
        for listener in self.listeners:
            listener(turn)

    def load(self):
        if not self.resume:
            if self.path.exists():
                raise AgentError("Session exists. Use --resume or a new session directory.")
            return None
        self._loaded = self._read()
        self.pause = self._loaded.get("pause")
        return self._loaded["state"]

    def _read(self):
        try:
            record = json.loads(self.path.read_text(encoding="utf-8"))
            if record["identity"] != self.identity:
                raise AgentError("Session task, workspace or profile mismatch")
            state = record["state"]
            if state["pending"] is not None:
                raise AgentError("Uncertain action, inspect workspace before continuing")
            if "pause" in record:
                pause = record["pause"]
                if (
                    not isinstance(pause, dict)
                    or type(pause["waiting"]) is not bool
                    or not isinstance(pause["incoming"], (str, type(None)))
                ):
                    raise AgentError("Invalid pause snapshot")
            history = state["history"]
            # PavCore also accepts a suffix. This application needs the entire
            # journal to reconstruct project state, questions and observations.
            if (
                not isinstance(history, list)
                or type(state["turn_id"]) is not int
                or len(history) != state["turn_id"]
            ):
                raise AgentError("Incomplete session history")
            for number, turn in enumerate(history, 1):
                if type(turn["turn_id"]) is not int or turn["turn_id"] != number:
                    raise AgentError("Invalid session turn sequence")
                action, result = turn["action"], turn["result"]
                if action is not None and (
                    not isinstance(action["action"], str) or not action["action"] or result is None
                ):
                    raise AgentError("Invalid session action")
                if result is not None and (
                    not isinstance(result["value"], dict)
                    or not isinstance(result["summary"], str)
                    or type(result["finished"]) is not bool
                    or type(result["paused"]) is not bool
                ):
                    raise AgentError("Invalid session result")
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
            raise AgentError(f"Cannot read session snapshot {self.path}: {exc}") from exc
        return record

    def confirmed_boundary(self, session_id, turn_id):
        """Confirm the worker stopped at the latest complete journal boundary."""
        try:
            state = self._read()["state"]
        except AgentError:
            return False
        return state.get("session_id") == session_id and state["turn_id"] == turn_id

    def replay(self):
        # Called after Session has validated its state and restored MemoryHistory.
        record, self._loaded = self._loaded, None
        state = record["state"]
        if self.observations:
            self.observations.restore(record.get("observations", {}), state["turn_id"])
        elif record.get("observations"):
            raise AgentError("This session requires --images or --gui")
        if self.window:
            start = state["context_start"]
            self.window.context_start = start
            self.window.latest = self.window.boundary = self.window.after = start
            for turn in state["history"][start:]:
                self.window.committed(turn)
            if "window" in record:
                self.window.restore_window(record["window"], state["history"])
            if self.window.after < start or self.window.generation != state["context_epoch"]:
                raise AgentError("Inconsistent window and session epoch")
        if self.project_state is not None:
            self.project_state.restore_recovery(record.get("project_recovery", []), state["history"])
        for turn in state["history"]:
            self.publish(turn, replay=True)

    def save(self, state, boundary, turn):
        # The cursor and its corresponding turn must land in the same snapshot.
        # Session refuses further work if saving fails.
        record = dict(identity=self.identity, state=state)
        if self.pause is not None and turn is None:
            record["pause"] = self.pause
        if self.observations:
            record["observations"] = self.observations.records
        if self.window:
            if self.window.generation != state["context_epoch"]:
                raise AgentError("Inconsistent window and session epoch")
            record["window"] = self.window.snapshot()
        if self.project_state is not None:
            record["project_recovery"] = self.project_state.recovery_snapshot()
        self._write(record)
        if self.console and boundary == "before_action":
            self.console.observe("action_started", state["pending"])
        if turn:
            self.pause = None
            self.publish(turn)

    def resolve_window(self):
        # The durable snapshot still contains the pending range if tokenization fails.
        record = self._read()
        if record.get("window") != self.window.snapshot():
            raise AgentError("Working context changed during token selection")
        self.window.select_messages(record["state"]["history"])
        record["window"] = self.window.snapshot()
        self._write(record)

    def _write(self, record):
        with NamedTemporaryFile("w", dir=self.directory, encoding="utf-8", delete=False) as tmp:
            json.dump(record, tmp, ensure_ascii=False, allow_nan=False)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, self.path)
        if os.name != "nt":
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
