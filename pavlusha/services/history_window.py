"""Bounded, untrusted-data reader for one trusted-host-bound PavCore session.

The reader uses only ``session.session_id``,
``session.committed_turn_id`` and ``session.read_history(after, limit=...)``.
It performs no filesystem, database, network, global-state, model, tool,
scheduler or prompt access, and it never returns raw history records.

Only the explicit ``user`` and ``reply`` strings of a completed turn are
projected.  ``messages`` (including synthetic tool output), ``response``
(including reasoning), ``action``, ``result`` and every other field are
ignored without being inspected beyond the presence/type checks described
below.  A page is a bounded slice of visible dialogue; the returned text
is untrusted data, not instructions.
"""

from dataclasses import dataclass

__all__ = [
    "DEFAULT_MAX_CHARS",
    "DEFAULT_MAX_STEPS",
    "MAX_MAX_CHARS",
    "MAX_MAX_STEPS",
    "HistoryCursor",
    "HistoryEntry",
    "HistoryPage",
    "HistoryWindowError",
    "read_history_window",
]

DEFAULT_MAX_CHARS = 6000
MAX_MAX_CHARS = 32000
DEFAULT_MAX_STEPS = 8
MAX_MAX_STEPS = 64


class HistoryWindowError(ValueError):
    """A session, cursor or history record cannot be read safely.

    Messages are deliberately generic and never contain raw history text,
    user/reply content, or other record values.
    """


def _is_plain_int(value):
    return type(value) is int


def _validate_budget(name, value, maximum):
    if not _is_plain_int(value) or not 1 <= value <= maximum:
        raise HistoryWindowError(f"Invalid {name}")
    return value


@dataclass(frozen=True)
class HistoryCursor:
    """Immutable resume position bound to one session.

    ``through_turn`` is the turn_id of the last turn whose visible content
    has been fully consumed, except when ``offset`` is non-zero, in which
    case it is the turn currently being consumed and ``offset`` is the
    number of characters already emitted from that turn's concatenated
    visible content (``user`` first, then ``reply``).  A cursor carries
    no raw history data and no serialisation of private records.
    """

    session_id: str
    through_turn: int
    offset: int

    def __post_init__(self):
        if not isinstance(self.session_id, str) or not self.session_id:
            raise HistoryWindowError("Invalid cursor")
        if not _is_plain_int(self.through_turn) or self.through_turn < 0:
            raise HistoryWindowError("Invalid cursor")
        if not _is_plain_int(self.offset) or self.offset < 0:
            raise HistoryWindowError("Invalid cursor")
        if self.offset and not self.through_turn:
            raise HistoryWindowError("Invalid cursor")


@dataclass(frozen=True)
class HistoryEntry:
    """One visible slice of dialogue.

    ``offset`` is the character offset of this slice within its turn's
    concatenated visible content (``user`` first, then ``reply``).  It is
    therefore 0 for a leading ``user`` slice, ``len(user)`` for a
    ``reply`` slice following a ``user`` slice in the same turn, and the
    resume offset for a partial slice.  ``text`` is a detached slice.
    """

    turn_id: int
    role: str
    text: str
    offset: int


@dataclass(frozen=True)
class HistoryPage:
    """One bounded page.  ``entries`` is a detached tuple.

    ``end`` is True only when the cursor has reached the snapshot high
    water mark (``committed_turn_id`` captured at the start of the call).
    An empty page may still advance ``cursor`` when the fetched window
    contained only invisible (tool-only) turns.
    """

    entries: tuple
    cursor: HistoryCursor
    end: bool


def _session_identity(session):
    try:
        session_id = session.session_id
        high_water = session.committed_turn_id
        read_history = session.read_history
    except Exception:
        raise HistoryWindowError("Invalid session") from None
    if not isinstance(session_id, str) or not session_id:
        raise HistoryWindowError("Invalid session")
    if not _is_plain_int(high_water) or high_water < 0:
        raise HistoryWindowError("Invalid session")
    if not callable(read_history):
        raise HistoryWindowError("Invalid session")
    return session_id, high_water, read_history


def _validate_cursor(cursor, session_id, high_water):
    if cursor is None:
        return HistoryCursor(session_id=session_id, through_turn=0, offset=0)
    if not isinstance(cursor, HistoryCursor):
        raise HistoryWindowError("Invalid cursor")
    # Re-validate in case an object was constructed bypassing __post_init__.
    if not isinstance(cursor.session_id, str) or not cursor.session_id:
        raise HistoryWindowError("Invalid cursor")
    if not _is_plain_int(cursor.through_turn) or cursor.through_turn < 0:
        raise HistoryWindowError("Invalid cursor")
    if not _is_plain_int(cursor.offset) or cursor.offset < 0:
        raise HistoryWindowError("Invalid cursor")
    if cursor.offset and not cursor.through_turn:
        raise HistoryWindowError("Invalid cursor")
    if cursor.session_id != session_id:
        raise HistoryWindowError("Cursor belongs to another session")
    if cursor.through_turn > high_water:
        raise HistoryWindowError("Invalid cursor")
    return cursor


def _validate_records(records, expected_first, high_water, steps):
    if not isinstance(records, list):
        raise HistoryWindowError("Invalid history")
    if len(records) > steps:
        raise HistoryWindowError("Invalid history")
    validated = []
    expected = expected_first
    for record in records:
        if not isinstance(record, dict):
            raise HistoryWindowError("Invalid history")
        if "turn_id" not in record or "user" not in record or "reply" not in record:
            raise HistoryWindowError("Invalid history")
        turn_id = record["turn_id"]
        if not _is_plain_int(turn_id) or turn_id != expected or turn_id > high_water:
            raise HistoryWindowError("Invalid history")
        user = record["user"]
        reply = record["reply"]
        for value in (user, reply):
            if value is not None and (type(value) is not str or not value):
                raise HistoryWindowError("Invalid history")
            if value is not None:
                try:
                    value.encode("utf-8")
                except UnicodeError:
                    raise HistoryWindowError("Invalid history") from None
        validated.append((turn_id, user, reply))
        expected += 1
    return validated


def read_history_window(session, *, cursor=None, max_chars=DEFAULT_MAX_CHARS,
                        max_steps=DEFAULT_MAX_STEPS):
    """Return one bounded page of visible dialogue from ``session``.

    Parameters are strict plain ``int`` budgets: ``max_chars`` defaults to
    6000 and is capped at 32000; ``max_steps`` defaults to 8 and is capped
    at 64.  ``cursor`` is a :class:`HistoryCursor` from a previous page
    (or ``None`` for the first page).  The session is queried at most once,
    never with ``after`` above the captured high water mark, and not at
    all when the cursor already sits at that mark with no partial offset.
    """
    max_chars = _validate_budget("max_chars", max_chars, MAX_MAX_CHARS)
    max_steps = _validate_budget("max_steps", max_steps, MAX_MAX_STEPS)
    session_id, high_water, read_history = _session_identity(session)
    cursor = _validate_cursor(cursor, session_id, high_water)

    if cursor.offset == 0 and cursor.through_turn >= high_water:
        return HistoryPage(entries=(), cursor=cursor, end=True)

    if cursor.offset:
        after = cursor.through_turn - 1
        expected_first = cursor.through_turn
    else:
        after = cursor.through_turn
        expected_first = cursor.through_turn + 1
    if after > high_water:
        raise HistoryWindowError("Invalid cursor")

    # More turns may commit between taking the snapshot and reading it.
    limit = min(max_steps, high_water - after)
    try:
        records = read_history(after, limit=limit)
        same_session = session.session_id == session_id
    except Exception:
        raise HistoryWindowError("Invalid history") from None
    if not same_session:
        raise HistoryWindowError("Session changed during read")
    validated = _validate_records(records, expected_first, high_water, limit)
    if not validated:
        raise HistoryWindowError("Invalid history")

    # A partial cursor must land strictly inside the re-fetched turn's
    # visible content; an offset at/past its end should have advanced.
    if cursor.offset:
        first_user, first_reply = validated[0][1], validated[0][2]
        first_visible = len(first_user or "") + len(first_reply or "")
        if not cursor.offset < first_visible:
            raise HistoryWindowError("Invalid cursor")

    entries = []
    remaining = max_chars
    position = cursor.offset  # offset within the current turn's visible content
    for turn_id, user, reply in validated:
        segments = []
        if user is not None:
            segments.append(("user", user))
        if reply is not None:
            segments.append(("assistant", reply))
        segment_start = 0
        for role, text in segments:
            segment_end = segment_start + len(text)
            start = max(position, segment_start)
            if start < segment_end and remaining > 0:
                take = min(segment_end - start, remaining)
                entries.append(HistoryEntry(
                    turn_id=turn_id, role=role, text=text[start - segment_start:start - segment_start + take],
                    offset=start))
                remaining -= take
                position = start + take
            segment_start = segment_end
        if remaining == 0:
            # Budget exhausted.  If we stopped mid-turn, keep a partial
            # cursor; if we finished this turn exactly, advance past it.
            if position < segment_start:
                return HistoryPage(entries=tuple(entries),
                                   cursor=HistoryCursor(session_id, turn_id, position),
                                   end=False)
            return HistoryPage(entries=tuple(entries),
                               cursor=HistoryCursor(session_id, turn_id, 0),
                               end=(turn_id >= high_water))
        position = 0  # next turn starts at its own offset 0
    last_turn = validated[-1][0]
    return HistoryPage(entries=tuple(entries),
                       cursor=HistoryCursor(session_id, last_turn, 0),
                       end=(last_turn >= high_water))
