"""Private owner/child protocol. The owner alone can start or stop llama-server."""

import json
import os
import socket
import socketserver
import threading
from contextlib import contextmanager
from pathlib import Path

from pavcore.types import AgentError, ProcessCleanupError


def _send(stream, value):
    stream.write((json.dumps(value) + "\n").encode())
    stream.flush()


def _read(stream):
    line = stream.readline(65537)
    if not line.endswith(b"\n") or len(line) > 65536:
        raise AgentError("Server control connection closed or invalid")
    value = json.loads(line)
    if not isinstance(value, dict):
        raise AgentError("Invalid server control message")
    return value


def private_parent(path):
    info = path.parent.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise AgentError("Server control requires a private directory owned by the current user")


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        manager = self.server.manager
        self.request.settimeout(10)
        try:
            request = _read(self.rfile)
            if (
                request.get("action") != "release"
                or request.get("base_url") != manager.base_url
                or request.get("model") != self.server.model
            ):
                raise AgentError("Server control endpoint or model mismatch")
            with manager.released_worker(request["model"]):
                try:
                    self.request.settimeout(None)
                    _send(self.wfile, {"status": "released"})
                    response = _read(self.rfile)
                except Exception as exc:
                    raise ProcessCleanupError("Child connection lost, restore blocked") from exc
                if response.get("action") != "restore":
                    raise ProcessCleanupError("Child cleanup unconfirmed, restore blocked")
            _send(self.wfile, {"status": "restored"})
        except Exception as exc:
            try:
                _send(self.wfile, {"status": "error", "message": str(exc)})
            except OSError:
                pass


class _Server(socketserver.UnixStreamServer):
    """Serialize release requests and unblock an abandoned client on shutdown."""

    def process_request(self, request, address):
        with self.lock:
            if self.closing:
                self.shutdown_request(request)
                return
            self.active = request
        try:
            super().process_request(request, address)
        finally:
            with self.lock:
                self.active = None


class LlamaServerControl:
    def __init__(self, manager, path, model):
        self.manager = manager
        self.path = Path(path)
        self.model = model

    def __enter__(self):
        private_parent(self.path)
        self.server = _Server(str(self.path), _Handler)
        try:
            os.chmod(self.path, 0o600)
            self.server.manager = self.manager
            self.server.model = self.model
            self.server.lock = threading.Lock()
            self.server.active = None
            self.server.closing = False
            self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
            self.thread.start()
        except BaseException:
            self.server.server_close()
            self.path.unlink(missing_ok=True)
            raise
        return self

    def __exit__(self, *exc):
        with self.server.lock:
            self.server.closing = True
            if self.server.active:
                try:
                    self.server.active.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.path.unlink(missing_ok=True)


class AttachedLlamaServer:
    def __init__(self, base_url, control_path, timeout=300):
        self.base_url = base_url.rstrip("/")
        self.control_path = Path(control_path)
        private_parent(self.control_path)
        if (
            self.control_path.is_symlink()
            or not self.control_path.is_socket()
            or self.control_path.stat().st_uid != os.getuid()
        ):
            raise AgentError("Invalid owner control socket")
        self.timeout = timeout

    @contextmanager
    def released_worker(self, selected, *, restore_guard=None):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(self.timeout)
            sock.connect(str(self.control_path))
            with sock.makefile("rwb") as stream:
                _send(stream, dict(action="release", model=selected, base_url=self.base_url))
                response = _read(stream)
                if response.get("status") != "released":
                    raise AgentError(response.get("message", "Worker release failed"))
                try:
                    yield
                except ProcessCleanupError:
                    # Closing without a restore acknowledgement keeps the server unloaded.
                    raise
                except BaseException:
                    self._restore(stream, restore_guard)
                    raise
                else:
                    self._restore(stream, restore_guard)

    @staticmethod
    def _restore(stream, guard):
        if guard is not None:
            guard()
        try:
            _send(stream, dict(action="restore"))
            response = _read(stream)
            if response.get("status") != "restored":
                raise AgentError(response.get("message", "Worker restore failed"))
        except (OSError, ValueError, AgentError) as exc:
            raise ProcessCleanupError("Owner could not confirm Worker restoration") from exc
