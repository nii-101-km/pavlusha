"""One bounded Dexter instruction on a PrivateDisplay."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time

from ._dexter_client import ACTION_SECONDS, MAX_STEPS, WARMUP_SECONDS, _validate_input

_MAX_KEY_LENGTH = 512
_POLL_SECONDS = 0.08
_STATUSES = {"complete", "impossible", "limit"}
# Exact fixed strings emitted by _dexter_client.main / __main__.
_KNOWN_ERRORS = {
    "Install pavlusha[dexter].",
    "Invalid input.",
    "Check the local Dexter server, key and protocol 106.",
    "Dexter timed out. Check the display before retrying.",
    "No application window on the private display. No input sent.",
    "Local Dexter server is not listening on the configured port.",
    "Dexter is busy with another session.",
    "Dexter rejected the server key.",
    "Dexter inference failed. Check the server log.",
    "Dexter disconnected. Check the display before retrying.",
}
_INVALID = {"error": "Invalid input."}
_UNAVAILABLE = {"error": "Private display unavailable."}
_INTERRUPTED = {"error": "Dexter interrupted. Check the display before retrying."}
_HELPER_FAILED = {"error": "Dexter helper failed."}
_HELPER_UNAVAILABLE = {"error": "Dexter helper unavailable."}


def _is_cancelled(cancelled):
    return bool(cancelled()) if cancelled is not None else False


def _display_live(display):
    server = getattr(display, "server", None)
    number = getattr(display, "number", None)
    auth = getattr(display, "auth", None)
    return (
        server is not None
        and server.poll() is None
        and type(number) is int
        and 1000 <= number <= 8999
        and auth is not None
        and bool(str(auth))
    )


def _recover(display):
    """Release buttons; retire the display if that cannot be confirmed."""
    try:
        display.action({"action": "release_buttons"}, 1.0)
    except Exception:
        display.__exit__(None, None, None)


def _stop(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=1)


def _validate_result(output):
    try:
        result = json.loads(output)
    except Exception:
        return None
    if not isinstance(result, dict):
        return None
    if "error" in result:
        error = result.get("error")
        if (
            set(result) == {"error"}
            and isinstance(error, str)
            and error in _KNOWN_ERRORS
        ):
            return {"error": error}
        return None
    if set(result) != {"status", "steps", "seconds"}:
        return None
    status, steps, seconds = result["status"], result["steps"], result["seconds"]
    if (
        not isinstance(status, str)
        or status not in _STATUSES
        or type(steps) is not int
        or not 0 <= steps <= MAX_STEPS
    ):
        return None
    if type(seconds) not in (int, float) or not 0 <= seconds <= ACTION_SECONDS + 5:
        return None
    return {"status": status, "steps": steps, "seconds": seconds}


def run_dexter(display, port, instruction, cancelled=None):
    if _is_cancelled(cancelled):
        return dict(_INTERRUPTED)
    key = os.getenv("DEXTER_SERVER_KEY", "")
    if not isinstance(key, str) or len(key) > _MAX_KEY_LENGTH:
        return dict(_INVALID)
    validated = _validate_input({"port": port, "instruction": instruction, "key": key})
    if validated is None:
        return dict(_INVALID)
    port, instruction, key = validated
    if not _display_live(display):
        return dict(_UNAVAILABLE)
    payload = json.dumps(
        {"port": port, "instruction": instruction, "key": key}
    ).encode()
    command = [
        sys.executable,
        "-IB",
        str(Path(__file__).with_name("_dexter_client.py")),
    ]
    env = {"DISPLAY": f":{display.number}", "XAUTHORITY": str(display.auth)}
    deadline = time.monotonic() + WARMUP_SECONDS + ACTION_SECONDS + 10
    try:
        child = subprocess.Popen(
            command,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return dict(_HELPER_UNAVAILABLE)
    result = dict(_HELPER_FAILED)
    try:
        while True:
            if (
                _is_cancelled(cancelled)
                or not _display_live(display)
                or time.monotonic() >= deadline
            ):
                result = dict(_INTERRUPTED)
                break
            try:
                output, _ = child.communicate(input=payload, timeout=_POLL_SECONDS)
            except subprocess.TimeoutExpired:
                payload = None
                continue
            if child.returncode == 0:
                result = _validate_result(output) or result
            break
    except OSError:
        result = dict(_HELPER_FAILED)
    finally:
        try:
            _stop(child)
        except BaseException:
            # Never keep a display usable by a helper we could not reap.
            display.__exit__(None, None, None)
            raise
        finally:
            child.stdin.close()
            child.stdout.close()
        if "error" in result:
            _recover(display)
    return result
