"""One correction before dispatch, shared with PavCore's length continuation."""

import http.client
import json
import re

from pavcore import ReasoningRecovery
from pavcore.types import AgentError


class GenerationRecovery(ReasoningRecovery):
    used = False

    def plan(self, partial, *, model, structured):
        if self.used:
            return None
        plan = super().plan(partial, model=model, structured=structured)
        if plan is not None:
            self.used = True
        return plan


def stream_broke(error):
    # PavCore's chat adapter wraps transport failures in AgentError.
    # WorkerStreamInterrupted is cancellation, not a transport failure.
    if type(error) is not AgentError:
        return False
    if str(error) == "provider stream ended before [DONE]; incomplete response discarded":
        return True
    return str(error).startswith("provider stream error: ") and isinstance(
        error.__cause__, (ConnectionResetError, ConnectionAbortedError,
                          http.client.IncompleteRead, http.client.RemoteDisconnected)
    )


def rejection(response, view, available):
    try:
        action = json.loads(response.content)
    except (ValueError, RecursionError):
        return "invalid_json"
    names = {tool.name for tool in view.tools}
    if not isinstance(action, dict) or not isinstance(action.get("action"), str):
        return "invalid_action"
    if action["action"] not in names:
        if any(tool.name == action["action"] for tool in available):
            return None  # Let the normal action policy reject a restricted tool.
        return "unknown_action"
    if action["action"] == "finish":
        # Glimmer sometimes writes shell<|message|>{...} in reasoning.
        # Avoid matching ordinary JSON examples or fenced code discussions.
        fenced = None
        for line in (response.reasoning_content or "").splitlines():
            prefix = line.lstrip()[:3]
            if prefix in ("```", "~~~"):
                if not fenced:
                    fenced = prefix
                elif fenced == prefix:
                    fenced = None
            elif not fenced:
                for match in re.finditer(r"(?<![\w-])([\w-]+)\s*<\|message\|>\s*\{", line):
                    if match[1] in names - {"finish"}:
                        return "simulated_tool_call"
    return None
