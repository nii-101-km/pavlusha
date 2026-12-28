"""Restrict each model request and dispatch to the same set of tools."""

from dataclasses import asdict, replace

from pavcore import Actions, Begin, Generate, Module, Session, TaskLoop, ToolModule
from pavcore.loops import Invoke, Result
from pavcore.tools import TurnView
from pavcore.types import AgentError

from .observations import ObservationView
from .operation_loop import OperationLoopDetector
from .signals import PauseExit
from .tool_scope import scoped_tools


class _DiscardAction(Exception):
    """Urgent pause at the last boundary before durable dispatch."""


class JournalSession(Session):
    pause_controller = None

    requires = (*Session.requires, "journal")

    def start(self, modules):
        super().start(modules)
        self.journal = modules["journal"]
        if self.journal.resume:
            self.journal.replay()
        self.new_session = not self.journal.resume

    def on_event(self, event):
        result = super().on_event(event)
        if isinstance(event, Begin) and self.journal.pause is not None:
            self.incoming = self.journal.pause["incoming"]
        if isinstance(event, Begin) and self.new_session:
            # Even an interrupted first request should leave a resumable session.
            self._publish(self._state, "session_started")
            self.new_session = False
        return result

    def _publish(self, state, boundary, turn=None):
        if (
            boundary == "before_action"
            and self.pause_controller
            and self.pause_controller.should_cancel()
        ):
            raise _DiscardAction
        # The completed action belongs to the old epoch. Persist its result
        # and the next window together, before publishing to listeners.
        if turn is not None and self.journal.window is not None:
            self._storage_failed = True
            window = self.journal.window
            window.committed(asdict(turn))
            if window.generation == state["context_epoch"] + 1:
                state = self._next_context(state, start=state["context_start"])
        super()._publish(state, boundary, turn)

    def check_pause(self):
        controller = self.pause_controller
        waiting = self.journal.pause and self.journal.pause["waiting"]
        if not controller:
            if waiting:
                raise AgentError("Pending pause. Resume in an interactive terminal.")
            return
        if not controller.take_pending() and not waiting:
            return
        self.journal.pause = dict(waiting=True, incoming=self.incoming)
        self._publish(self._state, "paused")
        correction = controller.prompt_pause()
        if correction is None:
            raise PauseExit
        if correction.strip():
            self.incoming = f"{self.incoming}\n\n{correction}" if self.incoming else correction
        self.journal.pause = dict(waiting=False, incoming=self.incoming)
        self._publish(self._state, "pause_answered")

    @property
    def session_id(self):
        return self._state["session_id"]

    def chat(self, kernel, text, observe, cancelled):
        console = kernel.modules.get("live_console")
        if console is None:
            return super().chat(kernel, text, observe, cancelled)

        def broadcast(event, data):
            console.observe(event, data)
            if observe:
                observe(event, data)

        return super().chat(kernel, text, broadcast, cancelled)


class ClassicTaskLoop(TaskLoop):
    """Keep the task protocol in the application, including on retries."""

    def step(self, event):
        decision = super().step(event)
        if isinstance(decision, Generate):
            return replace(decision, instruction=(
                "You are an autonomous assistant. Follow the task and available module instructions.\n"
                "Reply with exactly one complete JSON action from the current response schema.\n"
                "Use observations and tool results as evidence; do not claim an unverified outcome."
            ))
        return decision


def module_instructions(modules, tools):
    """Use only the final turn's declarations, including replacements by filters."""
    visible = {tool.name: tool for tool in tools}
    names = frozenset(visible)
    for module in modules:
        active = []
        if isinstance(module, ToolModule):
            active = [visible[t.name] for t in module.tools if t.name in visible]
            if module.tools and not active:
                continue
        guidance = getattr(module, "system_instructions", "")
        if callable(guidance):
            guidance = guidance(names)
        if not isinstance(guidance, str):
            raise TypeError(f"{module.name}.system_instructions must provide a string")
        if guidance.strip():
            label = getattr(module, "prompt_name", module.name)
            yield f"MODULE {label}:\n{guidance.strip()}"
        for tool in active:
            yield f"ACTION {tool.name}: {tool.description.strip()}"


class ClassicActions(Actions):
    def __init__(self, policy=None, *, allowed=None, recover_invalid_actions=False):
        super().__init__(policy, recover_invalid_actions=recover_invalid_actions)
        self.allowed = allowed

    def on_event(self, event):
        try:
            if (
                isinstance(event, Invoke)
                and self.session.pause_controller
                and self.session.pause_controller.should_cancel()
            ):
                raise _DiscardAction
            if isinstance(event, Invoke) and self._restricted(event.action):
                return self._reject(event.action)
            return super().on_event(event)
        except _DiscardAction:
            self.session.response = self.session.view = None
            return self.session.last_generation

    def _restricted(self, action):
        """A declared function that this turn does not allow."""
        view = self.session.view
        if view is None or type(action) is not dict:
            return False
        name = action.get("action")
        return any(t.name == name for t in self.available) and all(t.name != name for t in view.tools)

    def _reject(self, action):
        """Record the call without dispatching it, so the model can correct itself."""
        view = self.session.view
        if view is None:
            # Let reject() guard first (KernelError) instead of dereferencing
            # view.tools here; do not touch action['action'] either.
            return self.reject(action, "invalid_action",
                               "function is unavailable in this turn. Nothing was executed.")
        allowed = ", ".join(t.name for t in view.tools)
        return self.reject(
            action, "invalid_action",
            f"function is unavailable in this turn: {action['action']}. "
            f"Nothing was executed. Available now: {allowed}.")

    def start(self, modules):
        super().start(modules)
        self.observations = modules.get("observations")
        self.modules = tuple(modules.values())
        self.filters = [m.prepare_turn for m in modules.values() if hasattr(m, "prepare_turn")]
        self.restrictions = [m.restrict_turn for m in self.modules if hasattr(m, "restrict_turn")]
        self.available = tuple(
            tool for m in modules.values() if isinstance(m, ToolModule) for tool in m.tools
        )

    def prepare(self, structured, instructions, options):
        tools = scoped_tools(self.available, self.allowed)
        messages = []
        for prepare in self.filters:
            tools = scoped_tools(prepare(tools, messages), self.allowed)
        # Temporary restrictions affect dispatch and the request tail only.
        advertised = tools
        guidance = tuple(module_instructions(self.modules, advertised))
        for restrict in self.restrictions:
            tools = scoped_tools(restrict(tools, messages), self.allowed)
        if not tools:
            raise AgentError("No callable functions in this turn")
        if self.observations:
            view = ObservationView(tools, guidance, messages=tuple(messages), store=self.observations)
        else:
            view = TurnView(tools, guidance, messages=tuple(messages))
        instructions.extend(view.system_instructions)
        if structured:
            options["response_format"] = TurnView(advertised).response_format()
        return view


class Repetition(Module):
    name = "repetition"

    def __init__(self):
        self.detector = OperationLoopDetector()
        self.omitted = set()
        self.notice = None
        self.boundary = 0

    def reset(self, boundary):
        self.boundary = boundary
        self.detector.clear()
        self.omitted.clear()
        self.notice = None

    def committed(self, turn):
        if turn["turn_id"] <= self.boundary:
            return
        self.notice = None
        action = turn.get("action")
        result = turn.get("result") or {}
        if turn.get("user") is not None:
            self.detector.clear()
        if (
            not action
            or result.get("paused")
            or result.get("finished")
            or (
                action["action"] in ("project_init", "project_review_complete")
                and result["value"].get("error") != "invalid_action"
            )
        ):
            self.detector.clear()
            return
        value = result["value"]
        match = self.detector.feed(action["action"], action, value, step=turn["turn_id"])
        if not match:
            return
        self.omitted.update(match.steps[: -match.cycle_length])
        observed = value.get("stderr") or value.get("stdout") or value.get("error")
        self.notice = f"Repeated action/result cycle detected ({match.cycle_length} actions, repeated three times)."
        if value.get("exit_code") is not None:
            self.notice += f" Exit code: {value['exit_code']}."
        if observed:
            self.notice += f" Last observed output or error: {str(observed)[-700:]}"
        self.notice += (
            " The file state has not been checked by the detector. Change approach and verify progress."
        )

    def prepare_turn(self, tools, messages):
        if self.notice:
            messages.append(dict(role="user", content=self.notice))
        return tools
