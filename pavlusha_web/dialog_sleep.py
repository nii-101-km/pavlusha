"""Manual sleep adapter for one ordinary web dialog.

Builds an immutable :class:`DialogHistory` snapshot from a server
row's messages and delegates exactly one page to
``run_sleep_once``.  No scheduling, model creation, UI, HTTP, DB
access or core writes of its own: the caller owns the store and
validates the local model.  Note writes, refutation and global/meta
scopes are never enabled.
"""

from pavlusha_web.dialog_cores import dialog_scope
from pavlusha.services.sleep_cycle import run_sleep_once

__all__ = ["DialogHistory", "run_dialog_sleep"]

_HEX = frozenset("0123456789abcdef")


def _is_hex32(value):
    return type(value) is str and len(value) == 32 and all(c in _HEX for c in value)


class DialogHistory:
    """Immutable snapshot of completed turns for one web dialog.

    Only visible user/clarification text and the matching assistant reply
    contribute to a turn. A new run supersedes any unanswered request.
    """

    __slots__ = ("_dialog_id", "_turns")

    def __init__(self, dialog_id, messages):
        # dialog_scope validates the id (32-char lowercase hex).
        dialog_scope(dialog_id)
        if type(messages) is not list:
            raise ValueError("Invalid messages")
        turns = []
        seen_runs = set()
        open_run = None  # run_id of the currently open run, if any
        user_parts = []
        for message in messages:
            if not isinstance(message, dict):
                raise ValueError("Invalid message")
            if "role" not in message or "text" not in message or "run_id" not in message:
                raise ValueError("Invalid message")
            role = message["role"]
            text = message["text"]
            run_id = message["run_id"]
            if type(role) is not str or role not in ("user", "clarification", "assistant"):
                raise ValueError("Invalid message role")
            if type(text) is not str or not text.strip():
                raise ValueError("Invalid message text")
            if not _is_hex32(run_id):
                raise ValueError("Invalid run id")
            if role == "user":
                if run_id in seen_runs:
                    raise ValueError("Repeated run")
                seen_runs.add(run_id)
                open_run = run_id
                user_parts = [text]
            elif run_id != open_run:
                raise ValueError("Cross-run message")
            elif role == "clarification":
                user_parts.append(text)
            else:
                turns.append(("\n".join(user_parts), text))
                open_run = None
                user_parts = []
        # A still-open run is unanswered: no partial turn is emitted.
        object.__setattr__(self, "_dialog_id", dialog_id)
        object.__setattr__(self, "_turns", tuple(turns))

    def __setattr__(self, name, value):
        raise AttributeError("DialogHistory is immutable")

    @property
    def dialog_id(self):
        return self._dialog_id

    @property
    def session_id(self):
        return "web-dialog:" + self._dialog_id

    @property
    def committed_turn_id(self):
        return len(self._turns)

    def read_history(self, after=0, *, limit=None):
        if type(after) is not int or after < 0 or after > len(self._turns):
            raise ValueError("Invalid after")
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("Invalid limit")
        end = None if limit is None else after + limit
        return [dict(turn_id=i, user=user, reply=reply)
                for i, (user, reply) in enumerate(self._turns[after:end], after + 1)]


def run_dialog_sleep(model, store, row, *, allow_publish=False, should_cancel=None):
    """Run one manual sleep page for one dialog row.

    Requires ``allow_publish`` to be exactly ``True`` and a server
    row that is unarchived, in state ``"done"``, bound to ``store``
    via ``settings.core_store_id``, with a valid id and messages.
    Delegates once to ``run_sleep_once`` with ``core_limit=8192``,
    ``allow_publish=True`` and the caller's ``should_cancel``, and
    returns its status unchanged.
    """
    if allow_publish is not True:
        raise ValueError("allow_publish must be True")
    if should_cancel is not None and not callable(should_cancel):
        raise ValueError("should_cancel must be callable")
    if not isinstance(row, dict):
        raise ValueError("Invalid dialog row")
    dialog_id = row.get("id")
    if not _is_hex32(dialog_id):
        raise ValueError("Invalid dialog id")
    if type(row.get("archived")) is not bool or row.get("archived") is not False:
        raise ValueError("Dialog is archived")
    if type(row.get("state")) is not str or row.get("state") != "done":
        raise ValueError("Dialog is not done")
    settings = row.get("settings")
    if not isinstance(settings, dict):
        raise ValueError("Invalid dialog binding")
    try:
        store_id = store.store_id
    except Exception:
        raise ValueError("Invalid store") from None
    if type(store_id) is not str or type(settings.get("core_store_id")) is not str \
            or settings.get("core_store_id") != store_id:
        raise ValueError("Dialog binding mismatch")
    if "messages" not in row:
        raise ValueError("Invalid dialog row")
    history = DialogHistory(dialog_id, row["messages"])
    return run_sleep_once(model, store, dialog_scope(dialog_id), history,
                          core_limit=8192, allow_publish=True,
                          should_cancel=should_cancel)
