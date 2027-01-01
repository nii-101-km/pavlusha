"""Project-local references and checked comparison rows for model and file output."""

import json
import re

_KEY = re.compile(r"[0-9]+[rv]")
_HANDLE = re.compile(r"(?<![a-fA-F0-9])[a-fA-F0-9]{32}(?![a-fA-F0-9])")


def public_text(text, aliases=None):
    """Replace standalone internal handles, preserving SHA-256 digests."""
    aliases = aliases or {}
    return _HANDLE.sub(lambda m: aliases.get(m[0].lower(), "[id]"), text)


def comparison_rows(rid, a, b, result_text):
    if type(result_text) is not str:
        raise ValueError("invalid comparison")
    try:
        result = json.loads(result_text)
    except Exception:
        raise ValueError("invalid comparison")
    if type(result) is not dict or set(result.keys()) != {"id", "a", "b", "rows"}:
        raise ValueError("invalid comparison")
    if result["id"] != rid or result["a"] != a or result["b"] != b:
        raise ValueError("invalid comparison")
    if type(result["rows"]) is not list:
        raise ValueError("invalid comparison")
    rows = []
    for rr in result["rows"]:
        if type(rr) is not dict or set(rr.keys()) != {"key", "a", "b"}:
            raise ValueError("invalid comparison")
        if type(rr["key"]) is not str or not _KEY.fullmatch(rr["key"]):
            raise ValueError("invalid comparison")
        for side in ("a", "b"):
            if type(rr[side]) is not list or any(type(x) is not int or x <= 0 for x in rr[side]):
                raise ValueError("invalid comparison")
        rows.append({"key": rr["key"], "a": list(rr["a"]), "b": list(rr["b"])})
    if len({r["key"] for r in rows}) != len(rows):
        raise ValueError("invalid comparison")
    return rows
