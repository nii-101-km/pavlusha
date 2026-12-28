"""Validate a trusted folder policy and reopen its directories just before exec."""
import json
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

if not sys.platform.startswith("linux"):
    raise RuntimeError("folders.py is Linux only")

_MAX_FOLDERS = 64
_MAX_PATH_BYTES = 1024
_FLAGS = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
_MODES = ("read_only", "read_write")


def _validate_relative_path(name):
    if type(name) is not str or not name or len(name.encode("utf-8")) > _MAX_PATH_BYTES:
        raise ValueError("Invalid folder path")
    if not name.isprintable() or name.strip() != name or "\x00" in name:
        raise ValueError("Invalid folder path")
    parts = name.split("/")
    if any(not part or part in (".", "..") for part in parts):
        raise ValueError("Use relative folder names without dot segments")
    return name


def _validate_folder_set(names):
    if len(names) > _MAX_FOLDERS:
        raise ValueError("Select up to 64 folders")
    seen = []
    for name in names:
        _validate_relative_path(name)
        path = PurePosixPath(name)
        if any(path.is_relative_to(other) or other.is_relative_to(path) for other in seen):
            raise ValueError("Folder rules must not overlap")
        seen.append(path)
    return tuple(names)


def _check_dir_fd(fd):
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("Not a directory")
    return info


def _open_child(parent_fd, part):
    return os.open(part, _FLAGS, dir_fd=parent_fd)


def _descend(parent_fd, parts):
    """Open ``parts`` below ``parent_fd``; caller owns parent_fd and result."""
    current = parent_fd
    try:
        for part in parts:
            child = _open_child(current, part)
            if current != parent_fd:
                os.close(current)
            current = child
        return current
    except BaseException:
        if current != parent_fd:
            os.close(current)
        raise


def _open_absolute(path):
    """Open an absolute path component-by-component with O_NOFOLLOW."""
    if not path.startswith("/"):
        raise ValueError("Root must be an absolute path")
    parts = [p for p in path.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ValueError("Root must not contain dot segments")
    base = os.open("/", _FLAGS)
    try:
        _check_dir_fd(base)
        if not parts:
            return base
        fd = _descend(base, parts)
        os.close(base)
        return fd
    except BaseException:
        os.close(base)
        raise


def _unique(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError("Duplicate key in folder plan")
        record[key] = value
    return record


@dataclass(frozen=True)
class FolderPolicy:
    read_only: tuple[str, ...] = ()
    read_write: tuple[str, ...] = ()

    def __post_init__(self):
        if type(self.read_only) is not tuple or type(self.read_write) is not tuple:
            raise ValueError("FolderPolicy fields must be tuples")
        _validate_folder_set((*self.read_only, *self.read_write))

    @classmethod
    def parse(cls, value):
        if type(value) is not dict or set(value) != {"read_only", "read_write"}:
            raise ValueError("Policy must be an object with exactly read_only and read_write")
        if type(value["read_only"]) is not list or type(value["read_write"]) is not list:
            raise ValueError("read_only and read_write must be lists")
        if any(type(item) is not str for item in (*value["read_only"], *value["read_write"])):
            raise ValueError("Folder paths must be strings")
        return cls(tuple(value["read_only"]), tuple(value["read_write"]))

    def bind(self, root):
        if isinstance(root, Path):
            root_str = str(root)
        elif type(root) is str:
            root_str = root
        else:
            raise ValueError("Root must be a string or Path")
        root_str = os.path.expanduser(root_str)
        if not root_str:
            raise ValueError("Root must not be empty")
        if any(part in (".", "..") for part in root_str.split("/")):
            raise ValueError("Root must not contain dot segments")
        root_abs = os.path.abspath(root_str)
        root_fd = _open_absolute(root_abs)
        entries = []
        try:
            root_info = _check_dir_fd(root_fd)
            for mode, names in (("read_only", self.read_only), ("read_write", self.read_write)):
                for name in names:
                    fd = _descend(root_fd, name.split("/"))
                    try:
                        info = _check_dir_fd(fd)
                    finally:
                        os.close(fd)
                    entries.append(BoundFolder(name, mode, info.st_dev, info.st_ino))
        finally:
            os.close(root_fd)
        return BoundFolderPlan(root_abs, root_info.st_dev, root_info.st_ino, tuple(entries))


@dataclass(frozen=True)
class BoundFolder:
    path: str
    mode: str
    dev: int
    ino: int

    def __post_init__(self):
        _validate_relative_path(self.path)
        if self.mode not in _MODES:
            raise ValueError("Invalid folder mode")
        if type(self.dev) is not int or type(self.ino) is not int or self.dev < 0 or self.ino <= 0:
            raise ValueError("Invalid folder identity")

    def to_dict(self):
        return {"path": self.path, "mode": self.mode, "dev": self.dev, "ino": self.ino}

    @classmethod
    def from_dict(cls, value):
        if type(value) is not dict or set(value) != {"path", "mode", "dev", "ino"}:
            raise ValueError("Invalid bound folder entry")
        return cls(value["path"], value["mode"], value["dev"], value["ino"])


@dataclass(frozen=True)
class BoundFolderPlan:
    root: str
    root_dev: int
    root_ino: int
    entries: tuple[BoundFolder, ...] = ()

    def __post_init__(self):
        if type(self.root) is not str or not self.root.startswith("/") or not self.root:
            raise ValueError("Plan root must be an absolute path")
        if any(p in (".", "..") for p in self.root.split("/")) or "\x00" in self.root:
            raise ValueError("Plan root must not contain dot segments")
        if type(self.root_dev) is not int or type(self.root_ino) is not int or self.root_dev < 0 or self.root_ino <= 0:
            raise ValueError("Invalid root identity")
        if type(self.entries) is not tuple or any(type(e) is not BoundFolder for e in self.entries):
            raise ValueError("Plan entries must be BoundFolder tuples")
        _validate_folder_set(tuple(e.path for e in self.entries))

    def to_dict(self):
        return {"version": 1, "root": self.root, "root_dev": self.root_dev,
                "root_ino": self.root_ino, "entries": [e.to_dict() for e in self.entries]}

    def to_json(self):
        return json.dumps(self.to_dict(), ensure_ascii=False, allow_nan=False, sort_keys=True)

    @classmethod
    def from_dict(cls, value):
        if type(value) is not dict or set(value) != {"version", "root", "root_dev", "root_ino", "entries"}:
            raise ValueError("Invalid bind plan")
        if type(value["version"]) is not int or value["version"] != 1:
            raise ValueError("Unsupported bind plan version")
        if type(value["entries"]) is not list:
            raise ValueError("Plan entries must be a list")
        return cls(value["root"], value["root_dev"], value["root_ino"],
                   tuple(BoundFolder.from_dict(e) for e in value["entries"]))

    @classmethod
    def from_json(cls, text):
        if type(text) is bytes:
            text = text.decode("utf-8")
        if type(text) is not str:
            raise ValueError("Plan JSON must be text")
        try:
            value = json.loads(text, object_pairs_hook=_unique)
        except json.JSONDecodeError as exc:
            raise ValueError("Invalid plan JSON") from exc
        return cls.from_dict(value)

    def open(self):
        return BoundFolders(self)


class BoundFolders:
    """Context manager yielding temporary fds for a BoundFolderPlan.

    On entry, the root and every entry are re-opened component-by-component
    with O_NOFOLLOW and their (st_dev, st_ino) are compared with the plan.
    Any mismatch or error closes every descriptor opened so far.
    On exit (or close()), all yielded fds are closed exactly once.
    """

    def __init__(self, plan):
        if type(plan) is not BoundFolderPlan:
            raise ValueError("BoundFolders requires a BoundFolderPlan")
        self._plan = plan
        self._fds = {}  # path -> fd, insertion order = plan order
        self._closed = True

    @property
    def plan(self):
        return self._plan

    @property
    def fds(self):
        return dict(self._fds)

    def items(self):
        return tuple((e.path, e.mode, self._fds[e.path]) for e in self._plan.entries if e.path in self._fds)

    def __enter__(self):
        if not self._closed:
            raise RuntimeError("BoundFolders already entered")
        self._fds = {}
        self._closed = False
        root_fd = None
        try:
            root_fd = _open_absolute(self._plan.root)
            info = _check_dir_fd(root_fd)
            if (info.st_dev, info.st_ino) != (self._plan.root_dev, self._plan.root_ino):
                raise OSError("Root directory changed")
            for entry in self._plan.entries:
                fd = _descend(root_fd, entry.path.split("/"))
                try:
                    einfo = _check_dir_fd(fd)
                    if (einfo.st_dev, einfo.st_ino) != (entry.dev, entry.ino):
                        raise OSError("Folder changed: " + entry.path)
                except BaseException:
                    os.close(fd)
                    raise
                self._fds[entry.path] = fd
        except BaseException:
            self.close()
            raise
        finally:
            if root_fd is not None:
                os.close(root_fd)
        return self

    def close(self):
        if self._closed:
            return
        self._closed = True
        fds = list(self._fds.values())
        self._fds = {}
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass

    def __exit__(self, *_args):
        self.close()
        return False

def _launch():
    # Only this single-threaded helper makes fds inheritable, immediately
    # before replacing itself. The controller never exposes them to other jobs.
    plan = BoundFolderPlan.from_json(sys.argv[1])
    argv = sys.argv[2:]
    index = argv.index("@pavlusha-folders")
    mounts = ["--tmpfs", "/work"]
    with plan.open() as opened:
        for path, mode, fd in opened.items():
            os.set_inheritable(fd, True)
            option = "--bind-fd" if mode == "read_write" else "--ro-bind-fd"
            mounts.extend((option, str(fd), "/work/" + path))
        argv[index:index + 1] = [*mounts, "--remount-ro", "/work"]
        os.execv("/usr/bin/bwrap", argv)


if __name__ == "__main__":
    try:
        _launch()
    except (OSError, ValueError, IndexError):
        sys.exit("Workspace folder unavailable or changed")
