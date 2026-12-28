"""Copy only selected ordinary files. Keep directory handles across conflict checks."""

import hashlib
import json
import os
import shutil
import stat
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

from pavcore.types import AgentError


def relative(value):
    p = Path(value)
    if not value.strip() or p.is_absolute() or ".." in p.parts:
        raise AgentError("Expected relative workspace paths")
    return p


@contextmanager
def folder(root, path, create=False):
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in path.parts:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def read_file(fd, name, target=None):
    digest = hashlib.sha256()
    with os.fdopen(
        os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb"
    ) as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise AgentError("Only ordinary files can be transferred")
        with ExitStack() as stack:
            if target:
                target.parent.mkdir(parents=True, exist_ok=True)
                output = stack.enter_context(target.open("xb"))
            for block in iter(lambda: source.read(1 << 20), b""):
                digest.update(block)
                if target:
                    output.write(block)
            if target:
                os.fchmod(output.fileno(), info.st_mode & 0o777)
    return digest.hexdigest()


def inventory(root, paths, target=None):
    files = {}

    def visit(path):
        if path.parts:
            with folder(root, path.parent) as fd:
                info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode):
                    files[path.as_posix()] = read_file(fd, path.name, target / path if target else None)
                    return
                if not stat.S_ISDIR(info.st_mode):
                    raise AgentError("No symbolic links or special files in transfer")
        if target:
            (target / path).mkdir(parents=True, exist_ok=True)
        with folder(root, path) as fd:
            names = os.listdir(fd)
        for name in names:
            visit(path / name)

    roots = set(map(relative, paths))
    for path in roots:
        if not roots.intersection(path.parents):
            visit(path)
    return files


def prepare(parent, child, inputs):
    files = inventory(parent, inputs, child / "work")
    (child / "baseline.json").write_text(json.dumps(files), encoding="utf-8")


def collect(parent, child, paths):
    original = json.loads((child / "baseline.json").read_text(encoding="utf-8"))
    work = child / "work"
    current = inventory(work, ["."])
    selected = set()
    for path in paths:
        p = relative(path)
        matches = {k for k in current.keys() | original.keys() if Path(k).is_relative_to(p)}
        if not matches:
            raise AgentError(f"No child files found for {path}")
        selected.update(matches)
    changed = sorted(k for k in selected if original.get(k) != current.get(k))
    stage = Path(tempfile.mkdtemp(prefix=".pavlusha-transfer-", dir=parent.parent))
    keep = False
    try:
        with ExitStack() as stack:
            targets = {}
            for key in changed:
                path = Path(key)
                fd = stack.enter_context(folder(parent, path.parent, create=True))
                targets[key] = (fd, path.name)
                try:
                    live = read_file(fd, path.name, stage / "before" / key)
                except FileNotFoundError:
                    live = None
                if live != original.get(key):
                    raise AgentError(f"Transfer conflict: {key}")
                if key in current:
                    with folder(work, path.parent) as src:
                        if read_file(src, path.name, stage / "after" / key) != current[key]:
                            raise AgentError(f"Child changed during transfer: {key}")
            applied = []
            try:
                for key, (fd, name) in targets.items():
                    try:
                        actual = read_file(fd, name)
                    except FileNotFoundError:
                        actual = None
                    if actual != original.get(key):
                        raise AgentError(f"Transfer conflict: {key}")
                    if key in current:
                        os.replace(stage / "after" / key, name, dst_dir_fd=fd)
                    else:
                        os.unlink(name, dir_fd=fd)
                    applied.append(key)
            except BaseException:
                try:
                    for key in reversed(applied):
                        fd, name = targets[key]
                        if key in original:
                            os.replace(stage / "before" / key, name, dst_dir_fd=fd)
                        else:
                            os.unlink(name, dir_fd=fd)
                except OSError as exc:
                    keep = True
                    raise AgentError(f"Rollback failed, backups in {stage}") from exc
                raise
        return changed
    finally:
        if not keep:
            shutil.rmtree(stage, ignore_errors=True)
