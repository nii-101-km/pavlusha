"""Sanitized, bounded task-panel telemetry for Pavlusha 0.16.

Only whitelisted, bounded fields ever leave this module. Raw events,
arguments, summaries, messages, reasoning and error details are never
stored or returned. Persistence is a private, separate directory with
atomic 0600 files named solely by the server run id.
"""
from __future__ import annotations

from uuid import uuid4

from .attachment_view import approved_output

import json
import os
import re
import stat
import threading
import tempfile
from collections.abc import Mapping
from pathlib import Path

__all__ = [
    "MAX_PLAN_ENTRIES", "MAX_ACTIONS", "MAX_OBJECTIVE", "MAX_FILE_BYTES",
    "STATUSES", "TaskPanelCollector", "TaskPanelStore", "build_snapshot",
    "unavailable_snapshot", "project_snapshot", "is_hex_id",
]

MAX_PLAN_ENTRIES = 100
MAX_ACTIONS = 100
MAX_OBJECTIVE = 300
MAX_ID = 128
MAX_NAME = 128
MAX_FILE_BYTES = 131072
STATUSES = frozenset({"PLANNED", "ACTIVE", "BLOCKED", "DONE", "SUPERSEDED"})
_HEX = set("0123456789abcdef")
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SNAPSHOT_KEYS = {"run_id", "available", "plan", "actions", "usage", "compactions"}
_USAGE_KEYS = {"prompt_tokens", "completion_tokens", "capacity"}


def is_hex_id(value) -> bool:
    return type(value) is str and len(value) == 32 and all(c in _HEX for c in value)


def _is_int(value) -> bool:
    return type(value) is int


def _nullable_int(value):
    return value if _is_int(value) and value >= 0 else None


def _clean_id(value):
    if type(value) is not str or not value or len(value) > MAX_ID:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        return None
    return value


def _clean_objective(value):
    if type(value) is not str:
        return None
    return value[:MAX_OBJECTIVE]


def _project_plan(modules):
    if not isinstance(modules, Mapping) or "project_state" not in modules:
        return None
    module = modules.get("project_state")
    project = getattr(module, "project", None) if module is not None else None
    if not isinstance(project, dict):
        return []
    work = project.get("work")
    if not isinstance(work, list):
        return []
    return _project_plan_value(work)


def _project_usage(modules, last_usage):
    capacity = None
    if isinstance(modules, Mapping):
        context = modules.get("context")
        capacity = _nullable_int(getattr(context, "capacity", None)) if context is not None else None
    prompt = completion = None
    if isinstance(last_usage, dict):
        prompt = _nullable_int(last_usage.get("prompt_tokens"))
        completion = _nullable_int(last_usage.get("completion_tokens"))
    return {"prompt_tokens": prompt, "completion_tokens": completion, "capacity": capacity}


def _extract_action(data, agent):
    if not isinstance(data, dict):
        return None
    name = None
    action = data.get("action")
    if isinstance(action, dict):
        name = action.get("action")
    elif type(action) is str:
        name = action
    if name is None:
        name = data.get("name") or data.get("action_name")
    if type(name) is not str or len(name) > MAX_NAME or not _NAME_RE.fullmatch(name):
        return None
    result = data.get("result")
    if not isinstance(result, dict):
        return None
    value = result.get("value")
    if not isinstance(value, dict):
        value = {}
    if value.get("error"):
        status = "error"
    elif result.get("finished") is True:
        status = "finished"
    elif result.get("paused") is True:
        status = "question"
    else:
        status = "completed"
    turn = None
    session = getattr(agent, "session", None) if agent is not None else None
    if session is not None:
        turn = _nullable_int(getattr(session, "committed_turn_id", None))
    if turn is None:
        turn = _nullable_int(data.get("turn_id"))
    if turn is None:
        return None
    return {"turn": turn, "name": name, "status": status}


def _project_actions(actions):
    if not isinstance(actions, (list, tuple)):
        return []
    out = []
    for entry in list(actions)[-MAX_ACTIONS:]:
        if not isinstance(entry, dict) or set(entry) != {"turn", "name", "status"}:
            continue
        if _nullable_int(entry.get("turn")) is None:
            continue
        name = entry.get("name")
        if type(name) is not str or len(name) > MAX_NAME or not _NAME_RE.fullmatch(name):
            continue
        if entry.get("status") not in ("error", "finished", "question", "completed"):
            continue
        out.append({"turn": entry["turn"], "name": name, "status": entry["status"]})
    return out


def _project_plan_value(plan):
    if plan is None:
        return None
    if not isinstance(plan, list):
        return []
    out = []
    for entry in plan[:MAX_PLAN_ENTRIES]:
        if not isinstance(entry, dict):
            continue
        entry_id = _clean_id(entry.get("id"))
        objective = _clean_objective(entry.get("objective"))
        if entry_id is None or objective is None or type(entry.get("status")) is not str or entry["status"] not in STATUSES:
            continue
        out.append({"id": entry_id, "objective": objective, "status": entry["status"]})
    return out


def _project_usage_value(usage):
    if not isinstance(usage, dict):
        return {"prompt_tokens": None, "completion_tokens": None, "capacity": None}
    return {
        "prompt_tokens": _nullable_int(usage.get("prompt_tokens")),
        "completion_tokens": _nullable_int(usage.get("completion_tokens")),
        "capacity": _nullable_int(usage.get("capacity")),
    }


def _outputs(entries):
    if not isinstance(entries, list):
        return []
    result = []
    for item in entries[-20:]:
        output = approved_output(item)
        if output and is_hex_id(item.get("id")):
            result.append(dict(id=item["id"], **output))
    return result


def project_snapshot(data, *, run_id=None):
    """Re-project an untrusted snapshot dict to the allowed storage fields."""
    if not isinstance(data, dict):
        return None
    rid = run_id if run_id is not None else data.get("run_id")
    if not is_hex_id(rid) or data.get("run_id") != rid:
        return None
    if data.get("available") is not True:
        return None
    if "plan" not in data or "actions" not in data or "usage" not in data or "compactions" not in data:
        return None
    compactions = data.get("compactions")
    if not _is_int(compactions) or compactions < 0:
        return None
    outputs = _outputs(data.get("outputs"))
    reason = data.get("pending_reason")
    return {
        **({"pending_reason": reason} if reason in ("step_limit", "output_limit") else {}),
        **({"outputs": outputs} if outputs else {}),
        "run_id": rid,
        "available": True,
        "plan": _project_plan_value(data.get("plan")),
        "actions": _project_actions(data.get("actions")),
        "usage": _project_usage_value(data.get("usage")),
        "compactions": compactions,
    }


def unavailable_snapshot(run_id):
    return {
        "run_id": run_id,
        "available": False,
        "plan": None,
        "actions": [],
        "usage": {"prompt_tokens": None, "completion_tokens": None, "capacity": None},
        "compactions": 0,
    }


def build_snapshot(run_id, agent=None, *, last_usage=None, compactions=0, actions=None):
    if not is_hex_id(run_id):
        return unavailable_snapshot(run_id)
    modules = getattr(agent, "modules", None) if agent is not None else None
    if not isinstance(modules, Mapping):
        modules = {}
    if not _is_int(compactions) or compactions < 0:
        compactions = 0
    return {
        "run_id": run_id,
        "available": True,
        "plan": _project_plan(modules),
        "actions": _project_actions(actions or []),
        "usage": _project_usage(modules, last_usage),
        "compactions": compactions,
    }


class TaskPanelCollector:
    """Collects only sanitized telemetry; never raises on hostile events."""

    def __init__(self, run_id):
        self.run_id = run_id
        self._lock = threading.Lock()
        self._last_usage = None
        self._compactions = 0
        self._actions = []
        self._outputs = []

    def handle(self, kind, data=None, agent=None):
        """Return True only for snapshot-worthy kinds."""
        try:
            if kind == "usage":
                with self._lock:
                    if isinstance(data, dict):
                        self._last_usage = {
                            "prompt_tokens": _nullable_int(data.get("prompt_tokens")),
                            "completion_tokens": _nullable_int(data.get("completion_tokens")),
                        }
                    else:
                        self._last_usage = None
                return True
            if kind == "context_compacted":
                with self._lock:
                    self._compactions += 1
                return True
            if kind == "action_completed":
                entry = _extract_action(data, agent)
                if entry is not None:
                    with self._lock:
                        self._actions.append(entry)
                        del self._actions[:-MAX_ACTIONS]
                        if entry["name"] in ("write_file", "replace_text", "drawio_export"):
                            output = approved_output(data["result"]["value"])
                            if output:
                                self._outputs = [o for o in self._outputs if o["path"] != output["path"]]
                                self._outputs.append(dict(id=uuid4().hex, **output))
                                del self._outputs[:-20]
                return True
        except Exception:
            pass
        return False

    def snapshot(self, agent=None):
        with self._lock:
            last_usage = dict(self._last_usage) if isinstance(self._last_usage, dict) else None
            compactions = self._compactions
            actions = list(self._actions)
            outputs = [dict(o) for o in self._outputs]
        snapshot = build_snapshot(self.run_id, agent, last_usage=last_usage,
                                  compactions=compactions, actions=actions)
        if outputs:
            snapshot["outputs"] = outputs
        return snapshot


class TaskPanelStore:
    """Private per-run snapshot files. All failures are non-fatal."""

    def __init__(self, directory):
        self._dir = Path(directory)
        self._lock = threading.RLock()

    def _check_private_dir(self, *, create=False):
        d = self._dir
        if d.is_symlink():
            return False
        if not d.exists():
            if not create:
                return False
            try:
                os.makedirs(d, mode=0o700, exist_ok=True)
            except OSError:
                return False
            if d.is_symlink() or not d.is_dir():
                return False
            try:
                os.chmod(d, 0o700)
            except OSError:
                return False
        if d.is_symlink() or not d.is_dir():
            return False
        try:
            mode = stat.S_IMODE(os.lstat(d).st_mode)
        except OSError:
            return False
        return not (mode & 0o077)

    def save(self, run_id, snapshot):
        try:
            if not is_hex_id(run_id):
                return False
            projected = project_snapshot(snapshot, run_id=run_id)
            if projected is None:
                return False
            with self._lock:
                if not self._check_private_dir(create=True):
                    return False
                payload = json.dumps(projected, ensure_ascii=False, allow_nan=False,
                                     separators=(",", ":")).encode()
                if len(payload) > MAX_FILE_BYTES:
                    return False
                target = self._dir / f"{run_id}.json"
                if target.is_symlink():
                    return False
                with tempfile.NamedTemporaryFile(dir=self._dir, delete=False) as output:
                    tmp = Path(output.name)
                    try:
                        output.write(payload)
                        output.flush()
                        os.fsync(output.fileno())
                        output.close()
                        os.replace(tmp, target)
                    finally:
                        tmp.unlink(missing_ok=True)
                return True
        except Exception:
            return False


    def load(self, run_id):
        try:
            if not is_hex_id(run_id):
                return None
            with self._lock:
                if not self._check_private_dir(create=False):
                    return None
                path = self._dir / f"{run_id}.json"
                if path.is_symlink() or not path.is_file():
                    return None
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                with os.fdopen(os.open(path, flags), "rb") as source:
                    st = os.fstat(source.fileno())
                    if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                            or st.st_mode & 0o077 or st.st_size > MAX_FILE_BYTES):
                        return None
                    raw = source.read(MAX_FILE_BYTES + 1)
                if len(raw) > MAX_FILE_BYTES:
                    return None
                data = json.loads(raw.decode("utf-8"))
                return project_snapshot(data, run_id=run_id)
        except Exception:
            return None
