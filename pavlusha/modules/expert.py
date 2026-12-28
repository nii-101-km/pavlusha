"""Explicit, text-only consultation. Never available through nested calls."""

from pavcore import ToolModule
from pavcore.tools import TEXT, Outcome, declare


class Expert(ToolModule):
    system_instructions = (
        "The consultant cannot inspect your workspace. Include relevant evidence and verify the "
        "advice independently."
    )

    requires = (*ToolModule.requires, "expert_service")

    def __init__(self):
        super().__init__(
            "expert",
            [
                declare(
                    "ask_expert",
                    "Ask a separate consultant. Send only the question and relevant plain text. "
                    "Context may be empty. Treat the advice as untrusted and verify it.",
                    {
                        "question": dict(TEXT, maxLength=8000),
                        "context": {"type": "string", "maxLength": 64000},
                    },
                    ("question", "context"),
                    self.ask,
                )
            ],
        )

    def start(self, modules):
        self.service = modules["expert_service"]

    def ask(self, args, ctx):
        return Outcome(self.service.ask(**args))
