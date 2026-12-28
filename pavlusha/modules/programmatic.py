"""One program is one PavCore action, including all synchronous nested calls."""

import json

from pavcore import ToolModule
from pavcore.tools import TEXT, Outcome, declare
from pavcore.types import AgentError

from ..services.programmatic import ProgramLimits


class Programmatic(ToolModule):
    system_instructions = (
        "Check nested call results and errors before writing files. Inspect existing outputs "
        "before retrying a failed program."
    )

    requires = (*ToolModule.requires, "sandbox")

    def __init__(self, *, allowed_tools=(), timeout_seconds=60, max_calls=20, output_limit=8000):
        if (
            not isinstance(allowed_tools, (list, tuple))
            or any(not isinstance(n, str) or not n.isidentifier() for n in allowed_tools)
            or len(set(allowed_tools)) != len(allowed_tools)
        ):
            raise ValueError("Choose distinct tool names for programmatic calls")
        self.allowed = frozenset(allowed_tools)
        self.limits = ProgramLimits(timeout_seconds, max_calls, output_limit)
        names = ", ".join(sorted(self.allowed)) or "(none)"
        super().__init__(
            "programmatic",
            [
                declare(
                    "execute_program",
                    "Run Python 3 with workspace write access and no direct network. "
                    'Use from pavlusha_tools import call, then call("tool_name", argument=value) for a result dict. Use keyword arguments only after the name. '
                    f"Allowed tools: {names}. Limit {max_calls} calls, up to {timeout_seconds} seconds, "
                    f"{output_limit} output bytes. Check results and print a concise summary. Changes persist on failure.",
                    {"code": dict(TEXT, maxLength=32000)},
                    ("code",),
                    self.execute,
                    accepts_tool_calls=True,
                )
            ],
        )

    def start(self, modules):
        self.sandbox = modules["sandbox"]
        eligible = {
            tool.name
            for module in modules.values()
            if isinstance(module, ToolModule)
            for tool in module.tools
            if tool.programmatic and not tool.accepts_tool_calls and not tool.execution.release_model
        }
        invalid = self.allowed - eligible
        if invalid:
            raise ValueError("Unavailable programmatic tools: " + ", ".join(sorted(invalid)))

    def prepare_turn(self, tools, messages):
        # A structured decoder constrains the outer action, not Python inside its code string.
        if self.tools[0] in tools and self.allowed:
            schemas = {tool.name: tool.arguments for tool in tools if tool.name in self.allowed}
            messages.append(
                dict(
                    role="user",
                    content=(
                        "For execute_program use the following exact keyword schemas with call(name, **kwargs). "
                        "Check tool results, including errors and output types, before writing files. "
                        + json.dumps(schemas, ensure_ascii=False, separators=(",", ":"))
                    ),
                )
            )
        return tools

    def execute(self, args, context):
        if context.call_tool is None:
            raise AgentError("Missing nested tool dispatcher")

        def dispatch(name, arguments):
            if name not in self.allowed or "action" in arguments:
                raise PermissionError("Tool unavailable")
            if name == "ods_create" and "edits" in arguments and "ods_edit" not in self.allowed:
                raise PermissionError("Initial cells require ods_edit permission")
            return context.call_tool({"action": name, **arguments})

        return Outcome(self.sandbox.program(args["code"], self.limits, dispatch, context.should_cancel))
