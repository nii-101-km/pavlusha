"""Project planning, review and completion rules for classic Pavlusha."""
import copy

from pavcore import ToolModule
from pavcore.tools import Control, Outcome
from pavcore.types import AgentError

from . import model
from .schema import declarations


class ProjectState(ToolModule):
    system_instructions = (
        "Keep the plan and work status current. Record evidence for completed work and resolve "
        "unfinished items before finishing."
    )

    def __init__(self, every=10):
        if every < 0:
            raise ValueError("Negative review interval")
        self.every = every
        self.project = model.empty_project_state()
        self.operations = 0
        self.handoff = ""
        self._checkpoint = None
        self._last_committed = 0
        self._recoveries = []
        super().__init__("project_state", declarations(self.invoke, combined_review=True).values())

    def start(self, modules):
        self.window = modules["context"]

    def _make_checkpoint(self, turn_number):
        self._checkpoint = {
            "turn_id": turn_number,
            "project": copy.deepcopy(self.project),
            "handoff": self.handoff,
            "operations": self.operations,
        }

    def committed(self, turn):
        self._last_committed = turn["turn_id"]
        action = (turn["action"] or {}).get("action")
        if action in ("project_init", "project_update", "project_review_complete"):
            value = turn["result"]["value"]
            if value.get("status") == "accepted":
                model.validate_persisted_project_state(value["project_state"])
                self.project = value["project_state"]
                self.handoff = value.get("handoff", self.handoff)
                if action in ("project_init", "project_review_complete"):
                    self._make_checkpoint(self._last_committed)
        elif action and action != "finish" and turn["result"]["value"].get("error") != "invalid_action":
            self.operations += 1

    def recover_overflow(self):
        checkpoint = self._checkpoint
        if not checkpoint or (self._recoveries and self._recoveries[-1] >= checkpoint["turn_id"]):
            return False
        self.project = copy.deepcopy(checkpoint["project"])
        self.handoff = checkpoint["handoff"]
        self.operations = checkpoint["operations"]
        # Mark the point of rollback, even when no work followed the review.
        self._recoveries.append(self._last_committed)
        return True

    def recovery_snapshot(self):
        return list(self._recoveries)

    def restore_recovery(self, data, history):
        if not isinstance(data, list) or any(type(n) is not int for n in data):
            raise AgentError("Invalid project recovery markers")
        marks = iter(data)
        mark = next(marks, None)
        for turn in history:
            self.committed(turn)
            if turn["turn_id"] == mark:
                if not self.recover_overflow():
                    raise AgentError("Missing or already recovered checkpoint")
                mark = next(marks, None)
        if mark is not None:
            raise AgentError("Invalid project recovery order or range")

    def context_prefix(self):
        if self.project["initialized"]:
            yield model.project_state_message(self.project)
        else:
            yield dict(role="user", content=(
                "PROJECT STATE: No plan was present at the start of this context. "
                "Use the subsequent project_init result and later updates in history as the current state."
            ))
        if self.handoff:
            yield model.handoff_message(self.handoff)

    def restrict_turn(self, tools, messages):
        review = model.review_due(self.project, operation_count=self.operations, every=self.every)
        reason = getattr(self.window, "reason", None) or ("periodic" if review else None)
        if not self.project["initialized"]:
            messages.append(model.project_state_message(self.project))
            required = "project_init"
        elif reason:
            messages.append(model.review_message(reason))
            required = "project_review_complete"
        else:
            return tuple(t for t in tools if t.name not in ("project_init", "project_review_complete"))
        messages.append(dict(role="user", content=(
            f"RESTRICTED MODE: Only these actions are currently available: {required}. "
            "Other actions will be rejected."
        )))
        return tuple(t for t in tools if t.name == required)

    def invoke(self, name, args):
        try:
            if name == "finish":
                unfinished = [w["id"] for w in self.project["work"] if w["status"] not in ("DONE", "SUPERSEDED")]
                if unfinished:
                    return Outcome(dict(error="unfinished_work", work_ids=unfinished))
                summary = args["summary"].strip()
                if not summary:
                    raise AgentError("Empty summary")
                return Outcome(dict(status="finished", summary=summary), (Control("stop", summary, finished=True),))
            _, values = model.validate_project_action(dict(action=name, **args))
            project = self.project
            result = dict(status="accepted")
            if name == "project_init":
                project = model.initialize_project_state(project, values, operation_count=self.operations)
            else:
                if values.get("changes"):
                    project = model.apply_project_changes(project, values["changes"])
                if name == "project_review_complete":
                    result["handoff"] = model.validate_handoff(values["handoff"])
                    if not result["handoff"]:
                        raise AgentError("Empty handoff")
                    project = model.complete_review(project, operation_count=self.operations)
            return Outcome(dict(result, project_state=project))
        except AgentError as exc:
            return Outcome(dict(error=str(exc)))
