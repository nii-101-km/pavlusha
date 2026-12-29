"""Append-only revisions. Every query is bound to an explicit memory scope."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
from threading import RLock
from time import time_ns
from uuid import uuid4

from .history_window import HistoryCursor


class Conflict(ValueError):
    """The caller must reread the current revision before writing."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS store_identity (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1), store_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS revisions (
    scope TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL,
    parent_id TEXT, title TEXT NOT NULL, content TEXT NOT NULL,
    archived INTEGER NOT NULL, deleted INTEGER NOT NULL,
    links TEXT NOT NULL, sources TEXT NOT NULL,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
    PRIMARY KEY (scope, id, version)
);
CREATE VIEW IF NOT EXISTS current AS
    SELECT r.* FROM revisions r WHERE version = (
        SELECT max(version) FROM revisions v WHERE v.scope=r.scope AND v.id=r.id
    );
CREATE TABLE IF NOT EXISTS cores (
    scope TEXT NOT NULL, version INTEGER NOT NULL, content TEXT NOT NULL,
    updated_at INTEGER NOT NULL, PRIMARY KEY (scope, version)
);
CREATE TABLE IF NOT EXISTS core_bindings (
    scope TEXT NOT NULL, session_id TEXT NOT NULL, epoch INTEGER NOT NULL,
    global_version INTEGER NOT NULL, local_version INTEGER NOT NULL,
    PRIMARY KEY (scope, session_id, epoch)
);
CREATE TABLE IF NOT EXISTS progress (
    scope TEXT PRIMARY KEY, through_turn INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS history_checkpoints (
    scope TEXT NOT NULL, session_id TEXT NOT NULL, through_turn INTEGER NOT NULL, offset INTEGER NOT NULL,
    CHECK (through_turn >= 0), CHECK (offset >= 0), CHECK (NOT (offset > 0 AND through_turn = 0)),
    PRIMARY KEY (scope, session_id)
);
CREATE TABLE IF NOT EXISTS audit_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, created_at INTEGER NOT NULL,
    action TEXT NOT NULL, note_id TEXT NOT NULL, revision INTEGER NOT NULL
);
"""


def _hypothesis_text(title, content):
    """Match literal labels and require a claim in both title and body."""
    if type(title) is not str or type(content) is not str:
        return False
    if len(title) > 256 or len(content) > 4000 or not title.isprintable():
        return False
    for prefix in ("[Hypothesis] ", "[Предположение] "):
        if title.startswith(prefix):
            return (any(c.isalnum() for c in title[len(prefix):])
                    and any(c.isalnum() for c in content)
                    and all(c in "\t\r\n" or not (ord(c) < 32 or 127 <= ord(c) <= 159)
                            for c in content))
    return False


class MemoryStore:
    filename = "pavlusha-memory.sqlite3"

    def __init__(self, directory=None, *, read_only=False, existing_only=False):
        existing_only = existing_only or read_only
        if existing_only and directory is None:
            raise ValueError("Expected an existing memory database")
        path = ":memory:"
        if directory is not None:
            root = Path(directory)
            if not existing_only:
                root.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = root / self.filename
            if path.is_symlink() or root.is_symlink():
                raise ValueError("Memory storage cannot be a symbolic link")
            if not existing_only:
                try:
                    path.touch(mode=0o600, exist_ok=False)
                except FileExistsError:
                    pass
            if not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_mode & 0o077:
                raise ValueError("Expected a private memory database")
        self.path = None if directory is None else path.resolve(strict=True)
        self._lock = RLock()
        if existing_only:
            path = self.path.as_uri() + ("?mode=ro" if read_only else "?mode=rw")
        self._db = sqlite3.connect(path, uri=existing_only, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.create_function("hypothesis_text", 2, _hypothesis_text, deterministic=True)
        self._db.create_function("fold", 1, str.casefold, deterministic=True)
        try:
            if read_only:
                self._db.execute("PRAGMA query_only=ON")
            elif not existing_only:
                self._db.executescript(_SCHEMA)
                self._db.execute("INSERT OR IGNORE INTO store_identity VALUES (1, ?)", (uuid4().hex,))
            identity = self._db.execute("SELECT store_id FROM store_identity WHERE singleton=1").fetchone()
            if identity is None:
                raise ValueError("Missing memory store identity")
            self.store_id = identity[0]
        except BaseException:
            self._db.close()
            raise

    def ensure_open(self):
        with self._lock:
            try:
                self._db.execute("SELECT 1")
            except sqlite3.ProgrammingError:
                raise ValueError("Memory store is closed") from None

    def close(self):
        with self._lock:
            self._db.close()

    @contextmanager
    def transaction(self):
        """Group record changes, core publication and cursor advancement atomically."""
        with self._lock:
            nested = self._db.in_transaction
            self._db.execute("SAVEPOINT edit" if nested else "BEGIN IMMEDIATE")
            try:
                yield self
                self._db.execute("RELEASE edit" if nested else "COMMIT")
            except BaseException:
                if nested:
                    self._db.execute("ROLLBACK TO edit")
                    self._db.execute("RELEASE edit")
                else:
                    self._db.rollback()
                raise

    def scope(self, name):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Missing memory scope")
        return Scope(self, name)

    # Fixed actions audited only for successful NoteEditor mutations.
    _AUDIT_ACTIONS = frozenset({
        "memory_create", "memory_update", "memory_move", "memory_link",
        "memory_archive", "memory_restore", "memory_revert",
    })

    def _record_audit(self, action, note_id, revision):
        """Insert one private audit row in the caller's transaction.

        Only a monotonically increasing key, timestamp, fixed action,
        resulting revision and opaque canonical note ID are stored.
        Must be called inside transaction(); failure rolls back the
        revision written in that transaction.
        """
        if action not in self._AUDIT_ACTIONS:
            raise ValueError("Invalid audit action")
        if (type(note_id) is not str or len(note_id) != 32
                or any(c not in "0123456789abcdef" for c in note_id)):
            raise ValueError("Invalid audit note ID")
        if type(revision) is not int or revision < 1:
            raise ValueError("Invalid audit revision")
        with self._lock:
            if not self._db.in_transaction:
                raise ValueError("Audit requires an active transaction")
            cursor = self._db.execute(
                "INSERT INTO audit_log (created_at, action, note_id, revision) VALUES (?,?,?,?)",
                (time_ns(), action, note_id, revision))
            if cursor.rowcount != 1:
                raise sqlite3.IntegrityError("Missing memory audit entry")


def _record(row):
    if row is None:
        raise KeyError("Memory entry unavailable")
    data = dict(row)
    data.pop("scope")
    for field in ("links", "sources"):
        data[field] = json.loads(data[field])
    for field in ("archived", "deleted"):
        data[field] = bool(data[field])
    return data


class Scope:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def _query(self, sql, *params):
        return self.store._db.execute(sql, (self.name, *params))

    def read(self, entry, version=None):
        with self.store._lock:
            if version is not None:
                return _record(self._query("SELECT * FROM revisions WHERE scope=? AND id=? AND version=?",
                                           entry, version).fetchone())
            return _record(self._query("SELECT * FROM current WHERE scope=? AND id=? AND NOT deleted",
                                       entry).fetchone())

    def versions(self, entry, *, offset=0, limit=None):
        if type(offset) is not int or not 0 <= offset < 2**31:
            raise ValueError("Invalid version offset")
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 100):
            raise ValueError("Invalid version limit")
        with self.store._lock:
            return [dict(row) for row in self._query(
                "SELECT version,updated_at,deleted FROM revisions WHERE scope=? AND id=? "
                "ORDER BY version DESC LIMIT ? OFFSET ?", entry, -1 if limit is None else limit, offset)]

    def _append(self, data):
        if not isinstance(data["title"], str) or not data["title"].strip() or len(data["title"]) > 256:
            raise ValueError("Invalid title")
        if type(data["content"]) is not str or type(data["archived"]) is not bool:
            raise ValueError("Invalid memory content or archive flag")
        for field in ("links", "sources"):
            refs = data[field]
            if type(refs) is not list or any(type(v) is not str or not v for v in refs):
                raise ValueError("Expected a list of reference IDs")
        for link in data["links"]:
            if not self.versions(link, limit=1):
                raise ValueError("Unknown link in this scope")
        parent = data["parent_id"]
        while parent is not None:
            if type(parent) is not str or parent == data["id"]:
                raise ValueError("Invalid or cyclic parent")
            parent = self.read(parent)["parent_id"]
        data["version"] += 1
        data["updated_at"] = time_ns()
        self._query("INSERT INTO revisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    data["id"], data["version"], data["parent_id"], data["title"], data["content"],
                    data["archived"], data["deleted"], json.dumps(data["links"]), json.dumps(data["sources"]),
                    data["created_at"], data["updated_at"])
        return data

    def create(self, title, content="", *, parent_id=None, links=None, sources=None):
        with self.store.transaction():
            return self._append(dict(id=uuid4().hex, version=0, title=title, content=content, parent_id=parent_id,
                                     links=[] if links is None else links, sources=[] if sources is None else sources,
                                     archived=False, deleted=False, created_at=time_ns()))

    def _expected(self, entry, expected):
        row = _record(self._query("SELECT * FROM current WHERE scope=? AND id=?", entry).fetchone())
        if type(expected) is not int or row["version"] != expected:
            raise Conflict("Memory entry changed")
        return row

    def update(self, entry, expected, **changes):
        if not changes or changes.keys() - {"title", "content", "parent_id", "links", "sources", "archived"}:
            raise ValueError("Invalid memory fields")
        with self.store.transaction():
            row = self._expected(entry, expected)
            if row["deleted"]:
                raise KeyError("Deleted entry")
            return self._append(dict(row, **changes))

    def delete(self, entry, expected):
        with self.store.transaction():
            row = self._expected(entry, expected)
            if row["deleted"] or self.browse(parent_id=entry, area="all"):
                raise ValueError("Only live leaves can be deleted")
            return self._append(dict(row, deleted=True))

    def revert(self, entry, expected, version):
        with self.store.transaction():
            current = self._expected(entry, expected)
            old = self.read(entry, version)
            if old["deleted"]:
                raise ValueError("Select a live version")
            return self._append(dict(old, version=current["version"]))

    def browse(self, *, parent_id=None, query=None, area="active", limit=50, offset=0):
        """List direct children or search the entire scope. Descendants inherit archival."""
        if area not in ("active", "archive", "all") or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid area or limit")
        if type(offset) is not int or offset < 0:
            raise ValueError("Invalid offset")
        if query is None:
            predicate, args = "parent_id IS ?", (parent_id,)
        elif isinstance(query, str) and query.strip():
            predicate, args = "instr(fold(title), ?) OR instr(fold(content), ?)", (query.casefold(),)*2
        else:
            raise ValueError("Empty search")
        flag = {"all": None, "active": 0, "archive": 1}[area]
        with self.store._lock:
            rows = self._query(f"""
                WITH RECURSIVE live AS (SELECT * FROM current WHERE scope=? AND NOT deleted),
                tree(id,hidden) AS (
                    SELECT id, archived FROM live WHERE parent_id IS NULL
                    UNION ALL
                    SELECT c.id, c.archived OR p.hidden FROM live c JOIN tree p ON c.parent_id=p.id
                )
                SELECT id,parent_id,title,version,hidden AS archived FROM live JOIN tree USING(id)
                WHERE ({predicate}) AND (? IS NULL OR hidden=?)
                ORDER BY fold(title),id LIMIT ? OFFSET ?
            """, *args, flag, flag, limit, offset)
            return [dict(row, archived=bool(row["archived"])) for row in rows]

    def recent_hypotheses(self):
        """Return at most three most recently updated active root hypotheses.

        Read-only candidate selection for individual scopes only. A
        candidate is a current, undeleted, unarchived root note whose
        title starts with the exact, case-sensitive prefix
        ``[Hypothesis] `` or ``[Предположение] `` (no LIKE, no case
        folding), with a meaningful suffix and body, within the title
        and content bounds, and with no undeleted child in this scope
        (archived children still exclude it). Results are ordered by
        ``updated_at`` descending, then ``id`` descending, and are
        detached dicts containing only ``id``, ``version``, ``title``
        and ``content``.
        """
        if not isinstance(self.name, str) or self.name.casefold() == "global":
            raise ValueError("Expected an individual memory scope")
        with self.store._lock:
            rows = self._query("""
                SELECT h.id, h.version, h.title, h.content FROM current AS h
                WHERE h.scope=? AND h.parent_id IS NULL AND NOT h.deleted AND NOT h.archived
                  AND length(h.title) <= 256 AND length(h.content) <= 4000
                  AND hypothesis_text(h.title, h.content)
                  AND NOT EXISTS (
                      SELECT 1 FROM current AS child
                      WHERE child.scope=h.scope AND child.parent_id=h.id AND NOT child.deleted
                  )
                ORDER BY h.updated_at DESC, h.id DESC LIMIT 3""")
            return [dict(row) for row in rows]

    def core(self, version=None):
        if version == 0:
            return dict(version=0, content="")
        with self.store._lock:
            row = self._query("SELECT version,content FROM cores WHERE scope=? AND (? IS NULL OR version=?) "
                              "ORDER BY version DESC LIMIT 1", version, version).fetchone()
            if row is None and version is not None:
                raise KeyError("Unknown memory core")
            return dict(row) if row else dict(version=0, content="")

    def publish(self, content, expected):
        with self.store.transaction():
            if type(content) is not str or type(expected) is not int or self.core()["version"] != expected:
                raise Conflict("Invalid or outdated memory core")
            self._query("INSERT INTO cores VALUES (?,?,?,?)", expected + 1, content, time_ns())
            return self.core()

    def pinned_cores(self, session_id, epoch):
        """Freeze both revisions together, including an initially empty core."""
        if type(session_id) is not str or not session_id.strip():
            raise ValueError("Missing memory session ID")
        if self.name == "global" or type(epoch) is not int or not 0 <= epoch < 2**63:
            raise ValueError("Expected an individual memory scope and context epoch")
        shared = self.store.scope("global")
        with self.store.transaction():
            row = self._query("SELECT global_version, local_version FROM core_bindings "
                              "WHERE scope=? AND session_id=? AND epoch=?", session_id, epoch).fetchone()
            if row is None:
                global_core, local_core = shared.core(), self.core()
                self._query("INSERT INTO core_bindings VALUES (?,?,?,?,?)", session_id, epoch,
                            global_core["version"], local_core["version"])
                return global_core, local_core
            return shared.core(row[0]), self.core(row[1])

    def cursor(self):
        with self.store._lock:
            row = self._query("SELECT through_turn FROM progress WHERE scope=?").fetchone()
            return row[0] if row else 0

    def advance(self, expected, through):
        with self.store.transaction():
            if type(expected) is not int or type(through) is not int or through <= expected or self.cursor() != expected:
                raise Conflict("Invalid history range")
            self._query("INSERT OR REPLACE INTO progress VALUES (?,?)", through)

    @staticmethod
    def _validate_history_session_id(session_id):
        if type(session_id) is not str or not session_id.strip() or not session_id.isprintable():
            raise ValueError("Invalid history session ID")
        return session_id

    @classmethod
    def _validate_history_cursor(cls, cursor):
        if type(cursor) is not HistoryCursor:
            raise ValueError("Invalid history cursor")
        cls._validate_history_session_id(cursor.session_id)
        if type(cursor.through_turn) is not int or not 0 <= cursor.through_turn < 2**63:
            raise ValueError("Invalid history cursor")
        if type(cursor.offset) is not int or not 0 <= cursor.offset < 2**63:
            raise ValueError("Invalid history cursor")
        if cursor.offset and not cursor.through_turn:
            raise ValueError("Invalid history cursor")
        return cursor

    @staticmethod
    def _history_position(cursor):
        # Nonzero offset: current partial turn. Offset zero at same turn:
        # fully consumed, sorts after any nonzero offset on that turn.
        return (cursor.through_turn, cursor.offset == 0, cursor.offset)

    def history_cursor(self, session_id):
        self._validate_history_session_id(session_id)
        with self.store._lock:
            row = self._query("SELECT through_turn, offset FROM history_checkpoints WHERE scope=? AND session_id=?", session_id).fetchone()
        if row is None:
            return HistoryCursor(session_id=session_id, through_turn=0, offset=0)
        return self._validate_history_cursor(HistoryCursor(session_id, row[0], row[1]))

    def advance_history(self, expected, updated):
        self._validate_history_cursor(expected)
        self._validate_history_cursor(updated)
        if expected.session_id != updated.session_id:
            raise ValueError("History cursors belong to different sessions")
        if self._history_position(updated) <= self._history_position(expected):
            raise ValueError("History cursor must advance")
        with self.store.transaction():
            current = self.history_cursor(expected.session_id)
            if current != expected:
                raise Conflict("History cursor changed")
            write = self._query(
                "INSERT OR REPLACE INTO history_checkpoints VALUES (?,?,?,?)",
                expected.session_id, updated.through_turn, updated.offset)
            if write.rowcount != 1:
                raise sqlite3.IntegrityError("History checkpoint not saved")
