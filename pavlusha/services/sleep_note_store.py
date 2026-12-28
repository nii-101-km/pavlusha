"""Trusted host primitive for persisting a validated sleep note.

Only a :class:`SleepNote` already validated by the host (e.g. via
``format_sleep_note``) and a host-generated source reference may be
persisted.  No model input, scope or id is taken from the note: the
scope is bound once through :class:`NoteEditor` and every write goes
through ``NoteEditor.invoke`` so the existing audit and transaction
behaviour applies.  All writes for one call happen in one outer
``store.transaction()``; nested ``NoteEditor`` transactions are
savepoints, so an outer rollback also undoes them.

Grants are strict booleans and default to deny.  Refuting a note
additionally requires ``allow_refutation=True``.  A refutation is
accepted only when the exact ``(id, version)`` is present in the
current ``recent_hypotheses`` of the bound personal scope and the
new note is a ``[Fact]`` / ``[Факт]``.  Errors never echo titles,
content or source values.
"""
from .memory_store import Conflict, MemoryStore
from .note_editor import NoteEditor
from .sleep_note import SleepNote

__all__ = ["persist_sleep_note", "Conflict"]

_MAX_TITLE = 256
_MAX_CONTENT = 4000
_MAX_SOURCE = 256
_MAX_ID = 256
_MAX_VERSION = 2**31 - 1
_FACT_PREFIXES = ("[Fact] ", "[Факт] ")
_HYPOTHESIS_PREFIXES = ("[Hypothesis] ", "[Предположение] ")
_ALL_PREFIXES = _FACT_PREFIXES + _HYPOTHESIS_PREFIXES
_HEX = frozenset("0123456789abcdef")


def _invalid():
    raise ValueError("Invalid sleep note") from None


def _conflict():
    raise Conflict("Sleep note conflict") from None


def _is_plain_int(value):
    return type(value) is int


def _validate_grant(value, name):
    if type(value) is not bool:
        raise ValueError(f"{name} must be boolean") from None
    return value


def _validate_source(source):
    if (type(source) is not str or not source.strip() or len(source) > _MAX_SOURCE
            or not source.isprintable()):
        raise ValueError("Invalid source") from None
    try:
        source.encode("utf-8")
    except UnicodeError:
        raise ValueError("Invalid source") from None
    return source


def _validate_note(note):
    if type(note) is not SleepNote:
        _invalid()
    title, content, refutes = note.title, note.content, note.refutes
    if type(title) is not str or not title.strip() or len(title) > _MAX_TITLE or not title.isprintable():
        _invalid()
    if type(content) is not str or not content.strip() or len(content) > _MAX_CONTENT:
        _invalid()
    try:
        title.encode("utf-8"); content.encode("utf-8")
    except UnicodeError:
        _invalid()
    if not any(title.startswith(p) and title[len(p):].strip() for p in _ALL_PREFIXES):
        _invalid()
    if type(refutes) is not tuple or len(refutes) not in (0, 2):
        _invalid()
    if refutes:
        if not title.startswith(_FACT_PREFIXES):
            _invalid()
        rid, version = refutes
        if (type(rid) is not str or not rid.strip() or len(rid) > _MAX_ID
                or not rid.isprintable()):
            _invalid()
        if not _is_plain_int(version) or not 1 <= version <= _MAX_VERSION:
            _invalid()
    return note


def _check_write_result(result, *, expected_id=None, expected_version=None, archived=None):
    """Verify a NoteEditor.invoke result actually describes a write."""
    if type(result) is not dict or set(result) != {"id", "title", "version", "archived", "deleted"}:
        _conflict()
    rid, version = result["id"], result["version"]
    if (type(rid) is not str or len(rid) != 32 or any(c not in _HEX for c in rid)
            or not _is_plain_int(version) or version < 1
            or type(result["archived"]) is not bool or type(result["deleted"]) is not bool
            or result["deleted"]):
        _conflict()
    if expected_id is not None and rid != expected_id:
        _conflict()
    if expected_version is not None and version != expected_version:
        _conflict()
    if archived is not None and result["archived"] is not archived:
        _conflict()
    return rid, version


def _read_current(scope, note_id):
    try:
        row = scope.read(note_id)
    except KeyError:
        _conflict()
    if type(row) is not dict:
        _conflict()
    return row


def persist_sleep_note(store, individual_scope, note, *, source, allow_note_write=False, allow_refutation=False):
    """Persist a host-validated ``SleepNote`` in a personal scope.

    Returns the minimal ``{"id": ..., "version": ...}`` of the created
    note.  Raises ``ValueError`` for invalid input or a missing grant
    and :class:`Conflict` for a stale, moved, ineligible or otherwise
    unverifiable refutation target or write.  No raw title, content or
    source value appears in any error message.
    """
    allow_note_write = _validate_grant(allow_note_write, "allow_note_write")
    allow_refutation = _validate_grant(allow_refutation, "allow_refutation")
    if not allow_note_write:
        raise ValueError("Sleep note write not granted") from None
    if not isinstance(store, MemoryStore):
        raise ValueError("Invalid store") from None
    note = _validate_note(note)
    source = _validate_source(source)
    if note.refutes and not allow_refutation:
        raise ValueError("Sleep note refutation not granted") from None
    # Bind once to the personal scope; NoteEditor rejects global scopes
    # and never takes a scope from call arguments.
    editor = NoteEditor(store, individual_scope)
    scope = store.scope(individual_scope)
    with store.transaction():
        links = []
        if note.refutes:
            target_id, target_version = note.refutes
            eligible = scope.recent_hypotheses()
            if not any((row["id"], row["version"]) == note.refutes for row in eligible):
                _conflict()
            current = _read_current(scope, target_id)
            if current["version"] != target_version:
                _conflict()
            links = [target_id]

        created = editor.invoke("memory_create", {
            "title": note.title, "content": note.content, "sources": [source], "links": links,
        })
        new_id, version = _check_write_result(created, expected_version=1, archived=False)
        if note.refutes:
            new_links = [*current["links"], new_id]
            linked = editor.invoke("memory_link", {
                "id": target_id, "expected": target_version, "links": new_links,
            })
            _check_write_result(linked, expected_id=target_id,
                                expected_version=target_version + 1, archived=False)
            archived = editor.invoke("memory_archive", {
                "id": target_id, "expected": target_version + 1,
            })
            _check_write_result(archived, expected_id=target_id,
                                expected_version=target_version + 2, archived=True)
            final = _read_current(scope, target_id)
            expected = dict(current, version=target_version + 2, links=new_links,
                            archived=True, updated_at=final["updated_at"])
            if final != expected:
                _conflict()

        saved = _read_current(scope, new_id)
        if (saved["version"] != version or saved["title"] != note.title
                or saved["content"] != note.content or saved["parent_id"] is not None
                or saved["sources"] != [source] or saved["links"] != links
                or saved["archived"] or saved["deleted"]):
            _conflict()
        return {"id": new_id, "version": version}
