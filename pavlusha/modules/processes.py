"""Only the four declared operations are visible to the model."""
from pavcore import ToolModule
from pavcore.tools import Outcome, declare
from pavcore.types import AgentError, ProcessCleanupError

class Processes(ToolModule):
    system_instructions = (
        "Keep the returned process ID. Check readiness before use and stop processes when "
        "finished."
    )

    requires = (*ToolModule.requires, "sandbox")

    def __init__(self, capabilities):
        text = {"type": "string", "minLength": 1}
        identity = {"process_id": text}
        start = {"command": text,
                 "lifetime_seconds": {"type": "integer", "minimum": 1, "maximum": 86400}}
        if capabilities.network:
            start["network"] = {"type": "boolean"}
        if capabilities.kvm:
            start["kvm"] = {"type": "boolean"}
        logs = dict(identity, limit={"type": "integer", "minimum": 1, "maximum": 16000})
        specs = [
            ("process_start", "Start a sandboxed foreground command across turns. Check readiness.", start),
            ("process_logs", "Read recent process output.", logs),
            ("process_status", "Check an owned process.", identity),
            ("process_stop", "Stop an owned process.", identity),
        ]
        super().__init__("processes", [
            declare(name, desc, props, ("command" if name == "process_start" else "process_id",),
                    lambda args, ctx, kind=name: self.execute(kind, args))
            for name, desc, props in specs])

    def start(self, modules):
        self.service = modules["sandbox"]

    def execute(self, kind, args):
        try:
            return Outcome(self.service.process(kind, args))
        except ProcessCleanupError:
            raise
        except (AgentError, ValueError, OSError) as exc:
            return Outcome({"error": str(exc)})
