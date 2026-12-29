"""Server-side persistent conversation storage for Pavlusha 0.16.

Stdlib-only SQLite store. Trusted caller supplies a private directory
outside workspaces and prevalidated JSON settings. Only explicit user
and visible assistant text is stored; no system prompts or tool logs.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import threading
import time
import uuid
from pathlib import Path

__all__ = ["DialogStore", "Conflict"]

_MAX_TITLE = 120
_MAX_DRAFT = 32000
_MAX_ASSISTANT = 100000
_HEX = set("0123456789abcdef")


class Conflict(ValueError):
    """Stale expected version / concurrent modification."""


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _is_int(v) -> bool:
    return type(v) is int


def _check_id(v, name="id") -> str:
    if type(v) is not str or len(v) != 32 or any(c not in _HEX for c in v):
        raise ValueError(f"invalid {name}")
    return v


def _check_text(v, name, max_len, *, nonblank=False) -> str:
    if type(v) is not str:
        raise ValueError(f"invalid {name}")
    if len(v) > max_len:
        raise ValueError(f"{name} too long")
    if nonblank and not v.strip():
        raise ValueError(f"{name} must be nonblank")
    return v


def _check_version(v) -> int:
    if not _is_int(v) or v < 0:
        raise ValueError("invalid expected version")
    return v


def _check_title(v) -> str:
    if type(v) is not str:
        raise ValueError("invalid title")
    if any(ord(c) < 0x20 or 0x7f <= ord(c) <= 0x9f for c in v):
        raise ValueError("invalid title")
    trimmed = v.strip()
    if not trimmed or len(trimmed) > _MAX_TITLE:
        raise ValueError("invalid title")
    return trimmed


def _validate_json_value(v, seen=None) -> None:
    # JSON types only; reject tuples/sets/bytes/non-finite floats/cycles.
    if v is None or type(v) is bool or type(v) is str:
        return
    if type(v) is int:
        return
    if type(v) is float:
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError("invalid settings")
        return
    if type(v) is list:
        if seen is None:
            seen = set()
        if id(v) in seen:
            raise ValueError("invalid settings")
        seen.add(id(v))
        try:
            for item in v:
                _validate_json_value(item, seen)
        finally:
            seen.discard(id(v))
        return
    if type(v) is dict:
        if seen is None:
            seen = set()
        if id(v) in seen:
            raise ValueError("invalid settings")
        seen.add(id(v))
        try:
            for k, item in v.items():
                if type(k) is not str:
                    raise ValueError("invalid settings")
                _validate_json_value(item, seen)
        finally:
            seen.discard(id(v))
        return
    raise ValueError("invalid settings")


def _canonical_settings(settings) -> str:
    if type(settings) is not dict:
        raise ValueError("invalid settings")
    _validate_json_value(settings)
    try:
        return json.dumps(settings, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise ValueError("invalid settings") from None


class DialogStore:
    def __init__(self, directory):
        if isinstance(directory, (bytes, bytearray)) or not isinstance(directory, (str, os.PathLike)):
            raise ValueError("invalid directory")
        try:
            path = os.fspath(directory)
        except Exception:
            raise ValueError("invalid directory") from None
        if type(path) is not str or not path:
            raise ValueError("invalid directory")
        self._dir = Path(path)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = None
        self._init_directory()
        self._init_db()

    # -- setup ---------------------------------------------------------
    def _init_directory(self):
        d = self._dir
        if d.is_symlink():
            raise ValueError("directory must not be a symlink")
        if d.exists():
            if not d.is_dir():
                raise ValueError("directory is not a directory")
            mode = stat.S_IMODE(os.lstat(d).st_mode)
            if mode & 0o077:
                raise ValueError("directory is not private")
        else:
            try:
                os.makedirs(d, mode=0o700, exist_ok=True)
            except OSError as exc:
                raise ValueError("cannot create directory") from exc
            if d.is_symlink() or not d.is_dir():
                raise ValueError("invalid directory")
            os.chmod(d, 0o700)

    def _init_db(self):
        db_path = self._dir / "dialogs.db"
        if db_path.is_symlink():
            raise ValueError("database must not be a symlink")
        if db_path.exists():
            st = os.lstat(db_path)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("database is not a regular file")
            if st.st_nlink != 1 or stat.S_IMODE(st.st_mode) != 0o600:
                raise ValueError("database is not private")
        else:
            try:
                fd = os.open(db_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                # Lost a race: re-validate below.
                st = os.lstat(db_path)
                if st.st_nlink != 1 or stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600:
                    raise ValueError("database is not private") from None
            else:
                try:
                    os.fchmod(fd, 0o600)
                finally:
                    os.close(fd)
        try:
            conn = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        except sqlite3.Error as exc:
            raise ValueError("cannot open database") from exc
        self._conn = conn
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("""CREATE TABLE IF NOT EXISTS dialogs(
                id TEXT PRIMARY KEY, title TEXT NOT NULL, settings TEXT NOT NULL,
                state TEXT NOT NULL, draft TEXT NOT NULL, draft_version INTEGER NOT NULL,
                run_id TEXT, updated_ms INTEGER NOT NULL, updated_order INTEGER NOT NULL,
                create_request_id TEXT NOT NULL, create_payload TEXT NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0, meta_version INTEGER NOT NULL DEFAULT 0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT, dialog_id TEXT NOT NULL,
                role TEXT NOT NULL, text TEXT NOT NULL, run_id TEXT, session_id TEXT)""")
            # Acquire the write lock before inspecting the previous schema.
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                cols = {r[1] for r in conn.execute("PRAGMA table_info(dialogs)")}
                if "archived" not in cols:
                    conn.execute("ALTER TABLE dialogs ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
                if "meta_version" not in cols:
                    conn.execute("ALTER TABLE dialogs ADD COLUMN meta_version INTEGER NOT NULL DEFAULT 0")
            conn.execute("""CREATE TABLE IF NOT EXISTS begin_requests(
                request_id TEXT PRIMARY KEY, dialog_id TEXT NOT NULL,
                expected INTEGER NOT NULL, run_id TEXT NOT NULL)""")
        except sqlite3.Error as exc:
            conn.close()
            self._conn = None
            raise ValueError("cannot initialize database") from exc

    # -- helpers -------------------------------------------------------
    def _ensure_open(self):
        if self._closed or self._conn is None:
            raise ValueError("store is closed")

    def _next_order(self, cur) -> int:
        cur.execute("SELECT COALESCE(MAX(updated_order), 0) + 1 FROM dialogs")
        return int(cur.fetchone()[0])

    def _fetch_row(self, cur, dialog_id):
        cur.execute("SELECT id,title,settings,state,draft,draft_version,run_id,updated_ms,archived,meta_version FROM dialogs WHERE id=?", (dialog_id,))
        row = cur.fetchone()
        if row is None:
            raise ValueError("dialog not found")
        return row

    def _snapshot(self, cur, row) -> dict:
        cur.execute("SELECT role,text,run_id FROM messages WHERE dialog_id=? ORDER BY id ASC", (row[0],))
        return {
            "id": row[0], "title": row[1], "settings": json.loads(row[2]),
            "state": row[3], "draft": row[4], "draft_version": row[5],
            "run_id": row[6], "archived": bool(row[8]), "meta_version": int(row[9]),
            "messages": [{"role": r, "text": t, "run_id": rid} for r, t, rid in cur.fetchall()],
        }

    def _get_locked(self, dialog_id):
        cur = self._conn.cursor()
        return self._snapshot(cur, self._fetch_row(cur, dialog_id))

    # -- API -----------------------------------------------------------
    def create(self, title, settings, request_id, *, draft=""):
        _check_text(draft, "draft", _MAX_DRAFT)
        title = _check_title(title)
        canonical = _canonical_settings(settings)
        _check_id(request_id, "request_id")
        payload = json.dumps({"title": title, "settings": json.loads(canonical), "draft": draft},
                             sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        payload = hashlib.sha256(payload.encode()).hexdigest()
        with self._lock:
            self._ensure_open()
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                # Idempotency lookup via dialogs.create_request_id
                cur.execute("SELECT id, create_payload FROM dialogs WHERE create_request_id=?", (request_id,))
                existing = cur.fetchone()
                if existing is not None:
                    if existing[1] != payload:
                        cur.execute("ROLLBACK")
                        raise ValueError("request_id reused with different payload")
                    snap = self._snapshot(cur, self._fetch_row(cur, existing[0]))
                    cur.execute("COMMIT")
                    return snap
                dialog_id = uuid.uuid4().hex
                cur.execute("INSERT INTO dialogs(id,title,settings,state,draft,draft_version,run_id,updated_ms,updated_order,create_request_id,create_payload,archived,meta_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (dialog_id, title, canonical, "idle", draft, 0, None, _now_ms(), self._next_order(cur), request_id, payload, 0, 0))
                snap = self._snapshot(cur, self._fetch_row(cur, dialog_id))
                cur.execute("COMMIT")
                return snap
            except BaseException:
                if self._conn.in_transaction:
                    try: cur.execute("ROLLBACK")
                    except sqlite3.Error: pass
                raise

    def list_dialogs(self, *, archived=False):
        if type(archived) is not bool:
            raise ValueError("invalid archived")
        with self._lock:
            self._ensure_open()
            cur = self._conn.cursor()
            cur.execute("SELECT id,title,state,draft,updated_ms,archived,meta_version FROM dialogs WHERE archived=? ORDER BY updated_order DESC", (1 if archived else 0,))
            return [{"id": r[0], "title": r[1], "state": r[2], "has_draft": r[3] != "", "updated_ms": r[4], "archived": bool(r[5]), "meta_version": int(r[6])} for r in cur.fetchall()]

    def get(self, dialog_id):
        _check_id(dialog_id, "dialog_id")
        with self._lock:
            self._ensure_open()
            return self._get_locked(dialog_id)

    def save_draft(self, dialog_id, text, expected):
        _check_id(dialog_id, "dialog_id")
        _check_text(text, "draft", _MAX_DRAFT)
        _check_version(expected)
        with self._lock:
            self._ensure_open()
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                row = self._fetch_row(cur, dialog_id)
                if row[8]:
                    cur.execute("ROLLBACK")
                    raise ValueError("dialog is archived")
                if row[5] != expected:
                    cur.execute("ROLLBACK")
                    raise Conflict("stale draft version")
                new_version = expected + 1
                cur.execute("UPDATE dialogs SET draft=?, draft_version=?, updated_ms=?, updated_order=? WHERE id=? AND draft_version=?",
                            (text, new_version, _now_ms(), self._next_order(cur), dialog_id, expected))
                if cur.rowcount != 1:
                    cur.execute("ROLLBACK")
                    raise Conflict("stale draft version")
                cur.execute("COMMIT")
                return new_version
            except BaseException:
                if self._conn.in_transaction:
                    try: cur.execute("ROLLBACK")
                    except sqlite3.Error: pass
                raise

    def begin(self, dialog_id, request_id, expected, *, text=None):
        _check_id(dialog_id, "dialog_id")
        _check_id(request_id, "request_id")
        _check_version(expected)
        with self._lock:
            self._ensure_open()
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                cur.execute("SELECT dialog_id, expected, run_id FROM begin_requests WHERE request_id=?", (request_id,))
                prior = cur.fetchone()
                if prior is not None:
                    if prior[0] == dialog_id and prior[1] == expected:
                        run_id = prior[2]
                        cur.execute("COMMIT")
                        return (run_id, False)
                    cur.execute("ROLLBACK")
                    raise ValueError("request_id reused with different parameters")
                row = self._fetch_row(cur, dialog_id)
                if row[8]:
                    cur.execute("ROLLBACK")
                    raise ValueError("dialog is archived")
                if row[3] not in ("idle", "done", "question", "cancelled", "stopped"):
                    cur.execute("ROLLBACK")
                    raise ValueError("dialog is not idle or done")
                if row[5] != expected:
                    cur.execute("ROLLBACK")
                    raise Conflict("stale draft version")
                message = row[4] if text is None else _check_text(text, "text", _MAX_DRAFT)
                if not message.strip():
                    cur.execute("ROLLBACK")
                    raise ValueError("draft is blank")
                run_id = uuid.uuid4().hex
                cur.execute("UPDATE dialogs SET draft='', draft_version=?, state='running', run_id=?, updated_ms=?, updated_order=? WHERE id=? AND draft_version=? AND archived=0 AND state IN ('idle','done','question','cancelled','stopped')",
                            (expected + 1, run_id, _now_ms(), self._next_order(cur), dialog_id, expected))
                if cur.rowcount != 1:
                    cur.execute("ROLLBACK")
                    raise Conflict("stale draft version")
                session_id = run_id
                if row[3] == "question":
                    session_id = cur.execute(
                        "SELECT session_id FROM messages WHERE dialog_id=? AND run_id=? AND role='user'",
                        (dialog_id, row[6])).fetchone()[0]
                cur.execute("INSERT INTO messages(dialog_id, role, text, run_id, session_id) VALUES(?,?,?,?,?)",
                            (dialog_id, "user", message, run_id, session_id))
                cur.execute("INSERT INTO begin_requests(request_id, dialog_id, expected, run_id) VALUES(?,?,?,?)", (request_id, dialog_id, expected, run_id))
                cur.execute("COMMIT")
                return (run_id, True)
            except BaseException:
                if self._conn.in_transaction:
                    try: cur.execute("ROLLBACK")
                    except sqlite3.Error: pass
                raise

    def rename(self, dialog_id, title, expected):
        _check_id(dialog_id, "dialog_id")
        new_title = _check_title(title)
        _check_version(expected)
        with self._lock:
            self._ensure_open()
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                row = self._fetch_row(cur, dialog_id)
                if row[9] != expected:
                    cur.execute("ROLLBACK")
                    raise Conflict("stale meta version")
                if row[8]:
                    cur.execute("ROLLBACK")
                    raise ValueError("dialog is archived")
                if row[1] == new_title:
                    snap = self._snapshot(cur, row)
                    cur.execute("COMMIT")
                    return snap
                cur.execute("UPDATE dialogs SET title=?, meta_version=?, updated_ms=?, updated_order=? WHERE id=? AND meta_version=? AND archived=0",
                            (new_title, expected + 1, _now_ms(), self._next_order(cur), dialog_id, expected))
                if cur.rowcount != 1:
                    cur.execute("ROLLBACK")
                    raise Conflict("stale meta version")
                snap = self._snapshot(cur, self._fetch_row(cur, dialog_id))
                cur.execute("COMMIT")
                return snap
            except BaseException:
                if self._conn.in_transaction:
                    try: cur.execute("ROLLBACK")
                    except sqlite3.Error: pass
                raise

    def set_archived(self, dialog_id, archived, expected):
        _check_id(dialog_id, "dialog_id")
        if type(archived) is not bool:
            raise ValueError("invalid archived")
        _check_version(expected)
        with self._lock:
            self._ensure_open()
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                row = self._fetch_row(cur, dialog_id)
                if row[9] != expected:
                    cur.execute("ROLLBACK")
                    raise Conflict("stale meta version")
                if bool(row[8]) == archived:
                    snap = self._snapshot(cur, row)
                    cur.execute("COMMIT")
                    return snap
                if archived and row[3] not in ("idle", "done", "error", "stopped", "cancelled"):
                    cur.execute("ROLLBACK")
                    raise ValueError("dialog cannot be archived in its current state")
                cur.execute("UPDATE dialogs SET archived=?, meta_version=?, draft_version=?, updated_ms=?, updated_order=? WHERE id=? AND meta_version=? AND archived=?",
                            (1 if archived else 0, expected + 1, row[5] + 1, _now_ms(), self._next_order(cur), dialog_id, expected, 1 if row[8] else 0))
                if cur.rowcount != 1:
                    cur.execute("ROLLBACK")
                    raise Conflict("stale meta version")
                snap = self._snapshot(cur, self._fetch_row(cur, dialog_id))
                cur.execute("COMMIT")
                return snap
            except BaseException:
                if self._conn.in_transaction:
                    try: cur.execute("ROLLBACK")
                    except sqlite3.Error: pass
                raise

    def session(self, dialog_id, run_id):
        with self._lock:
            rows = self._conn.execute(
                "SELECT session_id, text FROM messages WHERE dialog_id=? AND run_id=? AND role='user'",
                (dialog_id, run_id)).fetchone()
            if rows is None:
                raise ValueError("no matching run")
            original = self._conn.execute(
                "SELECT text FROM messages WHERE dialog_id=? AND run_id=? AND role='user'",
                (dialog_id, rows[0])).fetchone()
            return rows[0], original[0], rows[1]

    def finish(self, dialog_id, run_id, text, state):
        _check_id(dialog_id, "dialog_id")
        _check_id(run_id, "run_id")
        _check_text(text, "text", _MAX_ASSISTANT, nonblank=(state in ("done", "question")))
        if type(state) is not str or state not in ("done", "error", "pending", "question", "stopped", "cancelled"):
            raise ValueError("invalid state")
        if state in ("stopped", "cancelled") and text != "":
            raise ValueError("invalid state")
        with self._lock:
            self._ensure_open()
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                row = self._fetch_row(cur, dialog_id)
                if row[3] != "running" or row[6] != run_id:
                    cur.execute("ROLLBACK")
                    raise ValueError("no matching running run")
                if text != "":
                    cur.execute("INSERT INTO messages(dialog_id, role, text, run_id) VALUES(?,?,?,?)", (dialog_id, "assistant", text, run_id))
                cur.execute("UPDATE dialogs SET state=?, updated_ms=?, updated_order=? WHERE id=? AND state='running' AND run_id=?",
                            (state, _now_ms(), self._next_order(cur), dialog_id, run_id))
                if cur.rowcount != 1:
                    cur.execute("ROLLBACK")
                    raise ValueError("no matching running run")
                cur.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    try: cur.execute("ROLLBACK")
                    except sqlite3.Error: pass
                raise

    def add_clarification(self, dialog_id, run_id, text):
        _check_id(dialog_id, "dialog_id")
        _check_id(run_id, "run_id")
        _check_text(text, "text", 8000)
        with self._lock:
            self._ensure_open()
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                row = self._fetch_row(cur, dialog_id)
                if row[3] != "running" or row[6] != run_id:
                    cur.execute("ROLLBACK")
                    raise ValueError("no matching running run")
                cur.execute("INSERT INTO messages(dialog_id, role, text, run_id) VALUES(?,?,?,?)", (dialog_id, "clarification", text, run_id))
                cur.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    try: cur.execute("ROLLBACK")
                    except sqlite3.Error: pass
                raise

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._conn is not None:
                try: self._conn.close()
                except sqlite3.Error: pass
                self._conn = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False
