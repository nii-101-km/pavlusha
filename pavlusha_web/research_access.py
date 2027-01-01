"""Scoped, paginated agent access to a single research project.

Stdlib-only. Borrows an already-opened ResearchStore bound to exactly one
validated project. Model-facing calls go through invoke(name, args) only;
no op/project/path/SQL is ever taken from the caller.
"""

from __future__ import annotations

import json
import re

from .research_context import public_text

__all__ = ["ResearchAccess"]

_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_DEFAULT_LIMIT = 8
_MAX_LIMIT = 20
_MAX_SERIALIZED = 128 * 1024


def _is_hex32(v):
    return type(v) is str and _HEX32.fullmatch(v) is not None


def _check_id(v, name):
    if not _is_hex32(v):
        raise ValueError(f"invalid {name}")
    return v


def _check_request_id(v):
    if not _is_hex32(v):
        raise ValueError("invalid request_id")
    return v


def _check_text(v, name):
    if type(v) is not str or not v.strip():
        raise ValueError(f"invalid {name}")
    return v


def _exact_keys(args, required, optional=()):
    if type(args) is not dict:
        raise ValueError("invalid args")
    allowed = set(required) | set(optional)
    if not set(required).issubset(args.keys()) or not set(args.keys()).issubset(allowed):
        raise ValueError("invalid args")
    return args


def _pagination(args):
    offset = args.get("offset", 0)
    limit = args.get("limit", _DEFAULT_LIMIT)
    if type(offset) is not int or offset < 0:
        raise ValueError("invalid offset")
    if type(limit) is not int or not 1 <= limit <= _MAX_LIMIT:
        raise ValueError("invalid limit")
    return offset, limit


def _page(items, offset, limit):
    total = len(items)
    page = items[offset : offset + limit]
    nxt = offset + limit if offset + limit < total else None
    return {"items": page, "total": total, "next_offset": nxt}


def _jsonable(result):
    if type(result) is not dict:
        raise ValueError("invalid result")
    try:
        text = json.dumps(
            result, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError):
        raise ValueError("invalid result") from None
    if len(text.encode("utf-8")) > _MAX_SERIALIZED:
        raise ValueError("result too large")
    return json.loads(text)


class ResearchAccess:
    def __init__(self, store, project, *, write=False):
        if type(write) is not bool:
            raise ValueError("invalid write")
        if store is None or not callable(getattr(store, "query", None)):
            raise ValueError("invalid store")
        _check_id(project, "project")
        self._store = store
        self._project = project
        self._write = write
        info = store.project_info(project)
        self._title = info["title"]
        self._question = info["question"]

    def session_identity(self):
        return {"store": self._store.store_id, "project": self._project, "write": self._write}

    # -- internal -----------------------------------------------------
    def _query(self, payload):
        try:
            result = self._store.query(payload)
        except ValueError:
            raise ValueError("invalid request") from None
        if type(result) is not dict:
            raise ValueError("invalid request")
        return result

    def _require_write(self):
        if not self._write:
            raise ValueError("write not permitted")

    # -- reads --------------------------------------------------------
    def _overview(self, args):
        _exact_keys(args, (), ("offset", "limit"))
        offset, limit = _pagination(args)
        proj = self._query({"op": "project", "project": self._project})
        hyps = self._query({"op": "hypotheses", "project": self._project})
        sources = proj.get("sources")
        runs = proj.get("runs")
        items = hyps.get("items")
        if type(sources) is not list or type(runs) is not list or type(items) is not list:
            raise ValueError("invalid request")
        return _jsonable(
            {
                "id": self._project,
                "title": self._title,
                "question": self._question,
                "sources": _page(sources, offset, limit),
                "runs": _page(runs, offset, limit),
                "hypotheses": _page(items, offset, limit),
            }
        )

    def _source(self, args):
        _exact_keys(args, ("source",), ("offset", "limit"))
        offset, limit = _pagination(args)
        source_id = _check_id(args["source"], "source")
        proj = self._query({"op": "project", "project": self._project})
        meta = next(
            (s for s in proj.get("sources", []) if type(s) is dict and s.get("id") == source_id), None
        )
        if meta is None:
            raise ValueError("source not found")
        data = self._query({"op": "source", "project": self._project, "source": source_id})
        csv_text = data.get("csv")
        if type(csv_text) is not str:
            raise ValueError("invalid request")
        lines = [{"line": i + 1, "text": line} for i, line in enumerate(csv_text.splitlines())]
        return _jsonable(
            {
                "id": meta.get("id"),
                "label": meta.get("label"),
                "version": meta.get("version"),
                "sha256": meta.get("sha256"),
                "lines": _page(lines, offset, limit),
            }
        )

    def _run(self, args):
        _exact_keys(args, ("run",), ("offset", "limit"))
        offset, limit = _pagination(args)
        run_id = _check_id(args["run"], "run")
        data = self._query({"op": "run", "project": self._project, "run": run_id})
        rows = data.get("rows")
        if type(rows) is not list or data.get("id") != run_id:
            raise ValueError("invalid request")
        return _jsonable(
            {
                "id": data.get("id"),
                "a": data.get("a"),
                "b": data.get("b"),
                "rows": _page(rows, offset, limit),
            }
        )

    def _hypothesis(self, args):
        _exact_keys(args, ("id",), ("offset", "limit"))
        offset, limit = _pagination(args)
        hid = _check_id(args["id"], "id")
        data = self._query({"op": "hypothesis", "project": self._project, "id": hid})
        entries = data.get("entries")
        if type(entries) is not list or data.get("id") != hid:
            raise ValueError("invalid request")
        return _jsonable(
            {
                "id": data.get("id"),
                "claim": data.get("claim"),
                "status": data.get("status"),
                "version": data.get("version"),
                "entries": _page(entries, offset, limit),
            }
        )

    # -- writes -------------------------------------------------------
    def _propose(self, args):
        self._require_write()
        _exact_keys(args, ("claim", "request_id"))
        claim = _check_text(args["claim"], "claim")
        request_id = _check_request_id(args["request_id"])
        return _jsonable(
            self._query(
                {
                    "op": "propose",
                    "project": self._project,
                    "claim": public_text(claim),
                    "request_id": request_id,
                }
            )
        )

    def _record(self, args):
        self._require_write()
        _exact_keys(args, ("id", "version", "kind", "text", "run", "key", "request_id"))
        hid = _check_id(args["id"], "id")
        version = args["version"]
        if type(version) is not int or version <= 0:
            raise ValueError("invalid version")
        kind = args["kind"]
        if type(kind) is not str or kind not in ("evidence", "objection"):
            raise ValueError("invalid kind")
        text = _check_text(args["text"], "text")
        run_id = _check_id(args["run"], "run")
        key = args["key"]
        if type(key) is not str or not key:
            raise ValueError("invalid key")
        request_id = _check_request_id(args["request_id"])
        # Delegate only; store.query validates run/key/version atomically
        # and reuses its idempotency. op/project are set here, never by caller.
        return _jsonable(
            self._query(
                {
                    "op": "record",
                    "project": self._project,
                    "id": hid,
                    "version": version,
                    "kind": kind,
                    "text": public_text(text),
                    "run": run_id,
                    "key": key,
                    "request_id": request_id,
                }
            )
        )

    # -- dispatch -----------------------------------------------------
    def invoke(self, name, args):
        if type(name) is not str or type(args) is not dict:
            raise ValueError("invalid request")
        handlers = {
            "research_overview": self._overview,
            "research_source": self._source,
            "research_run": self._run,
            "research_hypothesis": self._hypothesis,
            "research_propose": self._propose,
            "research_record": self._record,
        }
        handler = handlers.get(name)
        if handler is None:
            raise ValueError("unknown operation")
        return handler(args)
