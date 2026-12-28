"""Correlate actual worker calls with committed turns and owned server logs."""

import json
import time
from datetime import datetime, timezone
from uuid import uuid4

from pavcore import Module


class RequestTrace(Module):
    name = "request_trace"
    requires = ("session", "generation", "journal", "model")
    current = None

    def start(self, modules):
        self.session = modules["session"]
        self.window = modules["context"]
        self.path = modules["journal"].directory / "events.jsonl"
        model = modules["model"]
        self.marker = getattr(getattr(model, "provider", model), "request_trace_marker", None)
        generation = modules["generation"]
        self.worker = generation.model
        generation.model = self

    @property
    def supports_reasoning_continuation(self):
        return getattr(self.worker, "supports_reasoning_continuation", False)

    def record(self, kind, **fields):
        entry = dict(
            kind=kind, timestamp_utc=datetime.now(timezone.utc).isoformat(), **self.current, **fields
        )
        with self.path.open("a", encoding="utf-8") as out:
            out.write(json.dumps(entry, separators=(",", ":")) + "\n")

    def mark(self, phase):
        if callable(self.marker):
            try:
                self.marker(phase=phase, **self.current)
            except OSError:
                self.record("server_trace_unavailable", phase=phase)

    def worker_completion(self, messages, **options):
        self.current = dict(
            session_id=self.session.session_id,
            turn_id=self.session.committed_turn_id + 1,
            context_epoch=self.window.generation,
            request_id=uuid4().hex,
        )
        self.record("request", server_trace="managed_log" if callable(self.marker) else "journal_only")
        self.mark("begin")
        start = time.monotonic()
        try:
            try:
                reply = self.worker.worker_completion(messages, **options)
            finally:
                self.mark("end")
        except BaseException as exc:
            self.record("request_failed", error=type(exc).__name__, elapsed=time.monotonic() - start)
            self.current = None
            raise
        self.record(
            "request_completed",
            elapsed=time.monotonic() - start,
            prompt_tokens=reply.prompt_tokens,
            completion_tokens=reply.completion_tokens,
            reasoning_tokens=reply.reasoning_tokens,
            finish_reason=reply.finish_reason,
        )
        return reply

    def committed(self, turn):
        # Journal replay has no outstanding request.
        if self.current and turn["turn_id"] == self.current["turn_id"]:
            self.record(
                "turn_completed",
                request={"request_id": self.current["request_id"]},
                action=(turn.get("action") or {}).get("action"),
            )
            self.current = None
