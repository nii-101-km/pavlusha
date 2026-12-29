"""Pre-flight validation for proposed trusted memory module settings.

This module validates a proposed configuration *before* any SQLite
connection is opened and before any file or directory is created.  It
performs only ``lstat`` metadata checks on path components; it never
opens, reads, writes, or creates files or directories.

Limitation: static path checks are not race-proofing.  A path that
passes here can be replaced (for example by a symlink swap) between
validation and later use.  Callers that need race resistance must
re-validate at use time and/or open paths with ``O_NOFOLLOW`` and
verify the resulting file descriptor, rather than relying on this
check alone.
"""

import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

__all__ = ["MemoryConfig", "MemoryConfigError"]

_MAX_SCOPE_LENGTH = 128


class MemoryConfigError(ValueError):
    """A proposed memory configuration is invalid. Messages never
    include host paths or user-supplied values."""


def _fail(message):
    raise MemoryConfigError(message)


def _trusted_root(value, label, *, allow_missing=False):
    if isinstance(value, bytes) or not isinstance(value, (str, os.PathLike)):
        _fail(f"{label} must be a path")
    try:
        path = Path(value)
    except (TypeError, ValueError):
        _fail(f"{label} is not a valid path")
    if not path.is_absolute():
        _fail(f"{label} must be absolute")
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        _fail(f"{label} is not a valid path")
    try:
        info = os.stat(resolved)
    except FileNotFoundError:
        if allow_missing:
            return resolved
        _fail(f"{label} must be an existing directory")
    except OSError:
        _fail(f"{label} must be an existing directory")
    if not stat.S_ISDIR(info.st_mode):
        _fail(f"{label} must be an existing directory")
    return resolved


def _validate_scope(value):
    if type(value) is not str:
        _fail("individual_scope must be a string")
    scope = value.strip()
    if not scope:
        _fail("individual_scope must be nonempty")
    if len(scope) > _MAX_SCOPE_LENGTH:
        _fail("individual_scope is too long")
    if not all(char.isprintable() for char in scope):
        _fail("individual_scope must be printable")
    if scope.casefold() in {"global", "meta"}:
        _fail("individual_scope must not be global or meta")
    return scope


def _validate_directory(value, base, workdir, session_dir):
    if type(value) is not str or not value.strip():
        _fail("directory must be a nonempty string")
    if "\x00" in value:
        _fail("directory is not a valid path")
    try:
        raw = Path(value)
    except (TypeError, ValueError):
        _fail("directory is not a valid path")
    # Reject dot-dot lexically, before any filesystem access, so a
    # relative path cannot escape its trusted base.
    if raw.anchor == "//" or not value.isprintable():
        _fail("Invalid directory path")
    if ".." in raw.parts:
        _fail("directory must not contain dot-dot components")
    if raw.is_absolute():
        candidate = Path(os.path.abspath(raw))
    else:
        candidate = Path(os.path.abspath(base / raw))
    # os.path.abspath normalises "." components lexically without
    # touching the filesystem or following symlinks.
    if not candidate.is_absolute():
        _fail("directory is not a valid path")
    # Walk existing components with lstat only: no following symlinks,
    # no opening or reading any file.
    current = Path(candidate.anchor)
    parts = candidate.parts[1:]
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            # Absent component: everything below it is absent too.
            # Allow it (and the final directory) without creating it.
            break
        except OSError:
            _fail("directory path cannot be inspected")
        if stat.S_ISLNK(info.st_mode):
            _fail("directory must not contain symlink components")
        if not stat.S_ISDIR(info.st_mode):
            _fail("directory path components must be directories")
        if index == len(parts) - 1 and sys.platform.startswith("linux"):
            if info.st_uid != os.geteuid():
                _fail("Memory directory must belong to the current user")
            if info.st_mode & 0o077:
                _fail("existing memory directory must not be group or world accessible")
    # Overlap in either direction, including equality, with either
    # trusted root.  Candidate is symlink-free for existing parts and
    # lexically normalised, so a component-wise comparison is sound
    # for the checked state.
    for root in (workdir, session_dir):
        if candidate == root or candidate.is_relative_to(root) or root.is_relative_to(candidate):
            _fail("directory must not overlap the workdir or session directory")
    return candidate


@dataclass(frozen=True)
class MemoryConfig:
    directory: Path
    individual_scope: str
    include_cores: bool = False

    @classmethod
    def parse(cls, settings, *, base, workdir, session_dir):
        """Validate ``settings`` and return a frozen MemoryConfig.

        ``settings`` must be a dict with exactly the required keys
        ``directory`` and ``individual_scope`` and the optional key
        ``include_cores`` (strict bool).  ``base`` is the trusted
        manifest base for relative directories; ``workdir`` and
        ``session_dir`` are trusted roots the memory directory must
        not overlap.  Nothing is created and no database is opened.
        """
        if type(settings) is not dict:
            _fail("settings must be a dict")
        required = {"directory", "individual_scope"}
        allowed = required | {"include_cores"}
        if not required.issubset(settings) or not set(settings).issubset(allowed):
            _fail("settings must contain exactly directory and individual_scope, optionally include_cores")
        include_cores = settings.get("include_cores", False)
        if type(include_cores) is not bool:
            _fail("include_cores must be a bool")
        scope = _validate_scope(settings["individual_scope"])
        trusted_base = _trusted_root(base, "base")
        trusted_workdir = _trusted_root(workdir, "workdir")
        trusted_session = _trusted_root(session_dir, "session_dir", allow_missing=True)
        directory = _validate_directory(settings["directory"], trusted_base, trusted_workdir, trusted_session)
        return cls(directory=directory, individual_scope=scope, include_cores=include_cores)
