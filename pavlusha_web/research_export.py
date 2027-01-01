"""Server-side research journal export for Pavlusha 0.18 (stdlib-only).

Exports one allowlisted, deterministic representation of a single project
as Markdown or JSON. No disk writes, no execution of embedded content.
All validation failures raise a generic ValueError without private data.
"""

from __future__ import annotations

import json
import re
import sqlite3

from .research_context import comparison_rows, public_text

__all__ = ["export_project"]

_MAX_BYTES = 8 * 1024 * 1024
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_KEY = re.compile(r"[0-9]+[rv]\Z")
_KINDS = {"evidence", "objection", "support", "reject", "reopen"}
_LINKED = {"evidence", "objection"}
_STATUSES = {"open", "supported", "rejected"}
_NOTE = (
    "Reproduction note: the original catalogs matching the listed SHA-256 hashes "
    "are needed to reproduce comparison results. This export does not include catalog contents."
)

# Obvious local absolute paths (not a general secret/path detector).
_PATH_RE = re.compile(
    r"(?:^|[\s\"'\(\[])~/(?:[^\s\"'\]\)]*)?"
    r"|(?:^|[\s\"'\(\[])\\[A-Za-z0-9._-]+\\"
    r"|\b[A-Za-z]:[\\/]"
    r"|(?:^|[\s\"'\(\[])/(?:home|Users|root|tmp|var|etc|private|mnt|opt|srv|work|data|usr|bin|sbin)(?:/|$|[\s\"'\]\)])"
)
_CRED_RE = re.compile(
    r"\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|token|credential|private[_-]?key)\s*[:=]\s*\S+"
    r"|\bbearer\s+\S+"
    r"|\b(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{8,}|gho_[A-Za-z0-9]{8,}|AKIA[0-9A-Z]{16})"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----",
    re.IGNORECASE,
)


def _invalid():
    raise ValueError("invalid export request")


def _check_free_text(v):
    if type(v) is not str:
        _invalid()
    if any((ord(c) < 32 and c not in "\n\t") or ord(c) == 0x7F or 0xD800 <= ord(c) <= 0xDFFF for c in v):
        _invalid()
    if _PATH_RE.search(v) or _CRED_RE.search(v):
        raise ValueError("Check journal text for private paths or credentials before exporting.")
    return v


def _check_int(v, *, minimum=None):
    if type(v) is not int or (minimum is not None and v < minimum):
        _invalid()
    return v


def _check_hex32(v):
    if type(v) is not str or not _HEX32.fullmatch(v):
        _invalid()
    return v


def _validate_request(data):
    if type(data) is not dict or set(data.keys()) != {"op", "project", "format"}:
        _invalid()
    if data["op"] != "export":
        _invalid()
    _check_hex32(data["project"])
    if type(data["format"]) is not str or data["format"] not in ("markdown", "json"):
        _invalid()
    return data["project"], data["format"]


def _snapshot(store, pid, fmt):
    with store._lock:
        store._ensure_open()
        conn = store._conn
        started = not conn.in_transaction
        if started:
            conn.execute("BEGIN")
        try:
            return _build(conn.cursor(), pid, fmt)
        except sqlite3.Error:
            raise ValueError("invalid export request") from None
        finally:
            if started:
                conn.rollback()


def _build(cur, pid, fmt):
    # Bound input before expanding repeated comparison results into Python objects.
    budget = _MAX_BYTES

    def records(sql, params):
        nonlocal budget
        for record in cur.execute(sql, params):
            budget -= sum(len(value) for value in record if isinstance(value, str))
            if budget < 0:
                raise ValueError("export too large")
            yield record

    row = cur.execute("SELECT title, question FROM projects WHERE id=?", (pid,)).fetchone()
    if row is None:
        _invalid()
    title = _check_free_text(row[0])
    question = _check_free_text(row[1])

    sources = []
    source_by_id = {}
    for idx, r in enumerate(
        records(
            "SELECT id, label, version, sha256 FROM sources WHERE project_id=? ORDER BY seq ASC", (pid,)
        ),
        start=1,
    ):
        sid, label, version, sha = r
        _check_hex32(sid)
        _check_free_text(label)
        _check_int(version, minimum=1)
        if type(sha) is not str or not _SHA256.fullmatch(sha):
            _invalid()
        if sid in source_by_id:
            _invalid()
        entry = {"id": f"S{idx}", "label": label, "version": version, "sha256": sha}
        sources.append(entry)
        source_by_id[sid] = entry

    runs = []
    run_by_id = {}
    for idx, r in enumerate(
        records("SELECT id, a, b, result FROM runs WHERE project_id=? ORDER BY seq ASC", (pid,)), start=1
    ):
        rid, a, b, result_text = r
        _check_hex32(rid)
        _check_hex32(a)
        _check_hex32(b)
        if a == b or a not in source_by_id or b not in source_by_id:
            _invalid()
        rows = comparison_rows(rid, a, b, result_text)
        if rid in run_by_id:
            _invalid()
        entry = {"id": f"R{idx}", "a": source_by_id[a]["id"], "b": source_by_id[b]["id"], "rows": rows}
        runs.append(entry)
        run_by_id[rid] = entry

    hypotheses = []
    hyp_by_id = {}
    for idx, r in enumerate(
        records(
            "SELECT id, claim, status, version FROM hypotheses WHERE project_id=? ORDER BY seq ASC",
            (pid,),
        ),
        start=1,
    ):
        hid, claim, status, version = r
        _check_hex32(hid)
        _check_free_text(claim)
        if type(status) is not str or status not in _STATUSES:
            _invalid()
        _check_int(version, minimum=1)
        if hid in hyp_by_id:
            _invalid()
        entry = {"id": f"H{idx}", "claim": claim, "status": status, "version": version, "history": []}
        hypotheses.append(entry)
        hyp_by_id[hid] = entry

    for r in records(
        "SELECT hypothesis_id, project_id, kind, text, run, key, version FROM hypothesis_entries "
        "WHERE project_id=? ORDER BY version ASC, seq ASC",
        (pid,),
    ):
        hid, entry_pid, kind, text, run, key, version = r
        if entry_pid != pid or hid not in hyp_by_id:
            _invalid()
        _check_hex32(hid)
        if type(kind) is not str or kind not in _KINDS:
            _invalid()
        _check_free_text(text)
        _check_int(version, minimum=1)
        if version > hyp_by_id[hid]["version"]:
            _invalid()
        if kind in _LINKED:
            _check_hex32(run)
            if type(key) is not str or not _KEY.fullmatch(key):
                _invalid()
            if run not in run_by_id:
                _invalid()
            if key not in {row["key"] for row in run_by_id[run]["rows"]}:
                _invalid()
            hist = {
                "version": version,
                "kind": kind,
                "text": text,
                "run": run_by_id[run]["id"],
                "key": key,
            }
        else:
            if run is not None or key is not None:
                _invalid()
            hist = {"version": version, "kind": kind, "text": text, "run": None, "key": None}
        hyp_by_id[hid]["history"].append(hist)

    reviews = []
    has_table = (
        cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_reviews'"
        ).fetchone()
        is not None
    )
    if has_table:
        v_idx = 0
        for r in records(
            "SELECT project_id, hypothesis_id, version, answer FROM research_reviews "
            "WHERE project_id=? AND state='done' ORDER BY seq ASC",
            (pid,),
        ):
            r_pid, hid, version, answer = r
            if r_pid != pid or hid not in hyp_by_id:
                _invalid()
            _check_hex32(hid)
            _check_int(version, minimum=1)
            if version > hyp_by_id[hid]["version"]:
                _invalid()
            v_idx += 1
            _check_free_text(answer)
            if not answer.strip():
                _invalid()
            current = hyp_by_id[hid]["version"]
            reviews.append(
                {
                    "id": f"V{v_idx}",
                    "hypothesis": hyp_by_id[hid]["id"],
                    "version": version,
                    "current_version": current,
                    "stale": version != current,
                    "kind": "model_opinion",
                    "state": "done",
                    "opinion": answer,
                }
            )
    aliases = {key: obj["id"] for index in (source_by_id, run_by_id, hyp_by_id) for key, obj in index.items()}
    for group, field in ((sources, "label"), (hypotheses, "claim"), (reviews, "opinion")):
        for obj in group:
            obj[field] = public_text(obj[field], aliases)
    for hypothesis in hypotheses:
        for entry in hypothesis["history"]:
            entry["text"] = public_text(entry["text"], aliases)
    return {
        "schema_version": 1,
        "format": fmt,
        "project": {"title": public_text(title, aliases), "question": public_text(question, aliases)},
        "sources": sources,
        "runs": runs,
        "hypotheses": hypotheses,
        "reviews": reviews,
        "note": _NOTE,
    }


def _fence(text):
    longest = 0
    for m in re.finditer(r"`+", text):
        longest = max(longest, len(m.group(0)))
    return "`" * max(3, longest + 1)


def _code_block(text):
    fence = _fence(text)
    return f"{fence}\n{text}\n{fence}"


def _render_markdown(rep):
    lines = []
    lines.append("# Research Journal Export")
    lines.append("")
    lines.append(f"Schema version: {rep['schema_version']}")
    lines.append("")
    lines.append("## Project")
    lines.append("")
    lines.append("Title:")
    lines.append(_code_block(rep["project"]["title"]))
    lines.append("")
    lines.append("Question:")
    lines.append(_code_block(rep["project"]["question"]))
    lines.append("")
    lines.append("## Sources")
    lines.append("")
    if not rep["sources"]:
        lines.append("No sources.")
    for s in rep["sources"]:
        lines.append(f"### Source [{s['id']}](#source-{s['id'].lower()})")
        lines.append("")
        lines.append(f"- Identifier: {s['id']}")
        lines.append(f"- Version: {s['version']}")
        lines.append(f"- SHA-256: {s['sha256']}")
        lines.append("")
        lines.append("Label:")
        lines.append(_code_block(s["label"]))
        lines.append("")
    lines.append("## Comparison Runs")
    lines.append("")
    if not rep["runs"]:
        lines.append("No comparison runs.")
    for run in rep["runs"]:
        lines.append(f"### Run [{run['id']}](#run-{run['id'].lower()})")
        lines.append("")
        lines.append(f"- Identifier: {run['id']}")
        lines.append(f"- A: [{run['a']}](#source-{run['a'].lower()})")
        lines.append(f"- B: [{run['b']}](#source-{run['b'].lower()})")
        lines.append("")
        if not run["rows"]:
            lines.append("No rows.")
        for row in run["rows"]:
            lines.append(f"- Key {row['key']}: A lines {row['a']!r}; B lines {row['b']!r}")
        lines.append("")
    lines.append("## Hypotheses")
    lines.append("")
    if not rep["hypotheses"]:
        lines.append("No hypotheses.")
    for h in rep["hypotheses"]:
        lines.append(f"### Hypothesis [{h['id']}](#hypothesis-{h['id'].lower()})")
        lines.append("")
        lines.append(f"- Identifier: {h['id']}")
        lines.append(f"- Status: {h['status']}")
        lines.append(f"- Version: {h['version']}")
        lines.append("")
        lines.append("Claim:")
        lines.append(_code_block(h["claim"]))
        lines.append("")
        if not h["history"]:
            lines.append("No history entries.")
        for e in h["history"]:
            lines.append(f"#### Version {e['version']} - {e['kind']}")
            lines.append("")
            if e["run"] is not None:
                lines.append(f"- Run: [{e['run']}](#run-{e['run'].lower()})")
                lines.append(f"- Key: {e['key']}")
                lines.append("")
            lines.append("Text:")
            lines.append(_code_block(e["text"]))
            lines.append("")
    lines.append("## Model Reviews")
    lines.append("")
    lines.append("Model reviews are model opinions only; they are not decisions or findings.")
    lines.append("")
    if not rep["reviews"]:
        lines.append("No completed model reviews.")
    for v in rep["reviews"]:
        stale = " (stale: hypothesis has since changed)" if v["stale"] else ""
        lines.append(
            f"### Review {v['id']} for [{v['hypothesis']}](#hypothesis-{v['hypothesis'].lower()}){stale}"
        )
        lines.append("")
        lines.append(f"- Identifier: {v['id']}")
        lines.append(f"- Hypothesis: [{v['hypothesis']}](#hypothesis-{v['hypothesis'].lower()})")
        lines.append(f"- Hypothesis version reviewed: {v['version']}")
        lines.append(f"- Current hypothesis version: {v['current_version']}")
        lines.append(f"- Stale: {'yes' if v['stale'] else 'no'}")
        lines.append("- Kind: model opinion")
        lines.append("")
        lines.append("Opinion:")
        lines.append(_code_block(v["opinion"]))
        lines.append("")
    lines.append("## Note")
    lines.append("")
    lines.append(_code_block(rep["note"]))
    lines.append("")
    return "\n".join(lines)


def export_project(store, data):
    pid, fmt = _validate_request(data)
    rep = _snapshot(store, pid, fmt)
    if fmt == "json":
        try:
            content = json.dumps(rep, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        except Exception:
            _invalid()
    else:
        content = _render_markdown(rep)
    try:
        encoded = content.encode("utf-8")
    except Exception:
        _invalid()
    if len(encoded) > _MAX_BYTES:
        raise ValueError("export too large")
    if not content.endswith("\n"):
        content += "\n"
    return {
        "content": content,
        "counts": {
            "sources": len(rep["sources"]),
            "runs": len(rep["runs"]),
            "hypotheses": len(rep["hypotheses"]),
            "reviews": len(rep["reviews"]),
        },
    }
