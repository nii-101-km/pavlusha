"""Platform-independent contract for trusted execution backends."""

import sys
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic
from typing import Callable, Protocol

from pavcore import Module
from pavcore.types import AgentError

from .processes import validate_process_action
from .programmatic import ProgramLimits
from .results import ShellResult


@dataclass(frozen=True)
class Capabilities:
    shell: str
    workspace: str
    processes: bool = False
    network: bool = False
    gpu: bool = False
    kvm: bool = False
    read_files: bool = False
    gui: bool = False
    office: bool = False
    workspace_tools: bool = False
    programmatic: bool = False


@dataclass(frozen=True)
class Access:
    network: bool = False
    gpu_uuid: str | None = None
    kvm: bool = False
    gui_network: bool = False
    drawio_executable: str | None = None


class Display(Protocol):
    def perform(self, kind: str, args: dict) -> tuple[dict, tuple[str, str] | None]: ...
    def perform_dexter(self, port: int, instruction: str, cancelled: Callable[[], bool] | None = None) -> tuple[dict, tuple[str, str] | None]: ...
    def close(self) -> None: ...


class Backend(Protocol):
    capabilities: Capabilities

    def start(self, workdir: Path, access: Access) -> None: ...
    def run(self, command: str, *, timeout: int, gpu: bool, kvm: bool, network: bool | None = None) -> ShellResult: ...
    def process(self, operation: str, arguments: dict) -> dict: ...
    def program(
        self,
        code: str,
        limits: ProgramLimits,
        dispatch: Callable[[str, dict], dict],
        cancelled: Callable[[], bool] | None,
    ) -> dict: ...
    def workspace(self, name: str, args: dict, timeout: int) -> dict: ...
    def office(self, name: str, args: dict, timeout: int) -> dict: ...
    def open_gui(self) -> Display: ...
    def read_file(self, path: str, limit: int) -> bytes: ...
    def close(self) -> None: ...


def select_backend(name="auto") -> Backend:
    if name not in ("auto", "bubblewrap") or sys.platform != "linux":
        raise AgentError(f"No supported sandbox for {sys.platform} ({name}). Host execution disabled.")
    from ..backends.bubblewrap import Bubblewrap

    return Bubblewrap()


def bound_folder_plan(backend):
    if sys.platform != "linux":
        return None
    from ..backends.bubblewrap import Bubblewrap

    return backend.folder_plan if isinstance(backend, Bubblewrap) else None


class SandboxService(Module):
    name = "sandbox"

    def __init__(
        self, backend: Backend, workdir: Path, access: Access, timeout: int, *, gpu_shell_access=None
    ):
        if type(timeout) is not int or timeout < 1:
            raise ValueError("Invalid command timeout")
        self.backend = backend
        self.capabilities = backend.capabilities
        self.workdir = workdir
        self.access = access
        self.gpu_shell_access = gpu_shell_access
        if gpu_shell_access is not None:
            access = replace(
                access, gpu_uuid=gpu_shell_access.gpu_uuid, kvm=access.kvm or gpu_shell_access.kvm
            )
        self.backend_access = access
        self.timeout = timeout
        self.ready = False
        self.program_deadline = None
        for feature, requested in (
            ("network", access.network),
            ("gpu", access.gpu_uuid),
            ("kvm", access.kvm),
        ):
            if requested and not getattr(self.capabilities, feature):
                raise ValueError(f"Sandbox does not support {feature}")

    def start(self, modules):
        self.backend.start(self.workdir, self.backend_access)
        self.ready = True

    def close(self):
        self.ready = False
        self.backend.close()

    def program(self, code, limits, dispatch, cancelled):
        if not self.ready or not self.capabilities.programmatic or self.program_deadline is not None:
            raise AgentError("Program sandbox unavailable")
        limits = replace(limits, timeout_seconds=min(self.timeout, limits.timeout_seconds))
        self.program_deadline = monotonic() + limits.timeout_seconds
        try:
            return self.backend.program(code, limits, dispatch, cancelled)
        except (OSError, ValueError):
            return {
                "status": "failed",
                "error": "Program sandbox failed. Inspect workspace before retrying.",
                "effects_may_have_occurred": True,
            }
        finally:
            self.program_deadline = None

    def _time_left(self):
        if self.program_deadline is None:
            return self.timeout
        remaining = self.program_deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Program deadline reached")
        return min(self.timeout, remaining)

    def run(self, command, *, timeout=None, gpu=False, kvm=False, network=None):
        if network is not None and type(network) is not bool:
            raise ValueError("Invalid network permission")
        if network and not self.access.network:
            raise ValueError("Network access not granted")
        return self._run(self.access, command, timeout, gpu, kvm, network)

    def run_gpu_shell(self, command, *, timeout=None, gpu=False, kvm=False):
        if self.gpu_shell_access is None:
            raise ValueError("GPU Shell is disabled")
        return self._run(self.gpu_shell_access, command, timeout, gpu, kvm)

    def _run(self, access, command, timeout, gpu, kvm, network=None):
        if not self.ready:
            raise AgentError("Sandbox unavailable")
        if gpu and not access.gpu_uuid:
            raise ValueError("GPU access not granted")
        if kvm and not access.kvm:
            raise ValueError("KVM access not granted")
        if timeout is not None and (type(timeout) is not int or timeout < 1):
            raise ValueError("Invalid command timeout")
        # Only pass a new keyword when the caller must narrow a networked profile.
        scope = {"network": False} if access.network and network is False else {}
        return self.backend.run(
            command, timeout=min(timeout or self.timeout, self._time_left()), gpu=gpu, kvm=kvm, **scope
        )

    def workspace(self, name, args):
        if not self.ready or not self.capabilities.workspace_tools:
            raise AgentError("Workspace tools unavailable")
        try:
            return self.backend.workspace(name, args, self._time_left())
        except (OSError, ValueError) as exc:
            return {"error": str(exc)[:500]}

    def office(self, name, args):
        if not self.ready or not self.capabilities.office:
            raise AgentError("Office sandbox unavailable")
        return self.backend.office(name, args, self._time_left())

    def open_gui(self):
        if not self.ready or not self.capabilities.gui:
            raise AgentError("Private GUI unavailable")
        return self.backend.open_gui()

    def read_file(self, path, limit):
        if not self.ready or not self.capabilities.read_files:
            raise AgentError("Workspace file reading unavailable")
        if type(limit) is not int or limit < 1:
            raise ValueError("Invalid file size limit")
        return self.backend.read_file(path, limit)

    def process(self, operation, arguments):
        if not self.ready or not self.capabilities.processes:
            raise AgentError("Sandbox processes unavailable")
        _, values = validate_process_action(dict(arguments, action=operation))
        for feature in ("network", "kvm"):
            if values.get(feature) and not getattr(self.access, feature):
                return {"error": f"process_{feature}_not_granted"}
        return self.backend.process(operation, values)
