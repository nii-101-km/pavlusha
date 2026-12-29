"""MetaPavlusha settings and meta-scope notes. Caller serializes all calls."""
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile

from pavlusha.services.memory_store import Conflict as _MemoryConflict, Scope
from .dialog_store import Conflict as _DialogConflict
from .memory_view import MemoryView

_FIELDS = ("max_tokens", "timeout", "temperature", "reasoning_effort", "agent_write")
_EFFORTS = frozenset({"default", "none", "minimal", "low", "medium", "high", "xhigh", "max"})
_HEX = set("0123456789abcdef")


def _fail():
    raise ValueError("Invalid request")


def _is_int(v):
    return type(v) is int


def _is_number(v):
    return type(v) is int or (type(v) is float and math.isfinite(v))


def validated_chat_settings(settings):
    """Return a fresh validated settings dict; no grant check."""
    if not isinstance(settings, dict) or set(settings.keys()) != set(_FIELDS):
        _fail()
    max_tokens = settings["max_tokens"]
    if not _is_int(max_tokens) or not 1 <= max_tokens <= 1048576:
        _fail()
    timeout = settings["timeout"]
    if not _is_number(timeout) or not 0 < timeout <= 3600:
        _fail()
    temperature = settings["temperature"]
    if not _is_number(temperature) or not 0 <= temperature <= 2:
        _fail()
    effort = settings["reasoning_effort"]
    if type(effort) is not str or effort not in _EFFORTS:
        _fail()
    agent_write = settings["agent_write"]
    if type(agent_write) is not bool:
        _fail()
    return {"max_tokens": max_tokens, "timeout": timeout, "temperature": temperature,
            "reasoning_effort": effort, "agent_write": agent_write}


def _validate_with_grant(settings, can_write):
    out = validated_chat_settings(settings)
    if out["agent_write"] and not can_write:
        _fail()
    return out


def _defaults_from_model(model):
    return validated_chat_settings(dict(max_tokens=model.max_tokens, timeout=min(model.timeout, 3600),
                                        temperature=model.temperature, reasoning_effort=model.reasoning_effort,
                                        agent_write=False))


def _no_dup(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError("duplicate")
        obj[k] = v
    return obj


class MetaSettings:
    def __init__(self, root, model, *, can_write=False):
        if type(can_write) is not bool:
            _fail()
        if isinstance(root, (str, os.PathLike)):
            root = Path(root)
        if not isinstance(root, Path):
            _fail()
        self._root = root
        self._can_write = can_write
        self._path = root / "settings.json"
        # Validate defaults eagerly (generic error only).
        self._defaults = _defaults_from_model(model)

    def query(self, data):
        if not isinstance(data, dict):
            _fail()
        op = data.get("op")
        if type(op) is not str:
            _fail()
        if op == "settings":
            if set(data.keys()) != {"op"}:
                _fail()
            version, settings = self._load()
            return {"version": version, "settings": settings, "can_write": self._can_write}
        if op == "save_settings":
            if set(data.keys()) != {"op", "expected", "settings"}:
                _fail()
            expected = data["expected"]
            if not _is_int(expected) or expected < 0:
                _fail()
            settings = _validate_with_grant(data["settings"], self._can_write)
            version, _current = self._load()
            if expected != version:
                raise _DialogConflict("Settings changed")
            new_version = version + 1
            self._persist(new_version, settings)
            return {"version": new_version, "settings": dict(settings), "can_write": self._can_write}
        _fail()

    def _load(self):
        if not self._path.exists() and not self._path.is_symlink():
            return 0, dict(self._defaults)
        if self._path.is_symlink() or not self._path.is_file():
            _fail()
        try:
            with self._path.open("rb") as stream:
                raw = stream.read(65537)
        except Exception:
            _fail()
        if len(raw) > 65536:
            _fail()
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dup)
        except Exception:
            _fail()
        if not isinstance(data, dict) or set(data.keys()) != {"version", "settings"}:
            _fail()
        version = data["version"]
        if not _is_int(version) or version < 0:
            _fail()
        try:
            settings = validated_chat_settings(data["settings"])
        except ValueError:
            _fail()
        if not self._can_write and settings["agent_write"]:
            settings = dict(settings, agent_write=False)
        return version, settings

    def _persist(self, version, settings):
        if not self._root.is_dir() or self._path.is_symlink():
            _fail()
        payload = json.dumps({"version": version, "settings": settings}, sort_keys=True, separators=(",", ":")).encode()
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=str(self._root))
            with os.fdopen(fd, "wb") as fh:
                if hasattr(os, "fchmod"):
                    os.fchmod(fh.fileno(), 0o600)
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            if self._path.is_symlink():
                _fail()
            os.replace(tmp, self._path)
            tmp = None
        except ValueError:
            raise
        except Exception:
            _fail()
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


class MetaNotesView(MemoryView):
    """MemoryView bound only to store.scope('meta')."""

    def __init__(self, store, *, allow_edit=False):
        if type(allow_edit) is not bool:
            _fail()
        try:
            scope = store.scope("meta")
        except Exception:
            _fail()
        if not isinstance(scope, Scope) or scope.name != "meta":
            _fail()
        self._scopes = {"meta": scope}
        self._editable_name = "meta"
        self._allow_edit = allow_edit
        self._create_cache = {}

    def query(self, data):
        if isinstance(data, dict) and data.get("op") == "create":
            return self._create_op(data)
        return super().query(data)

    def _create_op(self, data):
        if not self._allow_edit:
            _fail()
        self._exact_keys(data, {"op", "scope", "request_id", "title", "content"})
        if data["scope"] != "meta":
            _fail()
        request_id = data["request_id"]
        if type(request_id) is not str or len(request_id) != 32 or any(c not in _HEX for c in request_id):
            _fail()
        title = self._validate_text(data["title"], max_len=256, nonblank=True)
        content = self._validate_text(data["content"], max_len=64000)
        digest = hashlib.sha256(json.dumps(
            {"op": "create", "scope": "meta", "request_id": request_id, "title": title, "content": content},
            sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        cached = self._create_cache.get(request_id)
        if cached is not None:
            if cached[0] != digest:
                raise _MemoryConflict("Duplicate request")
            return dict(cached[1])
        try:
            result = self._scopes["meta"].create(title, content)
        except _MemoryConflict:
            raise
        except Exception:
            _fail()
        if not isinstance(result, dict):
            _fail()
        try:
            rid, version, archived = result["id"], result["version"], result["archived"]
        except Exception:
            _fail()
        if type(rid) is not str or not rid or not _is_int(version) or version < 1 or type(archived) is not bool:
            _fail()
        response = {"id": rid, "version": version, "archived": archived}
        self._create_cache[request_id] = (digest, dict(response))
        return response
