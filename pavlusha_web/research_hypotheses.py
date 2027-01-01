"""Hypotheses storage for Pavlusha 0.18 (stdlib-only SQLite).

Called only from ResearchStore.query, which holds the store lock.
All validation failures raise ValueError; user content is never executed.
"""

from __future__ import annotations
import json
import sqlite3
import uuid
from .research_store import _exact_keys, _check_text, _check_id, _check_request_id

_KINDS = {"evidence", "objection", "support", "reject", "reopen"}
_LINKED = {"evidence", "objection"}


def _dump(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _rollback(store, cur):
    if store._conn is not None and store._conn.in_transaction:
        try:
            cur.execute("ROLLBACK")
        except sqlite3.Error:
            pass


def _check_version(v):
    if type(v) is not int or v <= 0:
        raise ValueError("invalid version")
    return v


def _public(row):
    return {"id": row[0], "claim": row[1], "status": row[2], "version": int(row[3])}


def _idempotent_lookup(cur, pid, request_id, op, fingerprint):
    prior = cur.execute(
        "SELECT op, fingerprint, response FROM hypothesis_requests WHERE project_id=? AND request_id=?",
        (pid, request_id),
    ).fetchone()
    if prior is None:
        return None
    if prior[0] != op or prior[1] != fingerprint:
        raise ValueError("request_id reused with different arguments")
    return json.loads(prior[2])


def _save_request(cur, pid, request_id, op, fingerprint, response):
    cur.execute(
        "INSERT INTO hypothesis_requests(project_id, request_id, op, fingerprint, response) VALUES(?,?,?,?,?)",
        (pid, request_id, op, fingerprint, _dump(response)),
    )


def list_hypotheses(store, data):
    _exact_keys(data, {"op", "project"})
    pid = _check_id(data["project"], "project")
    cur = store._conn.cursor()
    store._require_project(cur, pid)
    rows = cur.execute(
        "SELECT id, claim, status, version FROM hypotheses WHERE project_id=? ORDER BY seq DESC", (pid,)
    ).fetchall()
    return {"items": [_public(r) for r in rows]}


def get_hypothesis(store, data):
    _exact_keys(data, {"op", "project", "id"})
    pid = _check_id(data["project"], "project")
    hid = _check_id(data["id"], "id")
    cur = store._conn.cursor()
    store._require_project(cur, pid)
    row = cur.execute(
        "SELECT id, claim, status, version FROM hypotheses WHERE id=? AND project_id=?", (hid, pid)
    ).fetchone()
    if row is None:
        raise ValueError("hypothesis not found")
    entries = [
        {"kind": r[0], "text": r[1], "run": r[2], "key": r[3], "version": int(r[4])}
        for r in cur.execute(
            "SELECT kind, text, run, key, version FROM hypothesis_entries WHERE hypothesis_id=? AND project_id=? AND version<=? ORDER BY version",
            (hid, pid, row[3]),
        ).fetchall()
    ]
    result = _public(row)
    result["entries"] = entries
    return result


def propose(store, data):
    _exact_keys(data, {"op", "project", "claim", "request_id"})
    pid = _check_id(data["project"], "project")
    claim = _check_text(data["claim"], "claim", 500)
    request_id = _check_request_id(data["request_id"])
    fingerprint = _dump({"op": "propose", "claim": claim})
    cur = store._conn.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE")
        store._require_project(cur, pid)
        prior = _idempotent_lookup(cur, pid, request_id, "propose", fingerprint)
        if prior is not None:
            cur.execute("COMMIT")
            return prior
        hid = uuid.uuid4().hex
        cur.execute(
            "INSERT INTO hypotheses(id, project_id, claim, status, version, seq) VALUES(?,?,?,?,?,?)",
            (hid, pid, claim, "open", 1, store._next_seq(cur, "hypotheses")),
        )
        response = {"id": hid, "claim": claim, "status": "open", "version": 1}
        _save_request(cur, pid, request_id, "propose", fingerprint, response)
        cur.execute("COMMIT")
    except BaseException:
        _rollback(store, cur)
        raise
    return response


def record(store, data):
    _exact_keys(data, {"op", "project", "id", "version", "kind", "text", "run", "key", "request_id"})
    pid = _check_id(data["project"], "project")
    hid = _check_id(data["id"], "id")
    version = _check_version(data["version"])
    kind = data["kind"]
    if type(kind) is not str or kind not in _KINDS:
        raise ValueError("invalid kind")
    text = _check_text(data["text"], "text", 2000, multiline=True)
    request_id = _check_request_id(data["request_id"])
    if kind in _LINKED:
        run = _check_id(data["run"], "run")
        key = data["key"]
        if type(key) is not str or not key:
            raise ValueError("invalid key")
    else:
        if data["run"] is not None:
            raise ValueError("invalid run")
        if data["key"] is not None:
            raise ValueError("invalid key")
        run = None
        key = None
    fingerprint = _dump(
        {
            "op": "record",
            "id": hid,
            "version": version,
            "kind": kind,
            "text": text,
            "run": run,
            "key": key,
        }
    )
    cur = store._conn.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE")
        store._require_project(cur, pid)
        prior = _idempotent_lookup(cur, pid, request_id, "record", fingerprint)
        if prior is not None:
            cur.execute("COMMIT")
            return prior
        row = cur.execute(
            "SELECT id, claim, status, version FROM hypotheses WHERE id=? AND project_id=?", (hid, pid)
        ).fetchone()
        if row is None:
            raise ValueError("hypothesis not found")
        if int(row[3]) != version:
            raise ValueError("Hypothesis changed. Reload before saving.")
        status = row[2]
        if kind in _LINKED:
            if status != "open":
                raise ValueError("hypothesis is not open")
            rrow = cur.execute(
                "SELECT result FROM runs WHERE id=? AND project_id=?", (run, pid)
            ).fetchone()
            if rrow is None:
                raise ValueError("run not found")
            try:
                result = json.loads(rrow[0])
            except json.JSONDecodeError:
                raise ValueError("database error") from None
            keys = {r.get("key") for r in result.get("rows", []) if type(r) is dict}
            if key not in keys:
                raise ValueError("invalid key")
            new_status = "open"
        elif kind in ("support", "reject"):
            if status != "open":
                raise ValueError("hypothesis is not open")
            linked = cur.execute(
                "SELECT 1 FROM hypothesis_entries WHERE hypothesis_id=? AND project_id=? AND kind IN ('evidence','objection') LIMIT 1",
                (hid, pid),
            ).fetchone()
            if linked is None:
                raise ValueError("hypothesis has no linked entries")
            new_status = "supported" if kind == "support" else "rejected"
        else:  # reopen
            if status == "open":
                raise ValueError("hypothesis is not closed")
            new_status = "open"
        new_version = int(row[3]) + 1
        cur.execute(
            "INSERT INTO hypothesis_entries(id, hypothesis_id, project_id, kind, text, run, key, version, seq) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                uuid.uuid4().hex,
                hid,
                pid,
                kind,
                text,
                run,
                key,
                new_version,
                store._next_seq(cur, "hypothesis_entries"),
            ),
        )
        cur.execute(
            "UPDATE hypotheses SET status=?, version=? WHERE id=? AND project_id=? AND version=?",
            (new_status, new_version, hid, pid, int(row[3])),
        )
        if cur.rowcount != 1:
            raise ValueError("Hypothesis changed. Reload before saving.")
        response = {"id": hid, "claim": row[1], "status": new_status, "version": new_version}
        _save_request(cur, pid, request_id, "record", fingerprint, response)
        cur.execute("COMMIT")
    except BaseException:
        _rollback(store, cur)
        raise
    return response
