"""Manage local, persistent and delegated llama-server lifetimes."""

import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from pavcore import Module
from pavcore.adapters import ManagedLlamaServer


class ModelServer(Module):
    name = "model_server"
    requires = ("session", "model", "journal")

    def __init__(
        self, config, model, work, directory, api_key, *, keep=False, control=False, control_path=None
    ):
        self.resources = ExitStack()
        self.keep = keep
        self.control = control
        self.control_path = None
        self.attached = control_path is not None
        self.work = work
        if type(keep) is not bool or type(control) is not bool:
            raise ValueError("Expected boolean server flags")
        if model.backend != "llama-cpp":
            raise ValueError("Managed llama-server requires backend llama-cpp")
        if self.attached:
            if config is not None or keep or control:
                raise ValueError("Inherited server control cannot own a server")
            from .server_control import AttachedLlamaServer

            path = Path(control_path).expanduser().absolute()
            if path.resolve().is_relative_to(work):
                raise ValueError("Server control must be outside the workspace")
            self.controller = AttachedLlamaServer(model.url, path, model.timeout)
            return
        if config is None:
            raise ValueError("Server flags require a managed llama_server configuration")
        if not isinstance(config, dict):
            config = Path(config).expanduser().resolve(strict=True)
            if config.is_relative_to(work):
                raise ValueError("Keep llama-server configuration outside the workspace")
        if keep:
            if sys.platform != "linux":
                raise ValueError("Persistent llama-server requires Linux")
            from .persistent_server import PersistentLlamaServer, state_key, state_root

            self.root = state_root(work)
            self.key = state_key(model.url)
            self.controller = PersistentLlamaServer(
                config,
                model.url,
                self.root / (self.key + ".log"),
                model.timeout,
                model.model,
                self.root,
                self.key,
                api_key,
            )
        else:
            self.controller = ManagedLlamaServer(
                config, model.url, directory / "llama-server.log", model.timeout, api_key
            )
        if control and not self.controller.preserve_kv:
            raise ValueError("enable_server_control requires preserve_kv")
        argv = self.controller.argv
        for arg in argv:
            if arg.startswith("/") and Path(arg).resolve().is_relative_to(work):
                raise ValueError("Keep server binaries, models and assets outside the workspace")
        for flag, expected, default in (
            ("--host", self.controller.host, "127.0.0.1"),
            ("--port", str(self.controller.port), "8080"),
        ):
            values = [
                argv[i + 1] if i + 1 < len(argv) else None for i, arg in enumerate(argv) if arg == flag
            ]
            if any(arg.startswith(flag + "=") for arg in argv) or (values or [default]) != [expected]:
                raise ValueError(f"Expected {flag} {expected} matching the managed endpoint")

    def start(self, modules):
        self.model = modules["model"]
        if modules["journal"].finished or self.attached:
            return
        if self.keep:
            from .persistent_server import server_lock

            self.resources.enter_context(server_lock(self.root, self.key))
        self.resources.enter_context(self.controller)
        if self.keep:
            print(
                f"Persistent llama-server: {self.controller.status} ({self.controller.base_url})",
                file=sys.stderr,
                flush=True,
            )
        if self.controller.preserve_kv and "delegation" in modules:
            self.model.context_snapshot_dir = self.controller.prepare_kv_directory()
        if self.control:
            from .server_control import LlamaServerControl

            folder = self.resources.enter_context(TemporaryDirectory(prefix="pavctl-", dir="/tmp"))
            self.control_path = Path(folder) / "control.sock"
            if self.control_path.is_relative_to(self.work):
                raise ValueError("Server control must be outside the workspace")
            self.resources.enter_context(
                LlamaServerControl(self.controller, self.control_path, self.model.model)
            )

    def released(self):
        return self.model.released_worker()

    def close(self):
        self.resources.close()
