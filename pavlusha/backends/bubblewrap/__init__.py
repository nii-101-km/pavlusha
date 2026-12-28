"""Linux sandbox. All subprocesses run under bubblewrap."""
import os
import shutil
import stat
from pathlib import Path
from tempfile import TemporaryDirectory

from pavcore.types import AgentError

from ...services.sandbox import Capabilities
from .processes import ProcessManager
from .runner import run_office, run_shell, run_workspace


class Bubblewrap:
    capabilities = Capabilities("Bash", "/work", processes=True, network=True, gpu=True, kvm=True, read_files=True, gui=True, office=True,
                                workspace_tools=True, programmatic=True)

    def __init__(self):
        self.manager = None
        self.temp = None

    def start(self, workdir, access):
        if not shutil.which("bwrap"):
            raise AgentError("bubblewrap is required. Host execution disabled.")
        # Wheels can strip execute bits. Never chmod installed files or
        # run a helper provided by the writable workspace.
        self.temp = TemporaryDirectory(prefix="pavlusha-tools-")
        self.helper = Path(self.temp.name) / "workspace_tools.py"
        shutil.copyfile(Path(__file__).with_name("workspace_tools.py"), self.helper)
        self.helper.chmod(0o555)
        self.workdir = workdir
        self.access = access

    def run(self, command, *, timeout, gpu, kvm, network=None):
        return run_shell(self.workdir, command, network=self.access.network and network is not False, timeout=timeout, helper=self.helper,
                         gpu=gpu, gpu_uuid=self.access.gpu_uuid if gpu else None, kvm=kvm)

    def program(self, code, limits, dispatch, cancelled):
        from .programmatic import ProgramRunner
        return ProgramRunner(limits, dispatch, cancelled).run(self.workdir, self.helper, code)

    def workspace(self, name, args, timeout):
        return run_workspace(self.workdir, self.helper, name, args, timeout, self.access.drawio_executable)

    def office(self, name, args, timeout):
        return run_office(self.workdir, self.helper, name, args, timeout)

    def open_gui(self):
        from .gui import GuiRuntime
        return GuiRuntime(self.workdir, Path(self.temp.name), network_allowed=self.access.gui_network,
                          helper=self.helper)

    def read_file(self, path, limit):
        # Pin every directory before descending. A background command may
        # replace workspace paths while the controller is reading.
        relative = Path(path)
        if relative.is_absolute():
            relative = relative.relative_to(self.capabilities.workspace)
        if not relative.parts or ".." in relative.parts:
            raise ValueError("Expected a file inside the workspace")
        flags = os.O_RDONLY | os.O_NOFOLLOW
        directory = os.open(self.workdir, flags | os.O_DIRECTORY)
        try:
            for part in relative.parts[:-1]:
                child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
                os.close(directory)
                directory = child
            fd = os.open(relative.name, flags | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Expected a regular file")
            if info.st_size > limit:
                raise ValueError("File exceeds size limit")
            with os.fdopen(fd, "rb", closefd=False) as handle:
                data = handle.read(limit + 1)
            if len(data) > limit:
                raise ValueError("File exceeds size limit")
            return data
        finally:
            os.close(fd)

    def process(self, operation, arguments):
        if self.manager is None:
            self.manager = ProcessManager(self.workdir, helper=self.helper, allow_network=self.access.network,
                                          allow_kvm=self.access.kvm)
        return self.manager.call(operation, arguments)

    def close(self):
        try:
            if self.manager is not None:
                self.manager.close()
        finally:
            if self.temp is not None:
                self.temp.cleanup()
