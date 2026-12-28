from pavcore import ToolModule
from pavcore.tools import Outcome, declare

from ..services.results import admit_shell_result


class Shell(ToolModule):
    requires = (*ToolModule.requires, "sandbox")

    def __init__(self, capabilities, access):
        props = {"command": {"type": "string", "minLength": 1},
                 "timeout": {"type": "integer", "minimum": 1}}
        if access.gpu_uuid:
            props["gpu"] = {"type": "boolean"}
        if access.kvm:
            props["kvm"] = {"type": "boolean"}
        if capabilities.shell == "Bash":
            self.system_instructions = "For Python commands, use python3 by default; python may be unavailable."
        else:
            self.system_instructions = f"Use {capabilities.shell} syntax in {capabilities.workspace}."
        if access.kvm:
            self.system_instructions += (
                " Request kvm=true for /dev/kvm access. Its absence without that flag does not "
                "indicate whether KVM is available."
            )
        if access.gpu_uuid:
            self.system_instructions += " Request gpu=true to access the selected GPU."
        description = (
            f"Run one bounded foreground shell command in {capabilities.workspace}. "
            f"Files in {capabilities.workspace} persist; each command starts fresh processes. "
            "Verify changes and inspect errors."
        )
        super().__init__("shell", [declare("shell", description, props, ("command",), self.execute, programmatic=True)])

    def start(self, modules):
        self.sandbox = modules["sandbox"]

    def execute(self, args, ctx):
        try:
            result = self.sandbox.run(**args)
        except (OSError, ValueError) as exc:
            return Outcome({"error": str(exc)})
        return Outcome(admit_shell_result(result, 24000))
