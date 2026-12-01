"""Conflict-checked transfer of a child's regular files."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile

from pavlusha_agent.core import AgentError


def inventory(root):
    result = {}
    for p in root.rglob('*'):
        if p.is_symlink():
            raise AgentError(f'symbolic links cannot be transferred: {p}')
        if p.is_file():
            result[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
        elif not p.is_dir():
            raise AgentError(f'unsupported file type: {p}')
    return result


def baseline(child, work):
    (child / 'baseline.json').write_text(json.dumps(inventory(work)))


def collect(parent, child, paths):
    work = child / 'work'
    try:
        original = json.loads((child / 'baseline.json').read_text())
        current = inventory(work)
    except (OSError, ValueError) as exc:
        raise AgentError(f'cannot inspect transfer: {exc}') from exc
    selected = set()
    for value in paths:
        p = Path(value)
        if p.is_absolute() or '..' in p.parts:
            raise AgentError('path must stay inside the workspace')
        key = p.as_posix().rstrip('/')
        matches = {name for name in original.keys() | current.keys()
                   if key in ('', '.') or name == key or name.startswith(key + '/')}
        if not matches:
            raise AgentError(f'no child files found for {value}')
        selected.update(matches)
    changed = sorted(k for k in selected if original.get(k) != current.get(k))
    live = {}
    for key in changed:
        dest = parent / key
        for part in (dest, *dest.parents):
            if part == parent.parent:
                break
            if part.is_symlink():
                raise AgentError(f'symbolic link in destination: {part}')
        if dest.is_file():
            live[key] = hashlib.sha256(dest.read_bytes()).hexdigest()
        elif dest.exists():
            raise AgentError(f'destination is not a regular file: {dest}')
    conflicts = [k for k in changed if live.get(k) != original.get(k)]
    if conflicts:
        raise AgentError('transfer conflicts: ' + ', '.join(conflicts))
    # Stage both versions before touching the parent. Keep the backup on rollback failure.
    stage = Path(tempfile.mkdtemp(prefix='.pavlusha-transfer-', dir=parent.parent))
    applied = []
    try:
        for key in changed:
            for root, label, entries in ((parent, 'before', live), (work, 'after', current)):
                if key in entries:
                    target = stage / label / key
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(root / key, target)
        for key in changed:
            dest = parent / key
            # Reject symlinked ancestors and pre-existing directories at destinations.
            for part in [dest, *dest.parents]:
                if part == parent.parent:
                    break
                if part.is_symlink():
                    raise AgentError(f'symbolic link in destination: {part}')
            if dest.is_dir():
                raise AgentError(f'destination is a directory: {dest}')
            dest.parent.mkdir(parents=True, exist_ok=True)
            if key in current:
                os.replace(stage / 'after' / key, dest)
            else:
                dest.unlink()
            applied.append(key)
    except Exception as exc:
        try:
            for key in reversed(applied):
                dest = parent / key
                if key in live:
                    os.replace(stage / 'before' / key, dest)
                else:
                    dest.unlink(missing_ok=True)
        except Exception as rollback:
            raise AgentError(f'transfer failed: {exc}; rollback failed: {rollback}; backups: {stage}') from exc
        shutil.rmtree(stage)
        raise AgentError(f'transfer failed and was rolled back: {exc}') from exc
    shutil.rmtree(stage)
    return changed
