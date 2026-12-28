"""Run bounded Python with an explicit, per-invocation tool channel."""

import json
import os
import selectors
import socket
import subprocess
import tempfile
from pathlib import Path
from threading import Timer
from time import monotonic

from pavcore.types import ProcessCleanupError

from .sandbox import build_bwrap_command

CLIENT = """import json, socket

def call(name, /, **arguments):
    if not isinstance(name, str) or not name.isidentifier():
        raise ValueError("invalid tool name")
    data = json.dumps({"name": name, "arguments": arguments}, ensure_ascii=False, allow_nan=False).encode() + b"\\n"
    if len(data) > 65536:
        raise ValueError("tool request too large")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect("/opt/program/rpc.sock")
        sock.sendall(data)
        response = b""
        while b"\\n" not in response:
            chunk = sock.recv(65536)
            if not chunk: raise RuntimeError("tool connection closed")
            response += chunk
            if len(response) > 131072: raise RuntimeError("tool response too large")
    result = json.loads(response.split(b"\\n", 1)[0])
    if "error" in result: raise RuntimeError(result["error"])
    return result["result"]
"""


def request(conn):
    end = monotonic() + conn.gettimeout()
    raw = bytearray()
    while b"\n" not in raw:
        remaining = end - monotonic()
        if remaining <= 0:
            raise TimeoutError("Request timed out")
        conn.settimeout(remaining)
        part = conn.recv(65536)
        if not part or len(raw) + len(part) > 65536:
            raise ValueError("Invalid request")
        raw.extend(part)
    msg = json.loads(raw.split(b"\n", 1)[0])
    if (
        type(msg) is not dict
        or set(msg) != {"name", "arguments"}
        or type(msg["name"]) is not str
        or type(msg["arguments"]) is not dict
        or "action" in msg["arguments"]
    ):
        raise ValueError("Invalid tool request")
    return msg["name"], msg["arguments"]


class ProgramRunner:
    """A fresh socket and read-only client per execution. Dispatch stays on the agent thread."""

    def __init__(self, limits, dispatch, cancelled):
        self.limits = limits
        self.dispatch = dispatch
        self.cancelled = cancelled

    def run(self, workdir, helper, code, *, folder_plan=None):
        with (
            tempfile.TemporaryDirectory(prefix="pavlusha-program-") as tmp,
            socket.socket(socket.AF_UNIX) as server,
        ):
            root = Path(tmp)
            if root.resolve().is_relative_to(workdir):
                raise ValueError("Program directory must be outside the workspace")
            (root / "pavlusha_tools.py").write_text(CLIENT, encoding="utf-8")
            (root / "program.py").write_text(code, encoding="utf-8")
            server.bind(str(root / "rpc.sock"))
            server.listen(1)
            server.setblocking(False)
            argv = build_bwrap_command(workdir, None, helper=helper, network=False, folder_plan=folder_plan)
            argv += [
                "--ro-bind",
                tmp,
                "/opt/program",
                "--setenv",
                "HOME",
                "/tmp",
                "--setenv",
                "LANG",
                "C.UTF-8",
                "/usr/bin/python3",
                "-I",
                "-B",
                "-u",
                "-c",
                "import sys, runpy; sys.path.insert(0, '/opt/program'); sys.path.append('/work'); "
                "runpy.run_path('/opt/program/program.py', run_name='__main__')",
            ]
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            # Bound the sandbox independently while the controller is inside a synchronous tool.
            timer = Timer(self.limits.timeout_seconds, proc.kill)
            deadline = monotonic() + self.limits.timeout_seconds
            try:
                timer.start()
                result = self._run(proc, server, deadline)
            finally:
                timer.cancel()
                proc.stdout.close()
                try:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise ProcessCleanupError("Program cleanup unconfirmed") from exc
            return dict(result, exit_code=proc.returncode)

    def _run(self, proc, server, deadline):
        calls = []
        output = bytearray()
        status = None
        with selectors.DefaultSelector() as selector:
            selector.register(server, selectors.EVENT_READ)
            selector.register(proc.stdout, selectors.EVENT_READ)
            while status is None:
                if self.cancelled and self.cancelled():
                    status = "cancelled"
                    break
                remaining = deadline - monotonic()
                if remaining <= 0:
                    status = "timeout"
                    break
                if proc.poll() is not None and proc.stdout not in selector.get_map():
                    status = "completed" if proc.returncode == 0 else "failed"
                    break
                for key, _ in selector.select(min(0.1, remaining)):
                    if key.fileobj is proc.stdout:
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            selector.unregister(proc.stdout)
                        output.extend(chunk)
                        if len(output) > self.limits.output_limit:
                            status = "output_limit"
                            break
                    else:
                        try:
                            conn, _ = server.accept()
                        except BlockingIOError:
                            continue
                        with conn:
                            if len(calls) >= self.limits.max_calls:
                                status = "call_limit"
                                break
                            self._dispatch(conn, calls, deadline)
        return dict(
            status=status,
            tool_calls=len(calls),
            calls=calls,
            output=output[: self.limits.output_limit].decode("utf-8", "replace"),
            effects_may_have_occurred=True,
        )

    def _dispatch(self, conn, calls, deadline):
        conn.settimeout(min(1, max(0.01, deadline - monotonic())))
        record = {"status": "rejected"}
        calls.append(record)
        try:
            name, args = request(conn)
            if len(name) > 128 or not name.isidentifier():
                raise ValueError("Invalid name")
            record["name"] = name
            if monotonic() >= deadline or (self.cancelled and self.cancelled()):
                return
            value = self.dispatch(name, args)
            record["status"] = "returned"
            payload = json.dumps({"result": value}, ensure_ascii=False, allow_nan=False).encode() + b"\n"
            if len(payload) > 131072:
                payload = b'{"error":"Response too large. Check for effects before retrying."}\n'
        except ProcessCleanupError:
            raise
        except Exception as exc:
            # Never include arbitrary host exceptions or provider details in the sandbox.
            error = f"Tool unavailable or failed ({type(exc).__name__}). Check for effects."
            payload = json.dumps({"error": error}).encode() + b"\n"
        try:
            conn.sendall(payload)
        except OSError:
            pass
