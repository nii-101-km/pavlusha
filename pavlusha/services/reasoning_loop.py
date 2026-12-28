"""Deterministic lexical observation of one Worker reasoning stream; no project semantics."""

from __future__ import annotations

import re
from collections import deque
from dataclasses import asdict, dataclass

from pavcore import Module
from pavcore.model_backend import WorkerStreamInterrupted
from pavcore.types import AgentError

SHINGLE_WORDS = 4
WINDOW_WORDS = 240
STRIDE_WORDS = 40
MIN_LAG_WORDS = 480
JACCARD_THRESHOLD = 0.70
CONSECUTIVE_MATCHES = 2
_WORD_RUNS = re.compile(r"\w+|\W+", re.UNICODE)


@dataclass(frozen=True)
class LoopSignal:
    word_count: int
    window_start: int
    matched_window_start: int | None
    similarity: float
    repetition_distance: int | None
    consecutive_matches: int
    confirmed: bool

    def as_dict(self) -> dict:
        return asdict(self)


class ReasoningLoopDetector:
    """Each delimited Unicode word is consumed once; evaluate only at window strides.

    Positions are zero-based word offsets. Unfinished words span arbitrary deltas.
    Only the last window's words and older shingle sets are retained, never raw reasoning.
    After first confirmation the observer stops work for this generation.
    """

    def __init__(
        self, *, window_words=WINDOW_WORDS, stride_words=STRIDE_WORDS, min_lag_words=MIN_LAG_WORDS
    ) -> None:
        if (
            any(type(v) is not int for v in (window_words, stride_words, min_lag_words))
            or window_words < SHINGLE_WORDS
            or stride_words < 1
            or min_lag_words < 1
        ):
            raise ValueError(
                "reasoning window, stride, and lag must be positive integers; window must be at least 4"
            )
        self.window_words, self.stride_words, self.min_lag_words = (
            window_words,
            stride_words,
            min_lag_words,
        )
        self._fence_length = 0
        self._marker = None
        self._closing_fence = False
        self._in_code = False
        self._fence_line = False
        self._line_prefix: str | None = ""
        self.word_count = 0
        self._partial: list[str] = []
        self._words: deque[str] = deque(maxlen=self.window_words)
        self._windows: list[tuple[int, set[tuple[str, ...]]]] = []
        self._consecutive = 0
        self.confirmation: LoopSignal | None = None

    def feed(self, text: str) -> list[LoopSignal]:
        signals = []
        if self.confirmation is not None:
            return signals
        for match in _WORD_RUNS.finditer(self._without_code(text)):
            run = match.group()
            if run[0].isalnum() or run[0] == "_":
                self._partial.append(run)
            elif self._partial:
                signal = self._finish_word()
                if signal is not None:
                    signals.append(signal)
                    if signal.confirmed:
                        break
        return signals

    def _without_code(self, text: str) -> str:
        """Ignore backtick fences, including delimiters split across SSE chunks.

        Only a line prefix is buffered; ordinary prose remains streaming.
        A closing fence must be at least as long as the opener, with no language tag.
        An unclosed fence stays excluded until this generation ends.
        """
        prose = []
        for char in text:
            if char == "\n":
                if self._line_prefix is not None:
                    prose.append(self._consume_prefix())
                if self._closing_fence:
                    self._in_code = False
                    self._fence_length = 0
                prose.append("\n")
                self._line_prefix = ""
                self._fence_line = self._closing_fence = False
                continue
            if self._fence_line:
                if char not in " \t\r":
                    self._closing_fence = False
                continue
            if self._line_prefix is not None:
                self._line_prefix += char
                if not re.fullmatch(r" {0,3}(?:`*|~*)", self._line_prefix):
                    prose.append(self._consume_prefix())
            elif not self._in_code:
                prose.append(char)
        return "".join(prose)

    def _consume_prefix(self) -> str:
        prefix, self._line_prefix = self._line_prefix or "", None
        fence = re.fullmatch(r" {0,3}(`{3,}|~{3,})(.*)", prefix)
        if fence:
            length, suffix = len(fence[1]), fence[2]
            if not self._in_code:
                self._in_code = self._fence_line = True
                self._marker = fence[1][0]
                self._fence_length = length
                return "\n"
            if fence[1][0] == self._marker and length >= self._fence_length and not suffix.strip():
                self._closing_fence = self._fence_line = True
        return "" if self._in_code else prefix

    def finish(self) -> list[LoopSignal]:
        """Flush a final undelimited word for offline/end-of-stream observation."""
        if self.confirmation is not None:
            return []
        signals = []
        if self._line_prefix is not None:
            prefix = self._consume_prefix()
            for match in _WORD_RUNS.finditer(prefix):
                run = match.group()
                if run[0].isalnum() or run[0] == "_":
                    self._partial.append(run)
                elif self._partial:
                    signal = self._finish_word()
                    if signal is not None:
                        signals.append(signal)
        if self._partial:
            signal = self._finish_word()
            if signal is not None:
                signals.append(signal)
        return signals

    def _finish_word(self) -> LoopSignal | None:
        self._words.append("".join(self._partial).lower())
        self._partial.clear()
        self.word_count += 1
        if (
            self.word_count < self.window_words
            or (self.word_count - self.window_words) % self.stride_words
        ):
            return None
        start = self.word_count - self.window_words
        words = list(self._words)
        shingles = {
            tuple(words[i : i + SHINGLE_WORDS]) for i in range(self.window_words - SHINGLE_WORDS + 1)
        }
        best, matched = 0.0, None
        for old_start, old_shingles in self._windows:
            if start - old_start < self.min_lag_words:
                break
            common = len(shingles & old_shingles)
            similarity = common / (len(shingles) + len(old_shingles) - common)
            if similarity > best:
                best, matched = similarity, old_start
        self._windows.append((start, shingles))
        self._consecutive = self._consecutive + 1 if best >= JACCARD_THRESHOLD else 0
        signal = LoopSignal(
            self.word_count,
            start,
            matched,
            best,
            start - matched if matched is not None else None,
            self._consecutive,
            self._consecutive >= CONSECUTIVE_MATCHES,
        )
        if signal.confirmed:
            self.confirmation = signal
        return signal


RECOVERY_MESSAGE = {
    "role": "user",
    "content": (
        "REASONING RECOVERY\n"
        "The previous reasoning generation was stopped because a deterministic repetition "
        "detector found sustained repeated text. No action from that interrupted generation "
        "was executed. Continue the current task from the existing project state and evidence. "
        "Do not reconstruct or summarize the interrupted reasoning. "
        "Choose the next concrete action needed to make progress."
    ),
}


class RepeatedReasoning(AgentError):
    """The pending generation was discarded before the action boundary."""


class ReasoningGuard(Module):
    name = "reasoning_guard"
    prompt_name = "loop_detection"
    system_instructions = "Repeated reasoning may be interrupted; repeated tool results will be reported."
    requires = ("model", "session", "journal")

    def __init__(
        self,
        *,
        max_interruptions=2,
        reasoning_window_words=WINDOW_WORDS,
        reasoning_stride_words=STRIDE_WORDS,
        reasoning_min_lag_words=MIN_LAG_WORDS,
    ):
        if type(max_interruptions) is not int or max_interruptions < 0:
            raise ValueError("max_interruptions must be a nonnegative integer")
        self.max_interruptions = max_interruptions
        self.options = dict(
            window_words=reasoning_window_words,
            stride_words=reasoning_stride_words,
            min_lag_words=reasoning_min_lag_words,
        )
        ReasoningLoopDetector(**self.options)
        self.interruptions = 0

    def start(self, modules):
        self.model = modules["model"]
        self.session = modules["session"]
        self.journal = modules["journal"]

    @property
    def supports_reasoning_continuation(self):
        return getattr(self.model, "supports_reasoning_continuation", False)

    def prepare_turn(self, tools, messages):
        if self.interruptions:
            messages.append(RECOVERY_MESSAGE.copy())
        return tools

    def worker_completion(self, messages, *, on_delta=None, **options):
        detector = ReasoningLoopDetector(**self.options)
        streamed = False
        cancelled = options.get("should_cancel")

        def monitor(channel, text):
            nonlocal streamed
            if on_delta and on_delta(channel, text) is False:
                return False
            if channel == "reasoning" and text:
                streamed = True
                detector.feed(text)
            if detector.confirmation:
                return False

        try:
            response = self.model.worker_completion(messages, on_delta=monitor, **options)
        except WorkerStreamInterrupted:
            if not detector.confirmation or (cancelled and cancelled()):
                raise
        else:
            if cancelled and cancelled():
                raise WorkerStreamInterrupted(response)
            if not streamed:
                detector.feed(response.reasoning_content or "")
            detector.finish()
            if not detector.confirmation:
                return response

        self.interruptions += 1
        data = dict(
            detector.confirmation.as_dict(),
            after_turn=self.session.committed_turn_id,
            attempt=self.interruptions,
            retry=self.interruptions <= self.max_interruptions,
        )
        self.journal.record_reasoning_loop(data)
        if self.session.observe:
            self.session.observe("reasoning_loop", data.copy())
        if self.interruptions > self.max_interruptions:
            raise AgentError("Repeated reasoning loop. Retry limit reached. No action executed.")
        raise RepeatedReasoning("Repeated reasoning. Discarding response.")
