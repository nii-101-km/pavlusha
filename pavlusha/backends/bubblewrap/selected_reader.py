"""Read regular files relative to pinned workspace directories."""
import os
import stat


def _parse_path(path):
    """Return canonical relative components, or raise ValueError."""
    if type(path) is not str or not path or "\x00" in path:
        raise ValueError("Invalid path")
    if path.startswith("/"):
        if not path.startswith("/work/"):
            raise ValueError("Invalid path")
        relative = path[len("/work/"):]
    else:
        relative = path
    if not relative or relative.startswith("/") or relative.endswith("/"):
        raise ValueError("Invalid path")
    parts = relative.split("/")
    if any(not part or part in (".", "..") for part in parts):
        raise ValueError("Invalid path")
    return tuple(parts)


def _authorize(plan, parts):
    """Return (entry_path, remaining_parts) or raise PermissionError.

    Component-wise strict-descendant match only: no string-prefix
    collisions (``docs2`` does not match ``docs``) and the selected
    directory itself is not readable.  Runs before any descriptor is
    opened, so empty plans and unselected paths open nothing.
    """
    for entry in plan.entries:
        entry_parts = tuple(entry.path.split("/"))
        if len(parts) > len(entry_parts) and parts[:len(entry_parts)] == entry_parts:
            return entry.path, parts[len(entry_parts):]
    raise PermissionError("Path is not under a selected folder")


def read_selected(plan, path, limit):
    """Read at most ``limit`` bytes from a selected file under ``/work``.

    ``path`` is a canonical relative path or an absolute ``/work/...``
    path.  Raises ValueError for invalid paths/limits and oversize
    files, PermissionError for unselected paths, and OSError (without
    host paths) for filesystem failures.
    """
    from .folders import BoundFolderPlan

    if type(plan) is not BoundFolderPlan:
        raise ValueError("Invalid folder plan")
    if type(limit) is not int or limit <= 0:
        raise ValueError("Limit must be a positive integer")
    parts = _parse_path(path)
    entry_path, remaining = _authorize(plan, parts)
    try:
        with plan.open() as handles:
            return read_at(handles.fds[entry_path], remaining, limit)
    except OSError:
        raise OSError("Selected file unavailable or changed") from None


def read_at(parent_fd, parts, limit):
    """Read validated components relative to a borrowed directory fd."""
    directory = os.dup(parent_fd)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            previous, directory = directory, child
            os.close(previous)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Expected a regular file")
        if info.st_size > limit:
            raise ValueError("File exceeds size limit")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(limit + 1)
        if len(data) > limit:
            raise ValueError("File exceeds size limit")
        return data
    finally:
        os.close(fd)
