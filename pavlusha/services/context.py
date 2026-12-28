"""A bounded model view over the complete PavCore journal."""

import json
from dataclasses import replace

from pavcore import FullContext, Generate, Generation
from pavcore.model_backend import ProviderContextOverflow, WorkerStreamInterrupted
from pavcore.types import AgentError, OutputLimitReached

from .recovery import rejection, stream_broke

from .collaboration import InterruptibleModel, PartnerNudge
from .reasoning_loop import RepeatedReasoning


class WorkingContext(FullContext):
    """Keep the original request and user decisions outside the disposable suffix."""

    def __init__(self, task, *, context_tokens, history_high, project, history_context_high=0.85):
        if any(type(n) is not int or n < 1 for n in (context_tokens, history_high)):
            raise ValueError("Context capacity and history threshold must be positive")
        if type(history_context_high) not in (int, float) or not 0 < history_context_high < 1:
            raise ValueError("history_context_high must be between zero and one")
        self.high = history_context_high
        self.skip = 0
        self.pending_window = None
        self.task = task
        self.capacity = context_tokens
        self.history_high = history_high
        self.project = project
        self.after = self.latest = self.boundary = 0
        self.context_start = 0
        self.generation = 0
        self.reason = None
        self.omit_map = False
        self._prefix = None
        self.last_action = None
        self.decisions = []
        self.pending_question = None
        self.notice = None

    def start(self, modules):
        self.prefix_sources = tuple(m for m in modules.values() if hasattr(m, "context_prefix"))
        self.repetition = modules.get("repetition")
        self.tokens = modules.get("token_window")
        self.recent = modules.get("recent_messages")
        self.observations = modules.get("observations")

    def _render(self, record):
        # Omit only the duplicated action/result pair, never its user input.
        number = record["turn_id"]
        if (
            self.repetition
            and number in self.repetition.omitted
            and not (self.observations and self.observations.has_history(number))
            and not (self.skip and number == self.after + 1)
        ):
            return [dict(role="user", content=record["user"])] if record.get("user") is not None else []
        if self.tokens and record["turn_id"] <= self.boundary:
            # Only visible message text was budgeted, never private reasoning.
            start = self.skip if record["turn_id"] == self.after + 1 else 0
            messages = [dict(m) for m in record["messages"][start:]]
        else:
            messages = super()._render(record)
        # In simple mode the boundary may itself be the just-completed
        # view_image. It must reach the next request, even with a one-turn limit.
        first_visible = self.boundary + int(self.project or self.omit_map)
        if self.observations and record["turn_id"] >= first_visible:
            messages.extend(self.observations.history(record["turn_id"]))
        return messages

    def committed(self, turn):
        number = self.latest = turn["turn_id"]
        action = turn.get("action") or {}
        name = action.get("action")
        user = turn.get("user")
        if self.context_start and number == self.context_start + 1 and user is not None:
            self.task = user
        if user is not None and (self.pending_question or user != self.task):
            self.decisions.append((number, self.pending_question, user))
        if user is not None:
            self.pending_question = None
        if not name:
            return
        result = turn["result"]
        value = result["value"]
        if result.get("paused"):
            self.pending_question = result["summary"]
        self.last_action = (name, value.get("exit_code"), value.get("status"), bool(value.get("error")))
        if result.get("finished"):
            return
        if name == "project_review_complete":
            if value.get("status") == "accepted" and self.reason:
                self.compact(self.reason)
            return
        if name == "project_init":
            return
        prompt = (turn.get("response") or {}).get("prompt_tokens")
        if prompt is not None and prompt >= self.capacity * self.high:
            self.reason = "context_high"
        elif number - self.boundary >= self.history_high:
            self.reason = "history_high"
        if self.reason and not self.project:
            self.compact(self.reason)

    def _new_epoch(self):
        self.generation += 1
        self._prefix = None
        if self.repetition:
            self.repetition.reset(self.latest)

    def reset(self):
        self._new_epoch()
        self.after = self.boundary = self.latest
        self.skip = 0
        self.pending_window = None
        self.omit_map = False
        self.reason = None
        self.notice = None
        self.decisions = []
        self.last_action = None
        self.context_start = self.latest

    def compact(self, reason):
        self._new_epoch()
        emergency = reason == "provider_overflow"
        # Keep whole turns only. Even for a small threshold retire at least one.
        retain = 0 if emergency else min(3, self.history_high // 2, max(0, self.latest - self.after - 1))
        if (
            not emergency
            and not self.project
            and self.observations
            and self.observations.has_history(self.latest)
        ):
            retain = max(1, retain)
        self.skip = 0
        self.pending_window = None
        if not emergency and self.recent:
            retain = self.recent.retained(self.latest - self.boundary)
        if not emergency and self.tokens:
            # Commit the action before contacting a fallible remote tokenizer.
            self.pending_window = self.boundary
            retain = 0
        self.after = self.latest - retain
        self.boundary = self.latest
        self.reason = None
        self.omit_map = emergency
        self.notice = dict(reason=reason, through=self.after, retained=retain)

    def select_messages(self, history):
        self.after, self.skip, count = self.tokens.choose(history, self.pending_window)
        self.pending_window = None
        self.notice.update(
            through=self.after,
            retained=self.latest - self.after,
            skipped_messages=self.skip,
            content_tokens=count,
        )

    def recover(self):
        if self.latest <= self.after and self.omit_map:
            return False
        if not self.latest and not self.project:
            return False
        self.compact("provider_overflow")
        return True

    def snapshot(self):
        data = dict(after=self.after, boundary=self.boundary, omit_map=self.omit_map, review=self.reason)
        data["generation"] = self.generation
        if self.tokens:
            data.update(skip=self.skip, pending_window=self.pending_window)
            if self.pending_window is not None:
                data["reset_reason"] = self.notice["reason"]
        return data

    def restore_window(self, data, history):
        if not isinstance(data, dict):
            raise AgentError("Invalid working context snapshot")
        after, boundary, omit = data.get("after"), data.get("boundary"), data.get("omit_map")
        if (
            type(after) is not int
            or type(boundary) is not int
            or type(omit) is not bool
            or data.get("review") not in (None, "context_high", "history_high")
            or not 0 <= after <= boundary <= self.latest
        ):
            raise AgentError("Invalid working context cursor")
        self.generation = data.get("generation", self.generation)
        if type(self.generation) is not int or self.generation < 0:
            raise AgentError("Invalid working context generation")
        self.skip = data.get("skip", 0)
        self.pending_window = data.get("pending_window")
        if (
            type(self.skip) is not int
            or self.skip < 0
            or (
                self.skip
                and (
                    not self.tokens
                    or after >= boundary
                    or after >= len(history)
                    or self.skip >= len(history[after]["messages"])
                )
            )
        ):
            raise AgentError("Invalid message cursor or missing token_window")
        if self.pending_window is not None and (
            not self.tokens
            or type(self.pending_window) is not int
            or not self.context_start <= self.pending_window < boundary == after == self.latest
            or data.get("reset_reason") not in ("context_high", "history_high")
        ):
            raise AgentError("Invalid pending token_window or missing module")
        self.after, self.boundary, self.omit_map = after, boundary, omit
        if self.repetition:
            self.repetition.reset(boundary)
        self.reason = data.get("review")
        self._prefix = None
        self.notice = dict(reason=data["reset_reason"]) if self.pending_window is not None else None

    def _module_prefix(self):
        # Freeze text only. Never promote module data to system instructions.
        if self._prefix is None:
            texts = []
            for module in self.prefix_sources:
                for message in module.context_prefix():
                    if (not isinstance(message, dict) or message.get("role") != "user"
                            or not isinstance(message.get("content"), str)
                            or set(message) != {"role", "content"}):
                        raise TypeError(f"{module.name}.context_prefix must yield text user messages")
                    texts.append(message["content"])
            self._prefix = tuple(texts)
        return [{"role": "user", "content": text} for text in self._prefix]

    def build(self, instructions, user, read, request_start):
        if self.context_start and self.latest == self.context_start and user is not None:
            self.task = user
        if self.boundary == self.context_start or (not self.after and not self.skip):
            messages = super().build(instructions, user, read, request_start)
            # The first user message is normally the task itself. A manual reset
            # can instead leave just a new user request and no history.
            start = int(bool(messages) and messages[0]["role"] == "system")
            if start < len(messages) and messages[start]["role"] == "user":
                start += 1
            messages[start:start] = self._module_prefix()
            return messages
        messages = [
            {"role": "system", "content": "\n\n".join(filter(None, instructions))},
            {"role": "user", "content": self.task},
            *self._module_prefix(),
        ]
        for number, question, answer in self.decisions:
            if number <= self.after + bool(self.skip):
                if question:
                    messages.append({"role": "assistant", "content": question})
                messages.append({"role": "user", "content": answer})
        notice = (
            f"Earlier history through turn {self.after} omitted. Completed actions still "
            "have effects. Inspect current files before repeating work."
        )
        if self.skip:
            notice += f" First {self.skip} messages of turn {self.after + 1} omitted."
        if self.after == self.latest and self.last_action:
            name, code, status, error = self.last_action
            notice += " Last recorded action: " + json.dumps(
                dict(action=name, exit_code=code, status=status, error=error), ensure_ascii=False
            )
        messages.append({"role": "user", "content": notice})
        # A fresh view_image attachment lives outside the text token budget.
        if self.observations and not self.project and not self.omit_map and self.after == self.boundary:
            messages.extend(self.observations.history(self.boundary))
        for turn in read(self.after):
            messages.extend(self._render(turn))
        if user is not None and (user != self.task or self.pending_question):
            messages.append({"role": "user", "content": user})
        return messages


class ClassicGeneration(Generation):
    """Only retry a rejected model request. Never retry an action."""

    def start(self, modules):
        super().start(modules)
        self.window = modules["context"]
        self.journal = modules["journal"]
        self.project_state = modules.get("project_state")

        self.guard = modules.get("reasoning_guard")
        if self.guard:
            self.model = self.guard
        if "mailbox" in modules:
            self.model = InterruptibleModel(self.model, modules["mailbox"])

    def _generate(self, decision, incoming, observe, cancelled, request_start):
        controller = self.session.pause_controller

        def interrupted():
            return controller.should_cancel() or bool(cancelled and cancelled())

        return super()._generate(
            decision, incoming, observe, interrupted if controller else cancelled, request_start
        )

    def on_event(self, event):
        if not isinstance(event, Generate):
            return
        if self.guard:
            self.guard.interruptions = 0
        self.recovery.used = False
        self.session.last_generation = event
        nudges = 0
        recovered = False
        while True:
            if self.session._state["pending"] is not None:
                raise AgentError("Uncertain pending action; refusing generation")
            self.session.check_pause()
            if self.window.pending_window is not None:
                self.session._storage_failed = True
                self.journal.resolve_window()
                self.session._storage_failed = False
            self.report_window()
            try:
                result = super().on_event(event)
            except WorkerStreamInterrupted:
                controller = self.session.pause_controller
                cancelled = self.session.cancelled
                if not controller or not controller.should_cancel() or (cancelled and cancelled()):
                    raise
                continue
            except PartnerNudge:
                nudges += 1
                if nudges > 3:
                    raise AgentError("Too many partner interruptions during one turn")
                continue
            except RepeatedReasoning:
                if not self.guard or not self.guard.interruptions:
                    raise
                continue
            except ProviderContextOverflow:
                if recovered:
                    raise
                if self.project_state is not None and not self.project_state.recover_overflow():
                    raise
                if not self.window.recover():
                    raise
                self.session._advance_context(start=self.session._state["context_start"])
                recovered = True
                continue
            except AgentError as error:
                if not event.structured or self.recovery.used:
                    raise
                if isinstance(error, OutputLimitReached):
                    reason = "length"
                elif stream_broke(error):
                    reason = "stream_interrupted"
                else:
                    raise
            else:
                if not event.structured:
                    return result
                reason = rejection(self.session.response, self.session.view, self.actions.available)
                if not reason:
                    return result
                self.session.response = self.session.view = None
                if self.recovery.used:
                    raise AgentError(f"Rejected model response ({reason}); no action executed")

            self.recovery.used = True
            if self.session.observe:
                self.session.observe("generation_retry", {"reason": reason})
            event = replace(event, instruction=event.instruction + (
                f" Previous response discarded ({reason}). No action was executed. "
                "Return one complete, available JSON action. Use real tool results "
                "to verify work before finish. Never simulate calls in reasoning."
            ))

    def report_window(self):
        if self.window.notice and self.session.observe:
            self.session.observe("context_compacted", self.window.notice.copy())
        self.window.notice = None
