"""Private trusted-host single-page sleep cycle.

``run_sleep_once`` prepares exactly one page through the supplied
:class:`SleepBatchCoordinator`, optionally asks the supplied model for
one proposal through :func:`propose_core` (or one combined
core-and-note proposal when note writing is granted), and applies the
pending batch at most once.  It performs no loop, scheduling, CLI,
network, retry, tool, logging, profile or global-scope work, and it opens
no store transaction itself: the coordinator's atomic apply is the
only transaction, and no transaction is held across source reads or
inference.
"""
from dataclasses import dataclass

from .sleep_batch import SleepBatchCoordinator
from .sleep_proposal import SleepProposalCancelled, propose_core, propose_core_and_note

__all__ = ["SleepCycleStatus", "run_sleep_once"]


@dataclass(frozen=True)
class SleepCycleStatus:
    """Small public outcome of one cycle: a status word and end flag only.

    No batch, session, cursor, core text or other private value is
    exposed.
    """
    status: str
    end: bool


def _check_cancelled(should_cancel):
    if should_cancel is not None and should_cancel():
        raise SleepProposalCancelled("Sleep cycle cancelled")


def _discard_quietly(coordinator, batch_id):
    try:
        coordinator.discard(batch_id)
    except Exception:
        pass


def run_sleep_once(model, store, individual_scope, session, *, core_limit,
                   allow_publish=False, allow_note_write=False,
                   allow_refutation=False, should_cancel=None,
                   max_chars=6000, max_steps=8):
    """Run one sleep page for one individual scope and one session.

    ``allow_publish`` must be exactly ``True``; anything else is
    rejected before any source read or model call, including pages
    that would only advance an invisible (tool-only) window.
    Cancellation is checked before prepare, after prepare, during
    proposal (via ``should_cancel`` passed to :func:`propose_core`)
    and immediately before the atomic apply.  On any error or
    cancellation the pending batch is discarded without advancing
    and the original exception propagates.  A page with no progress
    returns ``idle``; an empty (tool-only) page advances without a
    model request; a visible page gets one proposal and one apply,
    including when the proposal is unchanged (advance only).
    """
    if allow_publish is not True:
        raise ValueError("allow_publish must be True")
    if type(allow_note_write) is not bool:
        raise ValueError("allow_note_write must be boolean")
    if type(allow_refutation) is not bool:
        raise ValueError("allow_refutation must be boolean")
    if should_cancel is not None and not callable(should_cancel):
        raise ValueError("should_cancel must be callable")
    _check_cancelled(should_cancel)

    coordinator = SleepBatchCoordinator(
        store, individual_scope, session, core_limit=core_limit,
        allow_publish=True, allow_note_write=allow_note_write,
        allow_refutation=allow_refutation, max_chars=max_chars, max_steps=max_steps)

    _check_cancelled(should_cancel)
    batch = coordinator.prepare()
    if batch is None:
        _check_cancelled(should_cancel)
        return SleepCycleStatus(status="idle", end=True)

    try:
        _check_cancelled(should_cancel)
        proposal = None
        note = None
        if batch.entries:
            if allow_note_write:
                combined = propose_core_and_note(model, batch, core_limit=core_limit,
                                                 should_cancel=should_cancel,
                                                 allow_refutation=allow_refutation)
                proposal = combined.core
                note = combined.note
            else:
                proposal = propose_core(model, batch, core_limit=core_limit,
                                        should_cancel=should_cancel)
        _check_cancelled(should_cancel)
        if note is not None:
            result = coordinator.apply_with_note(batch.batch_id, raw_note=note, content=proposal)
        else:
            result = coordinator.apply(batch.batch_id, content=proposal)
    except BaseException:
        _discard_quietly(coordinator, batch.batch_id)
        raise
    return SleepCycleStatus("published" if result.published else "advanced", batch.end)
