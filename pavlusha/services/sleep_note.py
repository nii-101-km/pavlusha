"""Private pure validation and formatting of proposed durable sleep notes.

No storage, SQL, external files, model calls or integration.  The host
supplies trusted ``candidates`` (``recent_hypotheses`` rows keyed H1..H3)
and the visible ``entries`` of one batch; the model-supplied ``raw`` dict
is never trusted for ids, versions or scope.  All failures raise a
generic ``ValueError`` whose message contains no input data.

Structural checks cannot prove truth: a well-formed note may still be
false, and a quote substring proves only that the quoted text occurred
in one visible user entry of this batch.
"""
from dataclasses import dataclass
import unicodedata

__all__ = ["SleepNote", "format_sleep_note"]

_MAX_TITLE = 256
_MAX_CONTENT = 4000
_MAX_FIELD = 4000
_MAX_ID = 256
_MAX_VERSION = 2**31 - 1
_MIN_QUOTE_LEN = 8
_MIN_QUOTE_ALNUM = 4

_KINDS = {
    "Fact": "en",
    "Факт": "ru",
    "Hypothesis": "en",
    "Предположение": "ru",
}
_PREFIXES = ("[Fact]", "[Факт]", "[Hypothesis]", "[Предположение]")
_REQUIRED = frozenset({"kind", "title", "content", "basis"})
_OPTIONAL = frozenset({"checks", "counterevidence", "refutes", "evidence_quote"})
_CANDIDATE_KEYS = frozenset({"id", "version", "title", "content"})
_ENTRY_KEYS = frozenset({"turn_id", "role", "text", "offset"})
_ROLES = frozenset({"user", "assistant"})


def _fail():
    raise ValueError("Invalid sleep note") from None


def _is_plain_int(value):
    return type(value) is int


def _check_utf8(text):
    try:
        text.encode("utf-8")
    except UnicodeError:
        _fail()


def _has_unsafe_control(text, *, single_line=False):
    for ch in text:
        if not single_line and ch in "\n\t":
            continue
        if single_line:
            if not ch.isprintable():
                return True
        elif ch not in "\n\t" and (ord(ch) < 32 or ord(ch) == 127):
            return True
        if unicodedata.category(ch) in ("Cc", "Cf", "Cs"):
            return True
    return False


def _validate_text(value, *, max_len, single_line=False, allow_empty=False):
    if type(value) is not str or len(value) > max_len:
        _fail()
    _check_utf8(value)
    if _has_unsafe_control(value, single_line=single_line):
        _fail()
    if not allow_empty and not value.strip():
        _fail()
    return value


def _validate_id(value):
    _validate_text(value, max_len=_MAX_ID, single_line=True)
    return value


def _validate_version(value):
    if not _is_plain_int(value) or not 1 <= value <= _MAX_VERSION:
        _fail()
    return value


def _validate_source_text(text, limit):
    # Source text is never copied wholesale into a note. Keep CRLF and
    # emoji joiners intact so exact quote matching uses the original text.
    if type(text) is not str or not text or len(text) > limit:
        _fail()
    _check_utf8(text)
    if any((ord(c) < 32 and c not in "\t\r\n") or 127 <= ord(c) <= 159 for c in text):
        _fail()


def _validate_candidates(candidates):
    if type(candidates) is not dict:
        _fail()
    for key, row in candidates.items():
        if type(key) is not str or key not in ("H1", "H2", "H3"):
            _fail()
        if type(row) is not dict or set(row) != _CANDIDATE_KEYS:
            _fail()
        _validate_id(row["id"])
        _validate_version(row["version"])
        _validate_text(row["title"], max_len=_MAX_TITLE, single_line=True)
        if not row["title"].startswith(("[Hypothesis] ", "[Предположение] ")):
            _fail()
        if not row["title"].split("] ", 1)[-1].strip():
            _fail()
        _validate_source_text(row["content"], _MAX_CONTENT)
        if not row["content"].strip():
            _fail()
    return candidates


def _entry_fields(entry):
    if type(entry) is dict:
        if set(entry) != _ENTRY_KEYS:
            _fail()
        return entry["turn_id"], entry["role"], entry["text"], entry["offset"]
    try:
        return entry.turn_id, entry.role, entry.text, entry.offset
    except Exception:
        _fail()


def _validate_entries(entries):
    if type(entries) not in (tuple, list) or not entries:
        _fail()
    validated = []
    for entry in entries:
        turn_id, role, text, offset = _entry_fields(entry)
        if not _is_plain_int(turn_id) or turn_id < 1:
            _fail()
        if type(role) is not str or role not in _ROLES:
            _fail()
        _validate_source_text(text, _MAX_CONTENT * 8)
        if not _is_plain_int(offset) or offset < 0:
            _fail()
        validated.append((turn_id, role, text, offset))
    return validated


def _validate_quote(quote):
    _validate_text(quote, max_len=_MAX_CONTENT)
    alnum = [ch for ch in quote if ch.isalnum()]
    if len(quote.strip()) < _MIN_QUOTE_LEN or len(alnum) < _MIN_QUOTE_ALNUM or len(set(alnum)) < 2:
        _fail()
    return quote


@dataclass(frozen=True)
class SleepNote:
    """Immutable formatted note. ``refutes`` is ``()`` or ``(id, version)``."""
    title: str
    content: str
    refutes: tuple = ()

    def __post_init__(self):
        # Defensive: keep refutes immutable even if constructed directly.
        if type(self.refutes) is not tuple:
            object.__setattr__(self, "refutes", tuple(self.refutes))


def format_sleep_note(raw, *, candidates, entries, partial):
    """Validate ``raw`` and return a frozen :class:`SleepNote`.

    ``candidates`` is a trusted host dict ``H1``..``H3`` -> recent_hypotheses
    rows; ``entries`` are visible batch entries (objects or dicts with
    ``turn_id``/``role``/``text``/``offset``); ``partial`` is a plain bool
    saying whether the page is partial.  Raises generic ``ValueError``.
    """
    if type(partial) is not bool:
        _fail()
    candidates = _validate_candidates(candidates)
    validated_entries = _validate_entries(entries)
    if type(raw) is not dict or not _REQUIRED <= set(raw) <= (_REQUIRED | _OPTIONAL):
        _fail()
    kind = raw["kind"]
    if type(kind) is not str or kind not in _KINDS:
        _fail()
    lang = _KINDS[kind]
    is_hypothesis = kind in ("Hypothesis", "Предположение")
    subject = _validate_text(raw["title"], max_len=_MAX_TITLE, single_line=True).strip()
    if subject.startswith(_PREFIXES) or not any(c.isalnum() for c in subject):
        _fail()
    title = f"[{kind}] {subject}"
    if len(title) > _MAX_TITLE:
        _fail()
    content = _validate_text(raw["content"], max_len=_MAX_FIELD)
    basis = _validate_text(raw["basis"], max_len=_MAX_FIELD)
    checks = None
    if "checks" in raw:
        checks = _validate_text(raw["checks"], max_len=_MAX_FIELD)
    counterevidence = None
    if "counterevidence" in raw:
        counterevidence = _validate_text(raw["counterevidence"], max_len=_MAX_FIELD)
    if is_hypothesis and checks is None:
        _fail()
    refutes_key = None
    if "refutes" in raw:
        refutes_value = raw["refutes"]
        if type(refutes_value) is not str:
            _fail()
        if refutes_value != "none":
            refutes_key = refutes_value
    if refutes_key is not None:
        if is_hypothesis or checks is None or partial or not any(c.isalnum() for c in checks):
            _fail()
        if refutes_key not in candidates:
            _fail()
        if "evidence_quote" not in raw:
            _fail()
        quote = _validate_quote(raw["evidence_quote"])
        # Exact substring of one single, complete, visible USER entry.
        # offset != 0 marks a partial/resumed slice; other roles include
        # assistant and tool output.  Never join entries.
        if not any(role == "user" and offset == 0 and quote in text
                   for _tid, role, text, offset in validated_entries):
            _fail()
    elif "evidence_quote" in raw:
        _fail()
    if lang == "en":
        sections = [f"Content: {content}", f"Basis: {basis}"]
        if checks is not None:
            sections.append(f"Checks: {checks}")
        if counterevidence is not None:
            sections.append(f"Contrary evidence: {counterevidence}")
        if refutes_key is not None:
            sections.append(f"Correction: {candidates[refutes_key]['title']}\nEvidence quote: {quote}")
    else:
        sections = [f"Содержание: {content}", f"Основание: {basis}"]
        if checks is not None:
            sections.append(f"Проверки: {checks}")
        if counterevidence is not None:
            sections.append(f"Контрпримеры: {counterevidence}")
        if refutes_key is not None:
            sections.append(f"Исправление: {candidates[refutes_key]['title']}\nЦитата: {quote}")
    body = "\n\n".join(sections)
    if len(body) > _MAX_CONTENT:
        _fail()
    refutes = ()
    if refutes_key is not None:
        row = candidates[refutes_key]
        refutes = (row["id"], row["version"])
    return SleepNote(title=title, content=body, refutes=refutes)
