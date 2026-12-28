import json
from dataclasses import dataclass

import unittest

from pavlusha.services.sleep_proposal import (
    RESPONSE_FORMAT,
    SYSTEM_PROMPT,
    SleepProposalCancelled,
    SleepProposalError,
    propose_core,
)


@dataclass(frozen=True)
class Entry:
    turn_id: int
    role: str
    text: str
    offset: int


@dataclass(frozen=True)
class Batch:
    batch_id: str = "SECRET-BATCH-ID"
    entries: tuple = ()
    base_version: int = 3
    base_content: str = "Old core."
    end: bool = False
    partial: bool = False


@dataclass
class Turn:
    content: str = '{"core":"New core."}'
    finish_reason: str | None = "stop"
    tool_calls: list | None = None


class FakeModel:
    def __init__(self, turn=None, *, error=None, on_call=None):
        self.turn = Turn() if turn is None else turn
        self.error = error
        self.on_call = on_call
        self.calls = []

    def worker_completion(self, messages, *, on_delta=None, **options):
        self.calls.append((messages, on_delta, options))
        if self.on_call is not None:
            self.on_call(on_delta)
        if self.error is not None:
            raise self.error
        return self.turn


def batch(**kwargs):
    kwargs.setdefault("entries", (Entry(1, "user", "Hello", 0), Entry(1, "assistant", "Hi", 5)))
    return Batch(**kwargs)


class ProposalTests(unittest.TestCase):
    def test_exact_request_payload_and_one_call(self):
        model = FakeModel()
        assert propose_core(model, batch(partial=True), core_limit=100) == "New core."
        assert len(model.calls) == 1
        messages, on_delta, options = model.calls[0]
        expected_payload = {
            "previous_core": "Old core.",
            "entries": [
                {"role": "user", "text": "Hello", "turn": 1, "offset": 0},
                {"role": "assistant", "text": "Hi", "turn": 1, "offset": 5},
            ],
            "incomplete_last_step": True,
        }
        assert messages == [
            {"role": "system", "content": SYSTEM_PROMPT + " Limit: 100 UTF-8 bytes."},
            {"role": "user", "content": json.dumps(expected_payload, ensure_ascii=False, separators=(",", ":"))},
        ]
        assert callable(on_delta)
        assert callable(options.pop("should_cancel"))
        assert options == {"response_format": RESPONSE_FORMAT}
        assert RESPONSE_FORMAT == {
            "type": "json_schema",
            "json_schema": {
                "name": "sleep_core_proposal",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {"core": {"type": "string"}},
                    "required": ["core"],
                    "additionalProperties": False,
                },
            },
        }
        # No identifiers leak into the user payload.
        assert "SECRET-BATCH-ID" not in messages[1]["content"]
        assert "session" not in messages[1]["content"].lower()


    def test_empty_and_identical_return_none(self):
        assert propose_core(FakeModel(Turn('{"core":""}')), batch(), core_limit=10) is None
        assert propose_core(FakeModel(Turn('{"core":"Old core."}')), batch(), core_limit=10) is None


    def test_empty_batch_rejected_without_request(self):
        model = FakeModel()
        with self.assertRaises(SleepProposalError):
            propose_core(model, batch(entries=()), core_limit=10)
        assert model.calls == []


    def test_invalid_core_limit_without_request(self):
        for limit in [0, -1, True, "10", 1.5, None]:
            with self.subTest(limit=limit):
                model = FakeModel()
                with self.assertRaises(SleepProposalError):
                    propose_core(model, batch(), core_limit=limit)
                assert model.calls == []


    def test_cancel_before_request(self):
        model = FakeModel()
        with self.assertRaises(SleepProposalCancelled):
            propose_core(model, batch(), core_limit=10, should_cancel=lambda: True)
        assert model.calls == []


    def test_cancel_during_via_on_delta(self):
        state = {"cancel": False}
        def during(on_delta):
            state["cancel"] = True
            self.assertIs(on_delta("content", "partial"), False)
        model = FakeModel(on_call=during)
        with self.assertRaises(SleepProposalCancelled):
            propose_core(model, batch(), core_limit=10, should_cancel=lambda: state["cancel"])
        assert len(model.calls) == 1


    def test_cancel_after_call(self):
        state = {"cancel": False}
        def after(on_delta):
            state["cancel"] = True  # provider returns a valid turn, but caller cancelled
        model = FakeModel(on_call=after)
        with self.assertRaises(SleepProposalCancelled):
            propose_core(model, batch(), core_limit=10, should_cancel=lambda: state["cancel"])


    def test_provider_failure_propagates_unchanged(self):
        boom = RuntimeError("provider secret detail")
        with self.assertRaises(RuntimeError) as excinfo:
            propose_core(FakeModel(error=boom), batch(), core_limit=10)
        assert excinfo.exception is boom


    def test_strict_results_rejected(self):
        for turn in [
        Turn('{"core":"x"}', finish_reason=None),
        Turn('{"core":"x"}', finish_reason="length"),
        Turn('{"core":"x"}', finish_reason="tool_calls"),
        Turn('{"core":"x"}', tool_calls=[{"name": "secret-tool"}]),
        Turn("not json"),
        Turn('{"core":"a","core":"b"}'),
        Turn('{"core":"a","extra":1}'),
        Turn('{}'),
        Turn('{"core":42}'),
        Turn('{"core":"   "}'),
        Turn('{"core":"\\u0001bad"}'),
        Turn('{"core":"\\ud800"}'),
        Turn('{"core":"too long"}'),
        Turn('{"core":"x"} trailing'),
    ]:
            with self.subTest(turn=turn):
                with self.assertRaises(SleepProposalError) as excinfo:
                    propose_core(FakeModel(turn), batch(), core_limit=7)
                # Generated errors must not echo private content.
                assert "secret-tool" not in str(excinfo.exception)
                assert "too long" not in str(excinfo.exception)


    def test_utf8_byte_limit_not_char_limit(self):
        # "éé" is 2 chars but 4 UTF-8 bytes; limit 3 must reject.
        with self.assertRaises(SleepProposalError):
            propose_core(FakeModel(Turn('{"core":"éé"}')), batch(), core_limit=3)
        assert propose_core(FakeModel(Turn('{"core":"éé"}')), batch(), core_limit=4) == "éé"


    def test_invalid_batch_without_request(self):
        model = FakeModel()
        with self.assertRaises(SleepProposalError):
            propose_core(model, batch(entries=(Entry(1, "tool", "x", 0),)), core_limit=10)
        assert model.calls == []

    def test_pavcore_interruption_is_latched(self):
        from pavcore.model_backend import WorkerStreamInterrupted
        state = []
        class Stream:
            def worker_completion(self, messages, *, on_delta, should_cancel, **options):
                state.append(True)
                stopped = on_delta("reasoning", "untrusted")
                state.clear()
                if stopped is False and should_cancel():
                    raise WorkerStreamInterrupted(None)
                return Turn()
        with self.assertRaises(SleepProposalCancelled):
            propose_core(Stream(), batch(), core_limit=100, should_cancel=lambda: bool(state))

    def test_schema_is_detached(self):
        model = FakeModel()
        propose_core(model, batch(), core_limit=100)
        model.calls[0][2]["response_format"]["json_schema"]["name"] = "changed"
        self.assertEqual(RESPONSE_FORMAT["json_schema"]["name"], "sleep_core_proposal")
