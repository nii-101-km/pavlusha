"""Offline, sanitized preview of tool permissions for a profile snapshot."""
import hashlib
import json
import os
import tempfile
from pathlib import Path

_UNAVAILABLE = {"available": False, "tools": []}
_MAX_TOOLS = 256
_MAX_NAME = 128


def _valid_name(name):
    return (
        isinstance(name, str)
        and 1 <= len(name) <= _MAX_NAME
        and name.isascii()
        and name.isidentifier()
    )


def _sanitize(result):
    if not isinstance(result, dict):
        return None
    raw = result.get("tools")
    if not isinstance(raw, list):
        return None
    tools, seen = [], set()
    for entry in raw:
        if not isinstance(entry, dict):
            return None
        name, adv, now = entry.get("name"), entry.get("advertised"), entry.get("available_now")
        if not _valid_name(name) or type(adv) is not bool or type(now) is not bool:
            return None
        if name in seen:
            continue
        seen.add(name)
        tools.append({"name": name, "advertised": adv, "available_now": now})
        if len(tools) >= _MAX_TOOLS:
            break
    return {"available": True, "tools": tools}


def preview_permissions(profile: bytes, modules: list[str] | None) -> dict:
    try:
        if not isinstance(profile, bytes):
            return dict(_UNAVAILABLE)
        if modules is not None:
            if not isinstance(modules, list):
                return dict(_UNAVAILABLE)
            if not all(isinstance(m, str) and m for m in modules):
                return dict(_UNAVAILABLE)
            if len(set(modules)) != len(modules):
                return dict(_UNAVAILABLE)
        from pavlusha.loader import _invalid_constant, _unique
        from pavlusha.preview import preview
        data = json.loads(
            profile.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_constant=_invalid_constant,
        )
        if not isinstance(data, dict) or not isinstance(data.get("modules"), list):
            return dict(_UNAVAILABLE)
        if not isinstance(data.get("runtime"), dict):
            return dict(_UNAVAILABLE)
        existing = {}
        for entry in data["modules"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("factory"), str) or not entry["factory"]:
                return dict(_UNAVAILABLE)
            if entry["factory"] in existing:
                return dict(_UNAVAILABLE)
            existing[entry["factory"]] = entry
        selected = data
        if modules is not None:
            selected["modules"] = [
                existing.get(name, {"factory": name}) for name in modules
            ]
        text = json.dumps(selected, ensure_ascii=False, allow_nan=False, indent=2)
        with tempfile.TemporaryDirectory(prefix="pavlusha-permission-view-") as tmp:
            path = Path(tmp) / "profile.json"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(text)
            result = preview(path)
        sanitized = _sanitize(result)
        return sanitized if sanitized is not None else dict(_UNAVAILABLE)
    except Exception:
        return dict(_UNAVAILABLE)

def preview_snapshot(config, modules, digest):
    """Only preview the exact profile used to load the selection."""
    try:
        path = Path(config).expanduser()
        if path.is_absolute() and path.is_file():
            with path.open("rb") as source:
                profile = source.read(1024 * 1024 + 1)
            if len(profile) <= 1024 * 1024 and hashlib.sha256(profile).hexdigest() == digest:
                return preview_permissions(profile, modules)
    except (OSError, RuntimeError, TypeError, ValueError):
        pass
    return dict(_UNAVAILABLE)
