"""Read-only by default. Editing is explicitly granted to one bound individual scope."""

from pavlusha.services.memory_store import Conflict, Scope

_ALLOWED_SCOPES = ("individual", "global")
_MAX_OFFSET = 2**31 - 1
_MAX_QUERY_CHARS = 256
_LIST_PAGE = 20
_LIST_FETCH = 21
_READ_CHUNK = 8000
_MAX_SOURCES = 20
_MAX_SOURCE_CHARS = 256
_MAX_TITLE_CHARS = 256
_MAX_CONTENT_CHARS = 64000
_VERSION_PAGE = 20
_VERSION_FETCH = 21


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
    def __init__(self, scopes, *, allow_edit=False):
        if type(allow_edit) is not bool:
            _fail()
        if not isinstance(scopes, dict) or not scopes:
            _fail()
        for name, scope in scopes.items():
            if type(name) is not str or name not in _ALLOWED_SCOPES:
                _fail()
            if not isinstance(scope, Scope):
                _fail()
            if name == "global" and scope.name != "global":
                _fail()
            if name == "individual" and scope.name.strip().casefold() in {"global", "meta"}:
                _fail()
        if allow_edit and "individual" not in scopes:
            _fail()
        self._scopes = dict(scopes)
        self._allow_edit = allow_edit
        self._editable_name = 'individual'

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
            if op == "versions":
                return self._versions_op(data)
            if op == "revision":
                return self._revision_op(data)
            if op == "edit":
                return self._edit_op(data)
            if op == "update":
                return self._update_op(data)
            if op == "archive":
                return self._archive_op(data)
        except ValueError:
            raise
        except Exception:
            _fail()
        _fail()

    def _scopes_op(self, data):
        self._exact_keys(data, {"op"})
        if "meta" in self._scopes:
            result = {"scopes": ["meta"]}
        else:
            result = {"scopes": [name for name in _ALLOWED_SCOPES if name in self._scopes]}
        if self._allow_edit:
            result["editable"] = [self._editable_name]
        return result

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
        return self._chunk(record, entry_id, version, offset)

    @staticmethod
    def _chunk(record, entry_id, version, offset):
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

    # -- editing helpers --------------------------------------------
    def _require_editable(self, data):
        if not self._allow_edit:
            _fail()
        if data.get("scope") != self._editable_name:
            _fail()
        scope = self._scopes.get(self._editable_name)
        if scope is None:
            _fail()
        return scope

    @staticmethod
    def _validate_entry_id(value):
        if type(value) is not str or len(value) != 32 or any(c not in "0123456789abcdef" for c in value):
            _fail()
        return value

    def _verify_live(self, scope, entry_id, expected):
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
            archived = record["archived"]
        except Exception:
            _fail()
        if rid != entry_id or type(title) is not str or type(content) is not str:
            _fail()
        if not _is_plain_int(rec_version):
            _fail()
        if type(archived) is not bool:
            _fail()
        if record.get("deleted"):
            _fail()
        if rec_version != expected:
            raise Conflict("Memory entry changed")
        return record

    @staticmethod
    def _validate_text(value, *, max_len, nonblank=False):
        if type(value) is not str or len(value) > max_len or "\x00" in value:
            _fail()
        if nonblank and not value.strip():
            _fail()
        try:
            value.encode("utf-8")
        except Exception:
            _fail()
        return value

    def _apply_update(self, scope, entry_id, expected, **changes):
        try:
            result = scope.update(entry_id, expected, **changes)
        except Conflict:
            raise
        except Exception:
            _fail()
        if not isinstance(result, dict):
            _fail()
        try:
            rid = result["id"]
            version = result["version"]
            archived = result["archived"]
        except Exception:
            _fail()
        if rid != entry_id or not _is_plain_int(version) or version < 1 or type(archived) is not bool:
            _fail()
        return {"id": rid, "version": version, "archived": archived}

    # -- editing ops --------------------------------------------------
    def _versions_op(self, data):
        self._exact_keys(data, {"op", "scope", "id", "expected", "offset"})
        scope = self._require_editable(data)
        entry_id = self._validate_entry_id(data["id"])
        expected = _validate_version(data["expected"])
        offset = _validate_offset(data["offset"])
        record = self._verify_live(scope, entry_id, expected)
        try:
            rows = scope.versions(entry_id, limit=_VERSION_FETCH, offset=offset)
        except Exception:
            _fail()
        if type(rows) is not list or len(rows) > _VERSION_FETCH:
            _fail()
        items = []
        for row in rows[:_VERSION_PAGE]:
            if not isinstance(row, dict):
                _fail()
            try:
                version = row["version"]
                updated_at = row["updated_at"]
                deleted = row["deleted"]
            except Exception:
                _fail()
            if not _is_plain_int(version) or version < 1 or not _is_plain_int(updated_at) or updated_at < 0:
                _fail()
            if type(deleted) is bool:
                deleted_bool = deleted
            elif _is_plain_int(deleted) and deleted in (0, 1):
                deleted_bool = bool(deleted)
            else:
                _fail()
            items.append({"version": version, "updated_ms": updated_at // 1_000_000, "deleted": deleted_bool})
        self._verify_live(scope, entry_id, expected)
        return {"title": record["title"], "items": items, "more": len(rows) > _VERSION_PAGE}

    def _revision_op(self, data):
        self._exact_keys(data, {"op", "scope", "id", "expected", "version", "offset"})
        scope = self._require_editable(data)
        entry_id = self._validate_entry_id(data["id"])
        expected = _validate_version(data["expected"])
        version = _validate_version(data["version"])
        offset = _validate_offset(data["offset"])
        if version >= expected:
            _fail()
        self._verify_live(scope, entry_id, expected)
        try:
            record = scope.read(entry_id, version=version)
        except Exception:
            _fail()
        self._verify_live(scope, entry_id, expected)
        return self._chunk(record, entry_id, version, offset)

    def _edit_op(self, data):
        self._exact_keys(data, {"op", "scope", "id", "expected"})
        scope = self._require_editable(data)
        entry_id = self._validate_entry_id(data["id"])
        expected = _validate_version(data["expected"])
        record = self._verify_live(scope, entry_id, expected)
        if len(record["content"]) > _MAX_CONTENT_CHARS or len(record["title"]) > _MAX_TITLE_CHARS:
            _fail()
        return {"id": entry_id, "title": record["title"], "content": record["content"],
                "version": record["version"], "archived": record["archived"]}

    def _update_op(self, data):
        self._exact_keys(data, {"op", "scope", "id", "expected", "title", "content"})
        scope = self._require_editable(data)
        entry_id = self._validate_entry_id(data["id"])
        expected = _validate_version(data["expected"])
        title = self._validate_text(data["title"], max_len=_MAX_TITLE_CHARS, nonblank=True)
        content = self._validate_text(data["content"], max_len=_MAX_CONTENT_CHARS)
        record = self._verify_live(scope, entry_id, expected)
        if len(record["content"]) > _MAX_CONTENT_CHARS or len(record["title"]) > _MAX_TITLE_CHARS:
            _fail()
        return self._apply_update(scope, entry_id, expected, title=title, content=content)

    def _archive_op(self, data):
        self._exact_keys(data, {"op", "scope", "id", "expected", "archived"})
        scope = self._require_editable(data)
        entry_id = self._validate_entry_id(data["id"])
        expected = _validate_version(data["expected"])
        archived = data["archived"]
        if type(archived) is not bool:
            _fail()
        self._verify_live(scope, entry_id, expected)
        return self._apply_update(scope, entry_id, expected, archived=archived)
