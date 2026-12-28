"""Private trusted-host single-batch sleep coordinator.

Binds once to one MemoryStore, one individual (non-global) scope and one
trusted source session with a fixed session_id.  ``prepare`` reads exactly
one bounded history window from the saved history checkpoint and returns
at most one pending batch; it has no side effects.  ``apply`` is the only
way to advance the checkpoint and/or publish a personal core, and does so
in one outer store transaction.  No model, scheduler, tools, global scope,
external files, actual history or network access is performed here.
"""
from dataclasses import dataclass
from hashlib import sha256
from threading import RLock
from uuid import uuid4

from .core_editor import CoreEditor, Conflict, DraftTooLarge, PublishDenied
from .history_window import (
    DEFAULT_MAX_CHARS,
    DEFAULT_MAX_STEPS,
    MAX_MAX_CHARS,
    MAX_MAX_STEPS,
    read_history_window,
)
from .memory_store import MemoryStore
from .sleep_note import format_sleep_note
from .sleep_note_store import persist_sleep_note

__all__ = [
    "SleepBatch",
    "SleepBatchHypothesis",
    "SleepBatchCoordinator",
    "SleepBatchError",
    "SleepBatchResult",
    "Conflict",
    "DraftTooLarge",
    "PublishDenied",
]


class SleepBatchError(ValueError):
    """A sleep batch cannot be prepared, applied or discarded safely."""


def _is_plain_int(value):
    return type(value) is int


def _utf8_len(content):
    return len(content.encode("utf-8"))


@dataclass(frozen=True)
class SleepBatchHypothesis:
    """Sanitized public candidate view: key, title and content only.

    Never exposes the underlying note id or version."""
    key: str
    title: str
    content: str


@dataclass(frozen=True)
class SleepBatch:

    """Immutable, detached public view of one prepared page.

    Exposes only the batch id, detached entries, the base personal core
    version/text and the end flag.  Expected/next cursors and the base
    version used for optimistic checks beyond the exposed base version
    are kept private to the coordinator.
    """
    batch_id: str
    entries: tuple
    base_version: int
    base_content: str
    end: bool
    partial: bool
    hypotheses: tuple = ()

    def __post_init__(self):
        object.__setattr__(self, "entries", tuple(self.entries))
        object.__setattr__(self, "hypotheses", tuple(self.hypotheses))


@dataclass(frozen=True)
class SleepBatchResult:
    """Result of a successful apply: resulting core version and whether a
    core publication happened.  No cursor is exposed."""
    version: int
    published: bool


class SleepBatchCoordinator:
    """One pending batch per instance; explicit prepare/apply/discard."""

    def __init__(self, store, individual_scope, session, *, core_limit,
                 allow_publish=False, allow_note_write=False,
                 allow_refutation=False, max_chars=DEFAULT_MAX_CHARS,
                 max_steps=DEFAULT_MAX_STEPS):
        if not isinstance(store, MemoryStore):
            raise ValueError("Invalid store")
        if not _is_plain_int(core_limit) or core_limit <= 0:
            raise ValueError("Invalid core_limit")
        if type(allow_publish) is not bool:
            raise ValueError("allow_publish must be boolean")
        if type(allow_note_write) is not bool:
            raise ValueError("allow_note_write must be boolean")
        if type(allow_refutation) is not bool:
            raise ValueError("allow_refutation must be boolean")
        if allow_refutation and not allow_note_write:
            raise ValueError("allow_refutation requires allow_note_write")
        if not _is_plain_int(max_chars) or not 1 <= max_chars <= MAX_MAX_CHARS:
            raise ValueError("Invalid max_chars")
        if not _is_plain_int(max_steps) or not 1 <= max_steps <= MAX_MAX_STEPS:
            raise ValueError("Invalid max_steps")
        # CoreEditor validates the store and rejects a global scope.
        CoreEditor(store, individual_scope, limit=core_limit, count=_utf8_len,
                   allow_publish=allow_publish)
        self._store = store
        self._scope = store.scope(individual_scope)
        self._session = session
        self._session_id = self._bound_session_id()
        self._core_limit = core_limit
        self._allow_publish = allow_publish
        self._allow_note_write = allow_note_write
        self._allow_refutation = allow_refutation
        self._scope_name = individual_scope
        self._max_chars = max_chars
        self._max_steps = max_steps
        self._lock = RLock()
        self._pending = None  # private record dict, or None

    # -- helpers -----------------------------------------------------
    def _bound_session_id(self):
        try:
            session_id = self._session.session_id
        except Exception:
            raise SleepBatchError("Invalid session") from None
        if type(session_id) is not str or not session_id:
            raise SleepBatchError("Invalid session")
        return session_id

    def _check_session(self):
        try:
            current = self._session.session_id
        except Exception:
            raise SleepBatchError("Invalid session") from None
        if current != self._session_id:
            raise SleepBatchError("Session changed")

    def _pending_for(self, batch_id):
        if type(batch_id) is not str or not batch_id:
            raise SleepBatchError("Unknown batch")
        if self._pending is None or self._pending["batch_id"] != batch_id:
            raise SleepBatchError("Unknown batch")
        return self._pending

    # -- prepare -----------------------------------------------------
    def prepare(self):
        """Read exactly one bounded window from the saved checkpoint.

        Returns None when the page makes no progress, otherwise a
        SleepBatch.  No checkpoint, core or note is changed and no
        transaction is held while reading the source.
        """
        with self._lock:
            if self._pending is not None:
                raise SleepBatchError("A batch is already pending")
            self._check_session()
            expected = self._scope.history_cursor(self._session_id)
            base = self._scope.core()
            page = read_history_window(
                self._session, cursor=expected,
                max_chars=self._max_chars, max_steps=self._max_steps)
            self._check_session()
            if page.cursor == expected:
                return None
            partial = bool(page.cursor.offset)
            candidates = {}
            hypotheses = ()
            if (self._allow_refutation and page.entries and not partial
                    and not expected.offset):
                total = 0
                for row in self._scope.recent_hypotheses()[:3]:
                    if type(row) is not dict or set(row) != {"id", "version", "title", "content"}:
                        break
                    if type(row["title"]) is not str or type(row["content"]) is not str:
                        break
                    cost = len(row["title"]) + len(row["content"])
                    if total + cost > 4800:
                        continue
                    total += cost
                    key = f"H{len(candidates) + 1}"
                    candidates[key] = {"id": row["id"], "version": row["version"],
                                       "title": row["title"], "content": row["content"]}
                    hypotheses += (SleepBatchHypothesis(key=key, title=row["title"], content=row["content"]),)
            batch_id = uuid4().hex
            self._pending = {
                "batch_id": batch_id,
                "has_entries": bool(page.entries),
                "base_version": base["version"],
                "expected": expected,
                "next": page.cursor,
                "entries": tuple(page.entries),
                "partial": partial,
                "candidates": candidates,
            }
            return SleepBatch(batch_id=batch_id, entries=page.entries,
                              base_version=base["version"],
                              base_content=base["content"], end=page.end,
                              partial=partial, hypotheses=hypotheses)

    # -- apply -------------------------------------------------------
    _NO_NOTE = object()

    def _source_ref(self, record):
        digest = sha256(self._session_id.encode("utf-8")).hexdigest()[:16]
        e, n = record["expected"], record["next"]
        return f"sleep:{digest}:{e.through_turn}:{e.offset}->{n.through_turn}:{n.offset}"

    def _apply_common(self, batch_id, *, content=None, raw_note=_NO_NOTE):
        with self._lock:
            record = self._pending_for(batch_id)
            self._check_session()
            if content is not None and not record["has_entries"]:
                raise SleepBatchError("Empty page cannot publish")
            note = None
            if raw_note is not self._NO_NOTE:
                if not self._allow_note_write:
                    raise SleepBatchError("Sleep note write not granted")
                if not record["has_entries"]:
                    raise SleepBatchError("Empty page cannot create a note")
                # Format outside any transaction using only the private
                # snapshot bound at prepare; raw_note is untrusted.
                note = format_sleep_note(raw_note, candidates=record["candidates"],
                                         entries=record["entries"], partial=record["partial"])
            draft = None
            editor = None
            if content is not None:
                editor = CoreEditor(self._store, self._scope_name, limit=self._core_limit,
                                    count=_utf8_len, allow_publish=self._allow_publish)
                draft = editor.prepare(content, record["base_version"])
            with self._store.transaction():
                if content is not None:
                    result = editor.commit(draft)
                    if result["version"] != record["base_version"] + 1:
                        raise Conflict("Memory core changed")
                    saved = self._scope.core()
                    if saved != {"version": record["base_version"] + 1, "content": content}:
                        raise Conflict("Memory core not saved")
                else:
                    if self._scope.core()["version"] != record["base_version"]:
                        raise Conflict("Memory core changed")
                if note is not None:
                    persist_sleep_note(self._store, self._scope_name, note,
                                       source=self._source_ref(record),
                                       allow_note_write=self._allow_note_write,
                                       allow_refutation=self._allow_refutation)
                self._scope.advance_history(record["expected"], record["next"])
                if self._scope.history_cursor(self._session_id) != record["next"]:
                    raise Conflict("History checkpoint not saved")
            self._pending = None
            return SleepBatchResult(version=record["base_version"] + (1 if content is not None else 0),
                                    published=content is not None)

    def apply(self, batch_id, *, content=None):
        """Apply the pending batch identified by ``batch_id``.

        ``content=None`` advances the checkpoint only.  Any other content
        publishes the personal core (via CoreEditor) and advances the
        checkpoint in one outer transaction.  An empty page cannot
        publish.  No cursor or scope argument is accepted.
        """
        return self._apply_common(batch_id, content=content)

    def apply_with_note(self, batch_id, *, raw_note, content=None):
        """Apply the pending batch and persist one host-validated note.

        Shares the single atomic transaction path with :meth:`apply`:
        core publication (if any), note, optional links/archive, audit
        and checkpoint succeed together or roll back together.  No
        retries.  ``raw_note`` is untrusted; ids, versions, scope and
        sources are never taken from it.
        """
        return self._apply_common(batch_id, content=content, raw_note=raw_note)

    # -- discard -----------------------------------------------------
    def discard(self, batch_id):
        """Drop the pending batch without any progress."""
        with self._lock:
            self._pending_for(batch_id)
            self._pending = None
