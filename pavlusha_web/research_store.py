"""Persistent research storage for Pavlusha 0.18 (stdlib-only SQLite).

Private-directory, thread-safe store accessed only through query(data).
All validation failures raise ValueError; no other exception types are
intentionally exposed for bad input.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import stat
import threading
import uuid
from pathlib import Path

__all__ = ["ResearchStore"]

_MAX_CSV_BYTES = 64 * 1024
_MAX_ROWS = 1000
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_DIGITS = re.compile(r"[0-9]+\Z")
_SIDE_ORDER = {"r": 0, "v": 1}


def _exact_keys(data, expected):
    if type(data) is not dict:
        raise ValueError("invalid query")
    if set(data.keys()) != set(expected):
        raise ValueError("invalid query fields")
    return data


def _check_text(v, name, max_len, *, multiline=False):
    if type(v) is not str or not v.strip() or len(v) > max_len:
        raise ValueError(f"invalid {name}")
    if any((ord(c) < 32 and not (multiline and c == "\n")) or 0xD800 <= ord(c) <= 0xDFFF for c in v):
        raise ValueError(f"invalid {name}")
    return v.strip()


def _check_id(v, name="id"):
    if type(v) is not str or not _HEX32.fullmatch(v):
        raise ValueError(f"invalid {name}")
    return v


def _check_request_id(v):
    if type(v) is not str or not _HEX32.fullmatch(v):
        raise ValueError("invalid request_id")
    return v


def _parse_csv(csv_text):
    """Return [(folio, side, line_number), ...]; raise ValueError with line."""
    if type(csv_text) is not str:
        raise ValueError("invalid csv")
    try:
        encoded = csv_text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("invalid csv: not valid UTF-8") from None
    if len(encoded) > _MAX_CSV_BYTES:
        raise ValueError("csv too large")
    reader = csv.reader(io.StringIO(csv_text.removeprefix("\ufeff"), newline=""), strict=True)
    rows = []
    try:
        for row in reader:
            if len(rows) > _MAX_ROWS:
                raise ValueError(f"line {reader.line_num}: too many rows")
            rows.append((row, reader.line_num))
    except csv.Error:
        raise ValueError(f"line {reader.line_num}: invalid csv") from None
    if not rows:
        raise ValueError("line 1: missing header")
    header, header_line = rows[0]
    if header != ["folio", "side"]:
        raise ValueError(f"line {header_line}: invalid header")
    records = []
    for row, line in rows[1:]:
        if len(row) != 2:
            raise ValueError(f"line {line}: expected 2 fields")
        folio_s, side = row
        if not _DIGITS.fullmatch(folio_s):
            raise ValueError(f"line {line}: invalid folio")
        try:
            folio = int(folio_s)
        except ValueError:
            raise ValueError(f"line {line}: invalid folio") from None
        if folio <= 0:
            raise ValueError(f"line {line}: invalid folio")
        if side not in _SIDE_ORDER:
            raise ValueError(f"line {line}: invalid side")
        records.append((folio, side, line))
    return records


class ResearchStore:
    def __init__(self, directory, *, existing_only=False):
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
        if existing_only and not (self._dir / "research.db").is_file():
            raise ValueError("Research journal unavailable")
        self._init_directory()
        self._init_db()

    @property
    def directory(self):
        return self._dir.resolve()

    def _init_directory(self):
        d = self._dir
        if any(part.is_symlink() for part in (d, *d.parents)):
            raise ValueError("directory must not use symlinks")
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = d.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("directory is not private")

    def _init_db(self):
        db_path = self._dir / "research.db"
        try:
            fd = os.open(db_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                st = db_path.with_name(db_path.name + suffix).lstat()
            except FileNotFoundError:
                if suffix:
                    continue
                raise
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1
                or st.st_uid != os.getuid()
                or stat.S_IMODE(st.st_mode) != 0o600
            ):
                raise ValueError("database is not private")
        try:
            conn = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        except sqlite3.Error:
            raise ValueError("cannot open database") from None
        self._conn = conn
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("CREATE TABLE IF NOT EXISTS research_identity(slot INTEGER PRIMARY KEY CHECK(slot=1), uid TEXT NOT NULL)")
            conn.execute("INSERT OR IGNORE INTO research_identity VALUES(1,?)", (uuid.uuid4().hex,))
            self.store_id = _check_id(conn.execute("SELECT uid FROM research_identity WHERE slot=1").fetchone()[0])
            conn.execute(
                "CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, title TEXT NOT NULL, question TEXT NOT NULL, seq INTEGER NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY, project_id TEXT NOT NULL, label TEXT NOT NULL, version INTEGER NOT NULL, sha256 TEXT NOT NULL, csv TEXT NOT NULL, seq INTEGER NOT NULL, UNIQUE(project_id, label, sha256), UNIQUE(project_id, label, version))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, project_id TEXT NOT NULL, a TEXT NOT NULL, b TEXT NOT NULL, request_id TEXT NOT NULL, result TEXT NOT NULL, seq INTEGER NOT NULL, UNIQUE(project_id, request_id))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS hypotheses(id TEXT PRIMARY KEY, project_id TEXT NOT NULL, claim TEXT NOT NULL, status TEXT NOT NULL, version INTEGER NOT NULL, seq INTEGER NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS hypothesis_entries(id TEXT PRIMARY KEY, hypothesis_id TEXT NOT NULL, project_id TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, run TEXT, key TEXT, version INTEGER NOT NULL, seq INTEGER NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS hypothesis_requests(project_id TEXT NOT NULL, request_id TEXT NOT NULL, op TEXT NOT NULL, fingerprint TEXT NOT NULL, response TEXT NOT NULL, PRIMARY KEY(project_id, request_id))"
            )
        except sqlite3.Error:
            conn.close()
            self._conn = None
            raise ValueError("cannot initialize database") from None

    def _ensure_open(self):
        if self._closed or self._conn is None:
            raise ValueError("store is closed")

    def _next_seq(self, cur, table):
        return int(cur.execute(f"SELECT COALESCE(MAX(seq), 0) + 1 FROM {table}").fetchone()[0])

    def project_info(self, project_id):
        with self._lock:
            self._ensure_open()
            row = self._conn.execute("SELECT title,question FROM projects WHERE id=?",
                                     (_check_id(project_id),)).fetchone()
            if row is None:
                raise ValueError("project not found")
            return {"title": row[0], "question": row[1]}

    def _require_project(self, cur, project_id):
        if cur.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone() is None:
            raise ValueError("project not found")

    def _require_source(self, cur, project_id, source_id):
        row = cur.execute(
            "SELECT csv FROM sources WHERE id=? AND project_id=?", (source_id, project_id)
        ).fetchone()
        if row is None:
            raise ValueError("source not found")
        return row[0]

    # -- dispatch ------------------------------------------------------
    def query(self, data):
        if type(data) is not dict:
            raise ValueError("invalid query")
        op = data.get("op")
        if type(op) is not str:
            raise ValueError("invalid op")
        if op == "export":
            from .research_export import export_project

            return export_project(self, data)
        with self._lock:
            self._ensure_open()
            try:
                if op == "list":
                    return self._list(data)
                if op == "create":
                    return self._create(data)
                if op == "project":
                    return self._project(data)
                if op == "import":
                    return self._import(data)
                if op == "source":
                    _exact_keys(data, {"op", "project", "source"})
                    text = self._require_source(
                        self._conn.cursor(), _check_id(data["project"]), _check_id(data["source"])
                    )
                    return {"csv": text}
                if op == "compare":
                    return self._compare(data)
                if op == "run":
                    return self._run(data)
                if op in ("hypotheses", "hypothesis", "propose", "record"):
                    from . import research_hypotheses as _rh

                    if op == "hypotheses":
                        return _rh.list_hypotheses(self, data)
                    if op == "hypothesis":
                        return _rh.get_hypothesis(self, data)
                    if op == "propose":
                        return _rh.propose(self, data)
                    return _rh.record(self, data)
            except sqlite3.Error:
                raise ValueError("database error") from None
            raise ValueError("unknown op")

    def _list(self, data):
        _exact_keys(data, {"op"})
        rows = self._conn.execute("SELECT id,title,question FROM projects ORDER BY seq DESC").fetchall()
        return {"projects": [{"id": r[0], "title": r[1], "question": r[2]} for r in rows]}

    def _create(self, data):
        _exact_keys(data, {"op", "title", "question"})
        title = _check_text(data["title"], "title", 500)
        question = _check_text(data["question"], "question", 10000)
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            pid = uuid.uuid4().hex
            cur.execute(
                "INSERT INTO projects(id,title,question,seq) VALUES(?,?,?,?)",
                (pid, title, question, self._next_seq(cur, "projects")),
            )
            cur.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                try:
                    cur.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {"id": pid, "title": title, "question": question}

    def _project(self, data):
        _exact_keys(data, {"op", "project"})
        pid = _check_id(data["project"], "project")
        cur = self._conn.cursor()
        self._require_project(cur, pid)
        sources = [
            {"id": r[0], "label": r[1], "version": int(r[2]), "sha256": r[3]}
            for r in cur.execute(
                "SELECT id,label,version,sha256 FROM sources WHERE project_id=? ORDER BY seq DESC",
                (pid,),
            ).fetchall()
        ]
        runs = [
            {"id": r[0], "a": r[1], "b": r[2]}
            for r in cur.execute(
                "SELECT id,a,b FROM runs WHERE project_id=? ORDER BY seq DESC", (pid,)
            ).fetchall()
        ]
        return {"sources": sources, "runs": runs}

    def _import(self, data):
        _exact_keys(data, {"op", "project", "label", "csv"})
        pid = _check_id(data["project"], "project")
        label = _check_text(data["label"], "label", 200)
        if type(data["csv"]) is not str:
            raise ValueError("invalid csv")
        _parse_csv(data["csv"])  # validate before any write
        sha = hashlib.sha256(data["csv"].encode("utf-8")).hexdigest()
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._require_project(cur, pid)
            existing = cur.execute(
                "SELECT id,label,version,sha256 FROM sources WHERE project_id=? AND label=? AND sha256=?",
                (pid, label, sha),
            ).fetchone()
            if existing is not None:
                cur.execute("COMMIT")
                return {
                    "id": existing[0],
                    "label": existing[1],
                    "version": int(existing[2]),
                    "sha256": existing[3],
                }
            version = int(
                cur.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 FROM sources WHERE project_id=? AND label=?",
                    (pid, label),
                ).fetchone()[0]
            )
            sid = uuid.uuid4().hex
            cur.execute(
                "INSERT INTO sources(id,project_id,label,version,sha256,csv,seq) VALUES(?,?,?,?,?,?,?)",
                (sid, pid, label, version, sha, data["csv"], self._next_seq(cur, "sources")),
            )
            cur.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                try:
                    cur.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {"id": sid, "label": label, "version": version, "sha256": sha}

    def _compare(self, data):
        _exact_keys(data, {"op", "project", "a", "b", "request_id"})
        pid = _check_id(data["project"], "project")
        a = _check_id(data["a"], "a")
        b = _check_id(data["b"], "b")
        if a == b:
            raise ValueError("choose two different snapshots")
        request_id = _check_request_id(data["request_id"])
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._require_project(cur, pid)
            prior = cur.execute(
                "SELECT a,b,result FROM runs WHERE project_id=? AND request_id=?", (pid, request_id)
            ).fetchone()
            if prior is not None:
                if prior[0] != a or prior[1] != b:
                    raise ValueError("request_id reused with different arguments")
                result = json.loads(prior[2])
                cur.execute("COMMIT")
                return result
            csv_a = self._require_source(cur, pid, a)
            csv_b = self._require_source(cur, pid, b)
            result = self._build_result(uuid.uuid4().hex, a, b, csv_a, csv_b)
            cur.execute(
                "INSERT INTO runs(id,project_id,a,b,request_id,result,seq) VALUES(?,?,?,?,?,?,?)",
                (
                    result["id"],
                    pid,
                    a,
                    b,
                    request_id,
                    json.dumps(
                        result,
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=False,
                        allow_nan=False,
                    ),
                    self._next_seq(cur, "runs"),
                ),
            )
            cur.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                try:
                    cur.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return result

    @staticmethod
    def _build_result(run_id, a, b, csv_a, csv_b):
        def by_key(text):
            mapping = {}
            for folio, side, line in _parse_csv(text):
                mapping.setdefault((folio, side), []).append(line)
            return mapping

        ma, mb = by_key(csv_a), by_key(csv_b)
        rows = []
        for folio, side in sorted(set(ma) | set(mb), key=lambda k: (k[0], _SIDE_ORDER[k[1]])):
            rows.append(
                {
                    "key": f"{folio}{side}",
                    "a": list(ma.get((folio, side), [])),
                    "b": list(mb.get((folio, side), [])),
                }
            )
        return {"id": run_id, "a": a, "b": b, "rows": rows}

    def _run(self, data):
        _exact_keys(data, {"op", "project", "run"})
        pid = _check_id(data["project"], "project")
        run_id = _check_id(data["run"], "run")
        cur = self._conn.cursor()
        self._require_project(cur, pid)
        row = cur.execute(
            "SELECT result FROM runs WHERE id=? AND project_id=?", (run_id, pid)
        ).fetchone()
        if row is None:
            raise ValueError("run not found")
        return json.loads(row[0])

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False
