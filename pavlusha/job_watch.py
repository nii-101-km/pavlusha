"""Read-only observation of a detached background job.

This module never starts, stops, resumes or rewrites a job.  It only
reads ``result.json`` (when present), the committed session history
and, incrementally, the server log under the job directory.

Privacy / safety rules:
* The job ID is validated before any filesystem access.
* No task text, file contents, command arguments, private reasoning
  or raw log lines are printed.  Only the status, a timestamp, the
  action *kind* of committed turns, a sanitised/truncated error or
  final message, and (when parseable) generation speed are shown.
* Control characters and ANSI escape sequences are stripped from
  every value taken from job files.
* The server log is read incrementally from a remembered offset;
  a replaced or truncated log restarts from the beginning.
* ``KeyboardInterrupt`` stops only this observation.
"""

import json
import re
import sys
import time
from pathlib import Path

_JOB_ID_RE = re.compile(r"[0-9a-f]{32}")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1c\x1e-\x1f\x7f-\x9f]")
_SPEED_RE = re.compile(r"n_gen\s*=\s*(\d+),\s*tg\s*=\s*([\d.]+)")
_ACTIVE = ("queued", "running")
_MAX_MESSAGE = 2000
_MAX_ERROR = 300


def validate_job_id(job_id):
    """Return *job_id* unchanged, or raise ValueError before any I/O."""
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise ValueError("Invalid job ID")
    return job_id


def job_directory(root, job_id):
    """Resolve the job directory, validating the ID first."""
    validate_job_id(job_id)
    return Path(root).expanduser().resolve() / job_id


def sanitize(value, limit=_MAX_MESSAGE):
    """Strip control/ANSI sequences and truncate untrusted text."""
    if value is None:
        return ""
    text = _CONTROL_RE.sub("", _ANSI_RE.sub("", str(value)))
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[:limit].rstrip() + "..."
    return text


def _read_json(path):
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def _history(data):
    """Extract committed turns from known session shapes, else []."""
    if not isinstance(data, dict):
        return []
    state = data.get("state")
    if isinstance(state, dict) and isinstance(state.get("history"), list):
        return state["history"]
    if isinstance(data.get("history"), list):
        return data["history"]
    return []


def _turn_key(turn):
    if not isinstance(turn, dict):
        return None
    turn_id = turn.get("turn_id")
    if isinstance(turn_id, (str, int)):
        return (type(turn_id).__name__, str(turn_id))
    return None


def _turn_action(turn):
    action = turn.get("action")
    if isinstance(action, dict):
        kind = action.get("action")
        if isinstance(kind, str) and kind:
            return sanitize(kind, 80)
    return ""


def _turn_error(turn):
    result = turn.get("result")
    if isinstance(result, dict):
        payload = result.get("value")
        error = payload.get("error") if isinstance(payload, dict) else result.get("error")
        if error:
            return sanitize(error, _MAX_ERROR)
    return ""


class _SessionReader:
    """Re-read session.json only when its identity/size/mtime changes."""

    def __init__(self, path):
        self.path = path
        self._signature = None
        self._seen = set()

    def new_turns(self):
        try:
            stat = self.path.stat()
        except OSError:
            return []
        signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if signature == self._signature:
            return []
        self._signature = signature
        try:
            turns = _history(_read_json(self.path))
        except (OSError, ValueError):
            return []
        fresh = []
        for turn in turns:
            key = _turn_key(turn)
            if key is None or key in self._seen or not _turn_action(turn):
                continue
            self._seen.add(key)
            fresh.append(turn)
        return fresh


class _LogReader:
    """Incrementally read a log; never re-read bytes already consumed."""

    def __init__(self, path):
        self.path = path
        self._identity = None
        self._offset = 0
        self._partial = b""
        self.speed = None  # (generated_tokens, tokens_per_second)

    def poll(self):
        try:
            stat = self.path.stat()
        except OSError:
            return False
        identity = (stat.st_dev, stat.st_ino)
        if identity != self._identity or stat.st_size < self._offset:
            self.speed = None
            self._identity = identity
            self._offset = 0
            self._partial = b""
        if stat.st_size == self._offset:
            return True
        try:
            with self.path.open("rb") as handle:
                handle.seek(max(self._offset, stat.st_size - 65536))
                chunk = handle.read(65536)
                self._offset = handle.tell()
        except OSError:
            return False
        data = self._partial + chunk
        *complete, self._partial = data.split(b"\n")
        self._partial = self._partial[-4096:]
        if complete:
            text = b"\n".join(complete).decode("utf-8", errors="replace")
            matches = _SPEED_RE.findall(text)
            if matches:
                tokens, rate = matches[-1]
                try:
                    self.speed = (int(tokens), float(rate))
                except ValueError:
                    pass
        return True


def _status_line(out, status, started, speed, now):
    elapsed = max(0.0, now - started)
    parts = [
        time.strftime("%H:%M:%S", time.localtime(now)),
        f"status={status}",
        f"elapsed={elapsed:.0f}s",
    ]
    if speed is not None:
        parts.append(f"generation={speed[0]} tokens, {speed[1]:g} tok/s")
    out.write("  ".join(parts) + "\n")
    out.flush()


def watch_job(root, job_id, *, interval=1.0, sleep=time.sleep, now=time.time, out=None, max_polls=None):
    """Observe a job until it finishes, asks a question, fails, or Ctrl+C.

    Returns the terminal status string, ``"interrupted"`` on Ctrl+C,
    or ``"timeout"`` when *max_polls* is exhausted (tests only).
    Raises ValueError for an invalid job ID before touching the disk.
    """
    directory = job_directory(root, job_id)  # validates first
    if not directory.is_dir():
        raise ValueError("Job directory not found")
    if out is None:
        out = sys.stdout
    session = _SessionReader(directory / "session" / "session.json")
    log = _LogReader(directory / "session" / "llama-server.log")
    started = now()
    polls = 0
    try:
        while True:
            polls += 1
            # The worker publishes the final result after the last session snapshot.
            record = _read_json(directory / "result.json")
            status = record.get("status")
            if status not in (*_ACTIVE, "finished", "failed", "question"):
                raise ValueError("Invalid job status")
            message = sanitize(record.get("message"))
            log_present = log.poll()
            for turn in session.new_turns():
                action = _turn_action(turn)
                error = _turn_error(turn)
                line = f"turn {sanitize(turn.get('turn_id'), 40) or '?'}: {action or 'action'}"
                if error:
                    line += f"  error: {error}"
                out.write(line + "\n")
                out.flush()
            _status_line(out, status, started, log.speed if log_present else None, now())
            if status not in _ACTIVE:
                if message:
                    out.write(f"result ({status}): {message}\n")
                elif status == "question":
                    out.write("result (question): awaiting an answer for this job\n")
                out.flush()
                return status
            if max_polls is not None and polls >= max_polls:
                return "timeout"
            sleep(interval)
    except KeyboardInterrupt:
        out.write("Observation stopped; the job continues in the background.\n")
        out.flush()
        return "interrupted"
