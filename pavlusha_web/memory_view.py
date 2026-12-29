"""Read-only memory adapter for Pavlusha 0.16.

Exposes only the public ``Scope.browse`` / ``Scope.read`` operations on
trusted, pre-bound scopes.  No files are opened, no paths are accepted,
and no mutating or private store APIs are used.
"""

from pavlusha.services.memory_store import Scope

_ALLOWED_SCOPES = ("individual", "global")
_MAX_OFFSET = 2**31 - 1
_MAX_QUERY_CHARS = 256
_LIST_PAGE = 20
_LIST_FETCH = 21
_READ_CHUNK = 8000
_MAX_SOURCES = 20
_MAX_SOURCE_CHARS = 256


def _fail():
    raise ValueError("Invalid request")


def _is_plain_int(value):
    return type(value) is int


def _validate_offset(value):
    if not _is_plain_int(value) or not 0 <= value <= _MAX_OFFSET:
        _fail()
    return value


def _validate_version(value):
    if not _is_plain_int(value) or not 1 <= value <= _MAX_OFFSET:
        _fail()
    return value


class MemoryView:
    def __init__(self, scopes):
        if not isinstance(scopes, dict) or not scopes:
            _fail()
        for name, scope in scopes.items():
            if type(name) is not str or name not in _ALLOWED_SCOPES:
                _fail()
            if not isinstance(scope, Scope):
                _fail()
            if name == "global" and scope.name != "global":
                _fail()
            if name == "individual" and scope.name.strip().lower() == "global":
                _fail()
        self._scopes = dict(scopes)

    # -- helpers -----------------------------------------------------
    def _scope(self, value):
        if type(value) is not str or value not in self._scopes:
            _fail()
        return self._scopes[value]

    @staticmethod
    def _exact_keys(data, expected):
        if set(data.keys()) != set(expected):
            _fail()

    # -- entry point -------------------------------------------------
    def query(self, data):
        if not isinstance(data, dict):
            _fail()
        op = data.get("op")
        if type(op) is not str:
            _fail()
        try:
            if op == "scopes":
                return self._scopes_op(data)
            if op == "list":
                return self._list_op(data)
            if op == "read":
                return self._read_op(data)
        except ValueError:
            raise
        except Exception:
            _fail()
        _fail()

    def _scopes_op(self, data):
        self._exact_keys(data, {"op"})
        return {"scopes": [name for name in _ALLOWED_SCOPES if name in self._scopes]}

    def _list_op(self, data):
        self._exact_keys(data, {"op", "scope", "area", "query", "parent_id", "offset"})
        scope = self._scope(data["scope"])
        area = data["area"]
        if type(area) is not str or area not in ("active", "archive", "all"):
            _fail()
        raw_query = data["query"]
        if type(raw_query) is not str:
            _fail()
        trimmed = raw_query.strip()
        if len(trimmed) > _MAX_QUERY_CHARS:
            _fail()
        parent_id = data["parent_id"]
        if parent_id is not None and (type(parent_id) is not str or not parent_id):
            _fail()
        if trimmed and parent_id is not None:
            _fail()
        offset = _validate_offset(data["offset"])
        try:
            rows = scope.browse(
                parent_id=parent_id,
                query=None if not trimmed else trimmed,
                area=area,
                limit=_LIST_FETCH,
                offset=offset,
            )
        except Exception:
            _fail()
        if type(rows) is not list or len(rows) > _LIST_FETCH:
            _fail()
        items = []
        for row in rows[:_LIST_PAGE]:
            if not isinstance(row, dict):
                _fail()
            try:
                rid, title, version, archived = row["id"], row["title"], row["version"], row["archived"]
            except Exception:
                _fail()
            if type(rid) is not str or not rid or type(title) is not str:
                _fail()
            if not _is_plain_int(version) or version < 1:
                _fail()
            if type(archived) is not bool:
                _fail()
            items.append({"id": rid, "title": title, "version": version, "archived": archived})
        return {"items": items, "more": len(rows) > _LIST_PAGE}

    def _read_op(self, data):
        self._exact_keys(data, {"op", "scope", "id", "offset", "version"})
        scope = self._scope(data["scope"])
        entry_id = data["id"]
        if type(entry_id) is not str or not entry_id:
            _fail()
        offset = _validate_offset(data["offset"])
        version = _validate_version(data["version"])
        try:
            record = scope.read(entry_id)
        except Exception:
            _fail()
        if not isinstance(record, dict):
            _fail()
        try:
            rid = record["id"]
            title = record["title"]
            content = record["content"]
            rec_version = record["version"]
            updated_at = record["updated_at"]
            sources = record["sources"]
        except Exception:
            _fail()
        if rid != entry_id or type(title) is not str or type(content) is not str:
            _fail()
        if not _is_plain_int(rec_version) or rec_version != version:
            _fail()
        if not _is_plain_int(updated_at) or updated_at < 0:
            _fail()
        if record.get("deleted"):
            _fail()
        if type(sources) is not list or any(type(s) is not str for s in sources):
            _fail()
        chunk = content[offset:offset + _READ_CHUNK]
        return {
            "id": rid,
            "title": title,
            "version": rec_version,
            "content": chunk,
            "more": offset + _READ_CHUNK < len(content),
            "updated_ms": updated_at // 1_000_000,
            "sources": [s[:_MAX_SOURCE_CHARS] for s in sources[:_MAX_SOURCES]],
        }
