"""Internal MetaPavlusha note operations.

Thin, non-programmatic wrapper over an already-bound NoteEditor. It never
opens or closes a store, never selects a scope/path/database, and exposes
no delete, publish, scope switching, sleep, history, network or programmatic
invocation. Each declared tool delegates exactly once to
``editor.invoke`` with a name fixed at declaration time.
"""
from copy import deepcopy

from pavcore import ToolModule
from pavcore.tools import Outcome, declare

from ..services.memory_store import Conflict

__all__ = ["MetaNotes"]

_MAX_TITLE = 256
_MAX_CONTENT = 32000
_MAX_REF = 256
_MAX_REFS = 64
_MAX_INTEGER = 2**31 - 1

_ID = {"type": "string", "minLength": 1, "maxLength": _MAX_REF}
_TITLE = {"type": "string", "minLength": 1, "maxLength": _MAX_TITLE}
_CONTENT = {"type": "string", "maxLength": _MAX_CONTENT}
_PARENT_ID = {"anyOf": [dict(_ID), {"type": "null"}]}
_REFS = {
    "type": "array", "maxItems": _MAX_REFS, "uniqueItems": True,
    "items": dict(_ID),
}
_EXPECTED = {"type": "integer", "minimum": 1, "maximum": _MAX_INTEGER}
_VERSION = {"type": "integer", "minimum": 1, "maximum": _MAX_INTEGER}
_OFFSET = {"type": "integer", "minimum": 0, "maximum": _MAX_INTEGER}

_CONFLICT_DETAIL = (
    "The note changed since it was read. Reread the note and retry "
    "with its current version."
)


class MetaNotes(ToolModule):
    """Eight note-editing tools bound to one pre-bound NoteEditor."""

    def __init__(self, editor):
        if not callable(getattr(editor, "invoke", None)):
            raise TypeError("MetaNotes requires an already-bound NoteEditor")
        self._editor = editor
        super().__init__("meta_notes", [
            declare(
                "memory_create",
                "Create a note in the bound scope.",
                {"title": _TITLE, "content": _CONTENT,
                 "parent_id": _PARENT_ID, "links": _REFS, "sources": _REFS},
                ("title",), self._handler("memory_create")),
            declare(
                "memory_update",
                "Update title, content and/or sources of a note at an expected version.",
                {"id": _ID, "expected": _EXPECTED, "title": _TITLE,
                 "content": _CONTENT, "sources": _REFS},
                ("id", "expected"), self._handler("memory_update")),
            declare(
                "memory_move",
                "Move a note to a new parent, or to no parent when parent_id is null.",
                {"id": _ID, "expected": _EXPECTED, "parent_id": _PARENT_ID},
                ("id", "expected", "parent_id"), self._handler("memory_move")),
            declare(
                "memory_link",
                "Replace the links of a note at an expected version.",
                {"id": _ID, "expected": _EXPECTED, "links": _REFS},
                ("id", "expected", "links"), self._handler("memory_link")),
            declare(
                "memory_archive",
                "Archive a note at an expected version.",
                {"id": _ID, "expected": _EXPECTED},
                ("id", "expected"), self._handler("memory_archive")),
            declare(
                "memory_restore",
                "Restore an archived note at an expected version.",
                {"id": _ID, "expected": _EXPECTED},
                ("id", "expected"), self._handler("memory_restore")),
            declare(
                "memory_versions",
                "List recent versions of a note, newest first.",
                {"id": _ID, "offset": _OFFSET},
                ("id",), self._handler("memory_versions")),
            declare(
                "memory_revert",
                "Revert a note to a previous version, creating a new revision.",
                {"id": _ID, "expected": _EXPECTED, "version": _VERSION},
                ("id", "expected", "version"), self._handler("memory_revert")),
        ])

    def session_identity(self, workdir, session_dir):
        return self._editor.session_identity(workdir, session_dir)

    def _handler(self, name):
        # Bind the operation name now; caller-supplied args can never
        # select a different operation.
        def invoke(args, context):
            try:
                result = self._editor.invoke(name, deepcopy(args))
            except Conflict:
                # Conflict subclasses ValueError, so it must be caught first.
                return Outcome({"error": "version_conflict",
                                "detail": _CONFLICT_DETAIL})
            except ValueError:
                # Generic only: never leak exception text or scope details.
                return Outcome({"error": "invalid_edit"})
            # Any other exception (storage/IO/uncertain) propagates so the
            # pending action is not marked complete. No retry is attempted.
            return Outcome(result)
        return invoke
