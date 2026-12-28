"""Store immutable attachments separately from PavCore's text history."""
import base64
from dataclasses import dataclass, field, replace
import hashlib
import os
import re
from tempfile import NamedTemporaryFile

from pavcore import Module, ToolModule
from pavcore.tools import Observation, Outcome, TurnView
from pavcore.types import AgentError


SIGNATURES = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}
LIFETIMES = ("history", "next_request", "until_replaced")


@dataclass(frozen=True)
class ObservationView(TurnView):
    store: "Observations" = field(kw_only=True)

    def invoke(self, action, context):
        outcome = super().invoke(action, context)
        if isinstance(outcome, Outcome) and outcome.observations:
            if self.tool_for(action).programmatic:
                raise AgentError("Programmatic tools cannot emit observations")
            self.store.capture(context.turn_id, outcome.observations)
            # PavCore persists the JSON result. The application journal commits
            # attachment references in the same snapshot as the parent turn.
            return replace(outcome, observations=())
        return outcome


class Observations(Module):
    name = "observations"

    def __init__(self, directory):
        self.directory = directory / "observations"
        self.records = {}
        self.pending = {}

    def start(self, modules):
        self.owners = {tool.name: m.name for m in modules.values()
                       if isinstance(m, ToolModule) for tool in m.tools}

    def capture(self, number, observations):
        if type(observations) is not tuple or len(observations) > 4:
            raise AgentError("Expected at most four observations")
        refs = []
        total = 0
        for obs in observations:
            if (not isinstance(obs, Observation) or type(obs.text) is not str or len(obs.text) > 24000
                    or type(obs.image) is not str or not (obs.text or obs.image)
                    or obs.lifetime not in LIFETIMES):
                raise AgentError("Invalid observation")
            ref = dict(text=obs.text, lifetime=obs.lifetime)
            if obs.image:
                header, _, payload = obs.image.partition(",")
                mime = header.removeprefix("data:").removesuffix(";base64")
                if mime not in SIGNATURES or header != f"data:{mime};base64" or len(payload) > 12_000_000:
                    raise AgentError("Expected embedded PNG or JPEG")
                try:
                    data = base64.b64decode(payload, validate=True)
                except ValueError as exc:
                    raise AgentError("Invalid image encoding") from exc
                total += len(data)
                if total > 16_000_000 or not data.startswith(SIGNATURES[mime]):
                    raise AgentError("Invalid or oversized observation")
                key = hashlib.sha256(data).hexdigest()
                self.directory.mkdir(mode=0o700, exist_ok=True)
                with NamedTemporaryFile(dir=self.directory, delete=False) as tmp:
                    tmp.write(data)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.replace(tmp.name, self.directory / key)
                if os.name != "nt":
                    fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                ref.update(mime=mime, digest=key)
            refs.append(ref)
        self.records[str(number)] = refs

    def restore(self, records, last_turn):
        if not isinstance(records, dict):
            raise AgentError("Invalid observation index")
        for key, refs in records.items():
            if (not re.fullmatch(r"[1-9][0-9]*", key) or int(key) > last_turn
                    or not isinstance(refs, list) or not 1 <= len(refs) <= 4):
                raise AgentError("Invalid observation record")
            for ref in refs:
                if (not isinstance(ref, dict) or ref.get("lifetime") not in LIFETIMES
                        or not isinstance(ref.get("text"), str) or len(ref["text"]) > 24000
                        or ("digest" in ref and (not isinstance(ref["digest"], str)
                            or not re.fullmatch(r"[0-9a-f]{64}", ref["digest"])
                            or not isinstance(ref.get("mime"), str) or ref["mime"] not in SIGNATURES))):
                    raise AgentError("Invalid observation reference")
        self.records = records

    def committed(self, turn):
        if turn.get("response"):
            for owner, refs in self.pending.items():
                self.pending[owner] = [r for r in refs if r["lifetime"] == "until_replaced"]
        name = (turn.get("action") or {}).get("action")
        if name in self.owners:
            refs = self.records.get(str(turn["turn_id"]), ())
            self.pending[self.owners[name]] = [r for r in refs if r["lifetime"] != "history"]

    def message(self, ref):
        url = ""
        if "digest" in ref:
            key, mime = ref["digest"], ref["mime"]
            with (self.directory / key).open("rb") as handle:
                data = handle.read(9_000_001)
            if (len(data) > 9_000_000 or hashlib.sha256(data).hexdigest() != key
                    or not data.startswith(SIGNATURES[mime])):
                raise AgentError("Observation snapshot damaged")
            url = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
        return {"role": "user", "content": Observation(text=ref["text"], image=url).parts()}

    def has_history(self, number):
        return any(r["lifetime"] == "history" for r in self.records.get(str(number), ()))

    def history(self, number):
        return [self.message(r) for r in self.records.get(str(number), ()) if r["lifetime"] == "history"]

    def discard_pending(self, owner):
        """A new process cannot restore a previous live display."""
        self.pending.pop(owner, None)

    def prepare_turn(self, tools, messages):
        for refs in self.pending.values():
            messages.extend(self.message(ref) for ref in refs)
        return tools
