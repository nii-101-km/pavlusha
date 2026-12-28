"""Sandboxed foreground commands with explicit GPU and model lifetime choices."""

import re
from dataclasses import replace

from pavcore import ToolModule
from pavcore.tools import TEXT, Outcome, declare

from ..services.results import admit_shell_result


def gpu_access(access, settings):
    if not isinstance(settings, dict) or settings.keys() - {"gpu_uuid", "allow_kvm"}:
        raise ValueError("Invalid gpu_shell settings")
    uuid = settings.get("gpu_uuid", access.gpu_uuid)
    if uuid is not None or "gpu_uuid" in settings:
        if not isinstance(uuid, str) or not re.fullmatch(
            r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", uuid
        ):
            raise ValueError("gpu_uuid must be a full NVIDIA GPU UUID")
        if access.gpu_uuid and access.gpu_uuid != uuid:
            raise ValueError("Conflicting GPU UUIDs")
    kvm = settings.get("allow_kvm", access.kvm)
    if type(kvm) is not bool:
        raise ValueError("allow_kvm must be boolean")
    return replace(access, gpu_uuid=uuid, kvm=kvm)


class GpuShell(ToolModule):
    system_instructions = (
        "Check available GPU memory before launching a job. A failed command may still have "
        "changed files."
    )

    requires = (*ToolModule.requires, "sandbox")

    def __init__(self, access, managed):
        props = {"command": TEXT, "timeout": {"type": "integer", "minimum": 1}}
        if access.kvm:
            props["kvm"] = {"type": "boolean"}
        tools = []
        if access.gpu_uuid:
            tools.append(
                declare(
                    "shell_gpu",
                    f"Run a sandboxed command on {access.gpu_uuid} while keeping the model loaded.",
                    dict(props),
                    ("command",),
                    self.on_gpu,
                )
            )
            props["gpu"] = {"type": "boolean"}
        if managed:
            self.requires = (*self.requires, "model_server")
            tools.append(
                declare(
                    "shell_released",
                    "Temporarily unload the local model, run a sandboxed command and restore the model."
                    + (" Set gpu=true to access the selected GPU." if access.gpu_uuid else ""),
                    props,
                    ("command",),
                    self.released,
                )
            )
        if not tools:
            raise ValueError("gpu_shell requires a managed llama-server or a GPU UUID")
        super().__init__("gpu_shell", tools)

    def start(self, modules):
        self.sandbox = modules["sandbox"]
        self.server = modules.get("model_server")

    def run(self, **args):
        try:
            result = self.sandbox.run_gpu_shell(**args)
        except (OSError, ValueError) as exc:
            return Outcome({"error": str(exc)})
        return Outcome(admit_shell_result(result, 24000))

    def on_gpu(self, args, ctx):
        return self.run(gpu=True, **args)

    def released(self, args, ctx):
        with self.server.released():
            return self.run(**args)
