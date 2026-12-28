"""Common bounded paths for optional file-oriented modules."""

import os
import stat
from pathlib import Path


def work_file(root, value, suffix):
    if not isinstance(value, str) or not value or len(value) > 512 or "\0" in value:
        raise ValueError("Invalid path")
    rel = Path(value)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError("Use paths relative to workdir")
    raw = root / rel
    resolved = raw.resolve()
    if resolved == root or not resolved.is_relative_to(root) or resolved.suffix.lower() != suffix:
        raise ValueError("Path must point to a " + suffix + " file inside workdir")
    if any((root / part).is_symlink() for part in (rel, *rel.parents)):
        raise ValueError("Symlink files are not supported")
    return resolved


def read_input(path, limit=25_000_000):
    """Bound reads even for growing files and reject pipes without blocking."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected a regular file")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"File exceeds {limit} bytes")
    return data
