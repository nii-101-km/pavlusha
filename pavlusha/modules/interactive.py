from dataclasses import replace

from pavcore import ToolModule
from pavcore.tools import Control, Outcome, declare, finish_tool


def ask_user(args, ctx):
    question = args["question"].strip()
    if not question:
        return Outcome({"error": "A question is required"})
    return Outcome({"question": question}, (Control("pause", question),))


def interactive():
    module = ToolModule("interactive", [
        declare("ask_user", "Pause only when a user decision is required.",
                {"question": {"type": "string", "minLength": 1}}, ("question",), ask_user)])
    module.system_instructions = "Ask only for decisions that cannot be resolved from the task or workspace."
    return module


def completion():
    tool = replace(finish_tool(), description="Finish the task and report what was done and verified.")
    return ToolModule("completion", [tool])
