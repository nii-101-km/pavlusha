"""One volatile memory-core draft per trusted editor, with explicit publication grants."""
from uuid import uuid4

from .memory_store import Conflict, MemoryStore

__all__ = ["CoreEditor", "GlobalCoreEditor", "Conflict"]

_MAX_SCOPE = 128
_MAX_INTEGER = 2**63 - 1
_ALLOWED_CONTROLS = frozenset("\t\n\r")


class DraftUnavailable(ValueError):
    """The editor has no matching live draft."""


class DraftTooLarge(ValueError):
    """The measured draft exceeds the configured core limit."""


class PublishDenied(PermissionError):
    """The host did not grant publication for this editor."""


def _is_plain_int(value):
    return type(value) is int


def _validate_scope_name(name):
    if type(name) is not str:
        raise ValueError("Invalid individual scope")
    if (not name or name != name.strip() or len(name) > _MAX_SCOPE
            or not name.isprintable() or name.casefold() == "global"):
        raise ValueError("Invalid individual scope")
    return name


def _validate_store(store):
    if not isinstance(store, MemoryStore):
        raise ValueError("Invalid store")
    store.ensure_open()


def _validate_limit(limit):
    if not _is_plain_int(limit) or limit <= 0:
        raise ValueError("Invalid limit")
    return limit


def _validate_count_callable(count):
    if not callable(count):
        raise ValueError("Invalid count callable")
    return count


def _validate_grant(value, field):
    if type(value) is not bool:
        raise ValueError(f"{field} must be boolean")
    return value


def _validate_version(value, field="version"):
    if not _is_plain_int(value) or not 0 <= value <= _MAX_INTEGER:
        raise ValueError(f"Invalid {field}")
    return value


def _validate_content(content):
    if type(content) is not str:
        raise ValueError("Invalid core content")
    if not content.strip():
        raise ValueError("Invalid core content")
    for ch in content:
        code = ord(ch)
        if (code < 32 and ch not in _ALLOWED_CONTROLS) or 127 <= code <= 159:
            raise ValueError("Invalid core content")
    try:
        content.encode("utf-8")
    except UnicodeError:
        raise ValueError("Invalid core content") from None
    return content


class _CoreEditorBase:
    """Shared draft logic; subclasses bind the scope and grant."""

    def __init__(self, store, scope_name, *, limit, count, allow_publish, grant_field='allow_publish'):
        _validate_store(store)
        self._limit = _validate_limit(limit)
        self._count = _validate_count_callable(count)
        self._allow_publish = _validate_grant(allow_publish, grant_field)
        self._grant_field = grant_field
        self._scope = store.scope(scope_name)
        self._draft = None

    def session_identity(self, workdir, session_dir):
        store = self._scope.store
        if store.path is not None and any(store.path.is_relative_to(root) for root in (workdir, session_dir)):
            raise ValueError("Keep the editing database outside the workspace and session")
        return {"store_id": store.store_id, "scope": self._scope.name,
                self._grant_field: self._allow_publish, "limit": self._limit}

    # -- helpers -----------------------------------------------------
    def _current_version(self):
        try:
            return self._scope.core()["version"]
        except KeyError:
            raise ValueError("Memory core unavailable") from None

    def _measure(self, content):
        try:
            size = self._count(content)
        except Exception:
            raise ValueError("Invalid count result") from None
        if not _is_plain_int(size) or size < 0:
            raise ValueError("Invalid count result")
        return size

    @staticmethod
    def _draft_id_of(draft):
        if type(draft) is str:
            return draft
        if type(draft) is dict:
            value = draft.get("draft_id")
            if type(value) is str and value:
                return value
        raise DraftUnavailable("Unknown draft")

    def _lookup(self, draft):
        draft_id = self._draft_id_of(draft)
        with self._scope.store._lock:
            record = self._draft
            if record is None or record["draft_id"] != draft_id:
                raise DraftUnavailable("Unknown draft")
            return record

    def _metadata(self, record, size):
        if self._draft is not record:
            raise DraftUnavailable("Superseded draft")
        current = self._current_version()
        return {
            "draft_id": record["draft_id"],
            "valid": size <= self._limit and record["base"] == record["expected"] == current,
            "size": size,
            "limit": self._limit,
            "current": current,
            "expected": record["expected"],
        }

    def read(self, version=None):
        if version is not None:
            _validate_version(version)
        try:
            result = self._scope.core(version)
        except KeyError:
            raise ValueError("Unknown memory core") from None
        return {"version": result["version"], "content": result["content"]}

    def prepare(self, content, expected):
        _validate_content(content)
        _validate_version(expected, "expected")
        base = self._current_version()
        size = self._measure(content)
        record = dict(draft_id=uuid4().hex, content=content, expected=expected, base=base)
        with self._scope.store._lock:
            self._draft = record
            return self._metadata(record, size)

    def validate(self, draft):
        record = self._lookup(draft)
        size = self._measure(record["content"])
        with self._scope.store._lock:
            return self._metadata(record, size)

    def commit(self, draft):
        record = self._lookup(draft)
        if not self._allow_publish:
            raise PublishDenied("Core publish is not granted")
        # Count outside the store lock. A newer draft may supersede this one
        # while the host tokenizer runs. Recheck identity before publishing.
        size = self._measure(record["content"])
        with self._scope.store._lock:
            metadata = self._metadata(record, size)
            if not record["base"] == record["expected"] == metadata["current"]:
                raise Conflict("Memory core changed")
            if size > self._limit:
                raise DraftTooLarge("Core draft exceeds limit")
            version = self._scope.publish(record["content"], record["expected"])["version"]
            self._draft = None
            return dict(metadata, current=version, version=version)


class CoreEditor(_CoreEditorBase):
    """Trusted editor for one personal (non-global) memory core."""

    def __init__(self, store, individual_scope, *, limit, count, allow_publish=False):
        _validate_scope_name(individual_scope)
        super().__init__(store, individual_scope, limit=limit,
                         count=count, allow_publish=allow_publish)


class GlobalCoreEditor(_CoreEditorBase):
    """Trusted editor bound only to the literal ``global`` core.

    ``allow_global_publish`` is a strict bool, independent of any
    note-write grant.  When it is not ``True``, ``commit`` is denied
    before any publish attempt; ``read``/``prepare``/``validate``
    remain available.
    """

    def __init__(self, store, *, limit, count, allow_global_publish=False):
        super().__init__(store, "global", limit=limit,
                         count=count, allow_publish=allow_global_publish,
                         grant_field='allow_global_publish')
