"""Trusted manual editors bound to one personal or global memory scope."""
from .memory_store import Conflict

__all__ = ["NoteEditor", "GlobalNoteEditor", "Conflict"]

_MAX_SCOPE = 128
_MAX_TITLE = 256
_MAX_CONTENT = 32000
_MAX_REF = 256
_MAX_REFS = 64
_MAX_VERSIONS = 50
_MAX_LOOKUP_LIMIT = 50
_DEFAULT_LOOKUP_LIMIT = 20
_MAX_READ_CONTENT = 8000
_MAX_QUERY = 32000
_MAX_INTEGER = 2**31 - 1

_WRITE_KEYS = ("id", "title", "version", "archived", "deleted")


def _is_plain_int(value):
    return type(value) is int


def _has_control(text):
    return not text.isprintable()


def _validate_text(value, *, max_len, field, allow_empty=False, allow_control=False):
    if type(value) is not str or len(value) > max_len or (not allow_control and _has_control(value)):
        raise ValueError(f"Invalid {field}")
    if allow_control:
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise ValueError(f"Invalid {field}") from None
    if not allow_empty and not value.strip():
        raise ValueError(f"Invalid {field}")
    return value


def _validate_id(value):
    return _validate_text(value, max_len=_MAX_REF, field="id")


def _validate_expected(value):
    if not _is_plain_int(value) or not 1 <= value <= _MAX_INTEGER:
        raise ValueError("Invalid expected version")
    return value


def _validate_version(value):
    if not _is_plain_int(value) or not 1 <= value <= _MAX_INTEGER:
        raise ValueError("Invalid version")
    return value


def _validate_refs(value, field):
    if type(value) is not list or len(value) > _MAX_REFS:
        raise ValueError(f"Invalid {field}")
    seen = set()
    for item in value:
        _validate_text(item, max_len=_MAX_REF, field=field)
        if item in seen:
            raise ValueError(f"Invalid {field}")
        seen.add(item)
    return list(value)


def _validate_parent(value, *, allow_none):
    if value is None:
        if allow_none:
            return None
        raise ValueError("Invalid parent_id")
    return _validate_text(value, max_len=_MAX_REF, field="parent_id")


def _exact_fields(args, required, optional=()):
    allowed = set(required) | set(optional)
    if set(args) - allowed:
        raise ValueError("Unexpected fields")
    if set(required) - set(args):
        raise ValueError("Missing required fields")


class NoteEditor:
    def __init__(self, store, individual_scope):
        if type(individual_scope) is not str:
            raise ValueError("Invalid individual scope")
        if (not individual_scope or individual_scope != individual_scope.strip()
                or len(individual_scope) > _MAX_SCOPE or _has_control(individual_scope)
                or individual_scope.casefold() == "global"):
            raise ValueError("Invalid individual scope")
        if store is None or not callable(getattr(store, "scope", None)):
            raise ValueError("Invalid store")
        # Bind exactly once; no scope is ever taken from invoke() args.
        self._scope = store.scope(individual_scope)

    def session_identity(self, workdir, session_dir):
        store = self._scope.store
        if store.path is not None and any(store.path.is_relative_to(root) for root in (workdir, session_dir)):
            raise ValueError("Keep the editing database outside the workspace and session")
        return {"store_id": store.store_id, "scope": self._scope.name}

    def _call(self, func, *args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Conflict:
            raise
        except KeyError:
            # Do not expose whether an ID exists in another scope or at all.
            raise ValueError("Entry unavailable") from None

    @staticmethod
    def _minimal(item):
        return {k: item[k] for k in _WRITE_KEYS}

    # -- dispatch ----------------------------------------------------
    def invoke(self, name, args):
        if type(name) is not str or type(args) is not dict:
            raise ValueError("Invalid invocation")
        handler = {
            "memory_create": self._create,
            "memory_update": self._update,
            "memory_move": self._move,
            "memory_link": self._link,
            "memory_archive": self._archive,
            "memory_restore": self._restore,
            "memory_versions": self._versions,
            "memory_revert": self._revert,
        }.get(name)
        if handler is None:
            raise ValueError("Unknown operation")
        if name == "memory_versions":
            return handler(args)
        # Mutations: audit in the same transaction as the revision.
        # Scope methods nest as savepoints; an audit failure (or an
        # outer rollback) therefore rolls back the revision too.
        with self._scope.store.transaction():
            result = handler(args)
            self._scope.store._record_audit(name, result["id"], result["version"])
            return result

    # -- read-only inspection (bound scope only; no side effects) ----
    def inspect(self, name, args):
        if type(name) is not str or type(args) is not dict:
            raise ValueError("Invalid invocation")
        handler = {
            "memory_list": self._inspect_list,
            "memory_search": self._inspect_search,
            "memory_read": self._inspect_read,
        }.get(name)
        if handler is None:
            raise ValueError("Unknown operation")
        return handler(args)

    @staticmethod
    def _page(args, *, default_area):
        area = args.get("area", default_area)
        if type(area) is not str or area not in ("active", "archive", "all"):
            raise ValueError("Invalid area")
        limit = args.get("limit", _DEFAULT_LOOKUP_LIMIT)
        if not _is_plain_int(limit) or not 1 <= limit <= _MAX_LOOKUP_LIMIT:
            raise ValueError("Invalid limit")
        offset = args.get("offset", 0)
        if not _is_plain_int(offset) or not 0 <= offset <= _MAX_INTEGER:
            raise ValueError("Invalid offset")
        return area, limit, offset

    def _inspect_list(self, args):
        _exact_fields(args, (), ("parent_id", "area", "limit", "offset"))
        parent_id = None
        if "parent_id" in args:
            parent_id = _validate_parent(args["parent_id"], allow_none=True)
        area, limit, offset = self._page(args, default_area="active")
        entries = self._call(self._scope.browse, parent_id=parent_id, area=area, limit=limit, offset=offset)
        return {"entries": [{"id": e["id"], "parent_id": e["parent_id"], "title": e["title"], "version": e["version"], "archived": bool(e["archived"])} for e in entries]}

    def _inspect_search(self, args):
        _exact_fields(args, ("query",), ("area", "limit", "offset"))
        query = _validate_text(args["query"], max_len=_MAX_QUERY, field="query")
        area, limit, offset = self._page(args, default_area="all")
        entries = self._call(self._scope.browse, query=query, area=area, limit=limit, offset=offset)
        return {"entries": [{"id": e["id"], "parent_id": e["parent_id"], "title": e["title"], "version": e["version"], "archived": bool(e["archived"])} for e in entries]}

    def _inspect_read(self, args):
        _exact_fields(args, ("id",), ("version", "offset"))
        offset = args.get("offset", 0)
        if not _is_plain_int(offset) or not 0 <= offset <= _MAX_INTEGER:
            raise ValueError("Invalid offset")
        if offset and "version" not in args:
            raise ValueError("Continuations require a fixed version")
        entry = _validate_id(args["id"])
        version = _validate_version(args["version"]) if "version" in args else None
        item = self._call(self._scope.read, entry, version)
        if item.get("deleted"):
            raise ValueError("Entry unavailable")
        content = item["content"]
        if type(content) is not str:
            raise ValueError("Entry unavailable")
        fields = ("id", "title", "version", "archived", "deleted", "parent_id", "links", "sources")
        return {**{key: item[key] for key in fields},
                "content": content[offset:offset + _MAX_READ_CONTENT], "characters": len(content)}

    def _create(self, args):
        _exact_fields(args, ("title",), ("content", "parent_id", "links", "sources"))
        title = _validate_text(args["title"], max_len=_MAX_TITLE, field="title")
        content = args.get("content", "")
        _validate_text(content, max_len=_MAX_CONTENT, field="content", allow_empty=True, allow_control=True)
        parent_id = _validate_parent(args["parent_id"], allow_none=True) if "parent_id" in args else None
        links = _validate_refs(args["links"], "links") if "links" in args else None
        sources = _validate_refs(args["sources"], "sources") if "sources" in args else None
        kwargs = {}
        if "parent_id" in args:
            kwargs["parent_id"] = parent_id
        if "links" in args:
            kwargs["links"] = links
        if "sources" in args:
            kwargs["sources"] = sources
        item = self._call(self._scope.create, title, content, **kwargs)
        return self._minimal(item)

    def _update(self, args):
        _exact_fields(args, ("id", "expected"), ("title", "content", "sources"))
        if not ({"title", "content", "sources"} & set(args)):
            raise ValueError("No fields to update")
        entry = _validate_id(args["id"])
        expected = _validate_expected(args["expected"])
        changes = {}
        if "title" in args:
            changes["title"] = _validate_text(args["title"], max_len=_MAX_TITLE, field="title")
        if "content" in args:
            _validate_text(args["content"], max_len=_MAX_CONTENT, field="content", allow_empty=True, allow_control=True)
            changes["content"] = args["content"]
        if "sources" in args:
            changes["sources"] = _validate_refs(args["sources"], "sources")
        item = self._call(self._scope.update, entry, expected, **changes)
        return self._minimal(item)

    def _move(self, args):
        _exact_fields(args, ("id", "expected", "parent_id"))
        entry = _validate_id(args["id"])
        expected = _validate_expected(args["expected"])
        parent_id = _validate_parent(args["parent_id"], allow_none=True)
        item = self._call(self._scope.update, entry, expected, parent_id=parent_id)
        return self._minimal(item)

    def _link(self, args):
        _exact_fields(args, ("id", "expected", "links"))
        entry = _validate_id(args["id"])
        expected = _validate_expected(args["expected"])
        links = _validate_refs(args["links"], "links")
        item = self._call(self._scope.update, entry, expected, links=links)
        return self._minimal(item)

    def _archive(self, args):
        _exact_fields(args, ("id", "expected"))
        entry = _validate_id(args["id"])
        expected = _validate_expected(args["expected"])
        return self._minimal(self._call(self._scope.update, entry, expected, archived=True))

    def _restore(self, args):
        _exact_fields(args, ("id", "expected"))
        entry = _validate_id(args["id"])
        expected = _validate_expected(args["expected"])
        return self._minimal(self._call(self._scope.update, entry, expected, archived=False))

    def _versions(self, args):
        _exact_fields(args, ("id",), ("offset",))
        entry = _validate_id(args["id"])
        offset = args.get("offset", 0)
        if not _is_plain_int(offset) or not 0 <= offset <= _MAX_INTEGER:
            raise ValueError("Invalid offset")
        page = self._scope.versions(entry, offset=offset, limit=_MAX_VERSIONS)
        if not page and (not offset or not self._scope.versions(entry, limit=1)):
            raise ValueError("Entry unavailable")
        return {"versions": [
            {"version": r["version"], "updated_at": r["updated_at"], "deleted": bool(r["deleted"])}
            for r in page
        ]}

    def _revert(self, args):
        _exact_fields(args, ("id", "expected", "version"))
        entry = _validate_id(args["id"])
        expected = _validate_expected(args["expected"])
        version = _validate_version(args["version"])
        item = self._call(self._scope.revert, entry, expected, version)
        return self._minimal(item)


class GlobalNoteEditor(NoteEditor):
    """Trusted editor bound only to the literal ``global`` scope.

    ``allow_global_write`` must be a strict bool. When it is not
    ``True``, every mutating operation is rejected in :meth:`invoke`
    before any handler, transaction or audit row; ``memory_versions``
    and :meth:`inspect` remain available as reads. All handlers and
    audit behaviour are reused from :class:`NoteEditor`.
    """

    def __init__(self, store, *, allow_global_write=False):
        if type(allow_global_write) is not bool:
            raise ValueError("allow_global_write must be boolean")
        if store is None or not callable(getattr(store, "scope", None)):
            raise ValueError("Invalid store")
        self._allow_global_write = allow_global_write
        # Bind exactly once to the literal global scope; no scope is
        # ever taken from invoke()/inspect() args.
        self._scope = store.scope("global")

    def session_identity(self, workdir, session_dir):
        identity = super().session_identity(workdir, session_dir)
        # Include the grant so resume cannot cross a changed grant,
        # even with an identical read-only allowlist.
        identity["allow_global_write"] = self._allow_global_write
        return identity

    def invoke(self, name, args):
        if not self._allow_global_write and (type(name) is not str or name != "memory_versions"):
            raise ValueError("Global writes are not granted")
        return super().invoke(name, args)
