"""Linux sandbox. All subprocesses run under bubblewrap."""
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from pavcore.types import AgentError

from ...services.sandbox import Capabilities
from .processes import ProcessManager
from .selected_reader import read_at, read_selected
from .runner import run_office, run_shell, run_workspace


class Bubblewrap:
    capabilities = Capabilities("Bash", "/work", processes=True, network=True, gpu=True, kvm=True, read_files=True, gui=True, office=True,
                                workspace_tools=True, programmatic=True)

    def __init__(self, *, folder_plan=None):
        if folder_plan is not None:
            from .folders import BoundFolderPlan
            if type(folder_plan) is not BoundFolderPlan:
                raise ValueError("folder_plan must be a BoundFolderPlan")
        self._folder_plan = folder_plan
        self.manager = None
        self.temp = None

    @property
    def folder_plan(self):
        return self._folder_plan

    def start(self, workdir, access):
        if self._folder_plan is not None:
            if Path(self._folder_plan.root) != Path(workdir):
                raise ValueError("Folder plan does not match workspace")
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
                         gpu=gpu, gpu_uuid=self.access.gpu_uuid if gpu else None, kvm=kvm, folder_plan=self._folder_plan)

    def program(self, code, limits, dispatch, cancelled):
        from .programmatic import ProgramRunner
        return ProgramRunner(limits, dispatch, cancelled).run(self.workdir, self.helper, code, folder_plan=self._folder_plan)

    def workspace(self, name, args, timeout):
        return run_workspace(self.workdir, self.helper, name, args, timeout, self.access.drawio_executable, folder_plan=self._folder_plan)

    def office(self, name, args, timeout):
        return run_office(self.workdir, self.helper, name, args, timeout, folder_plan=self._folder_plan)

    def open_gui(self):
        from .gui import GuiRuntime
        return GuiRuntime(self.workdir, Path(self.temp.name), network_allowed=self.access.gui_network,
                          helper=self.helper, folder_plan=self._folder_plan)

    def read_file(self, path, limit):
        if self._folder_plan is not None:
            return read_selected(self._folder_plan, path, limit)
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
            return read_at(directory, relative.parts, limit)
        finally:
            os.close(directory)

    def process(self, operation, arguments):
        if self.manager is None:
            self.manager = ProcessManager(self.workdir, helper=self.helper, allow_network=self.access.network,
                                          allow_kvm=self.access.kvm, folder_plan=self._folder_plan)
        return self.manager.call(operation, arguments)

    def close(self):
        try:
            if self.manager is not None:
                self.manager.close()
        finally:
            if self.temp is not None:
                self.temp.cleanup()
