"""export_ldml — python byte-mirror of the reference dev pattern-override
engine (sdk src/export/ldml.ts — Fase 3a, ratified F6/F7 2026-12-18, workspace
plan feature-export-formatting-engine).

The dev declares per-column patterns (``formats.fields.<col>.pattern``) and
the pattern is the dev's voice — transversal across csv/xlsx/html, driven by
the column's meta-derived type:

  - datetime columns: full token set, instant semantics. Zone conversion
    happens ONLY where declared (F6 — "nessuna scelta arbitraria e giusta
    tranne il default UTC"):
      ``dd/MM/yyyy HH:mm``               → UTC components, always
      ``dd/MM/yyyy HH:mm:{Europe/Rome}`` → declared IANA conversion
      ``dd/MM/yyyy HH:mm:{+02:00}``      → declared fixed-offset conversion
      ``dd/MM/yyyy HH:mm:{iana}``        → per-row conversion from the
                                           meta-derived timezoneField sibling
  - dateonly columns: civil calendar dates — year/month/day tokens on the
    face value; time tokens are a construction error (a civil date has no
    hours — never a fake midnight); a zone suffix is meaningless and
    rejected the same way.

Token subset (closed — anything else is a loud construction error):
  yyyy yy · MMMM MMM MM · dd · HH mm ss · literals (punctuation verbatim,
  LDML '...' quoting, stray letters rejected as typo-guard)

Byte parity with the TypeScript reference is the conformance contract —
every error message below is byte-identical to the reference, the month
name tables are probe-derived from the node Intl/ICU reference and the
harness adjudicates every byte.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .rpc_router import Error

# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------

# longest-first ordering makes the scan greedy-unambiguous — mirror of the
# reference TOKEN_TABLE.
_TOKEN_TABLE: list[tuple[str, str]] = [
    ("yyyy", "year4"),
    ("yy", "year2"),
    ("MMMM", "month-long"),
    ("MMM", "month-short"),
    ("MM", "month2"),
    ("dd", "day2"),
    ("HH", "hour2"),
    ("mm", "minute2"),
    ("ss", "second2"),
]

_TIME_KINDS = {"hour2", "minute2", "second2"}


def _assert_valid_iana(name: str) -> None:
    """Validate an IANA zone name through the same zoneinfo machinery that
    will perform the conversion — invalid names fail at construction, never
    mid-stream."""
    try:
        ZoneInfo(name)
    except Exception:
        raise Error(f'invalid IANA timezone "{name}" in export pattern zone suffix') from None


def _split_zone_suffix(pattern: str) -> tuple[str, str | None]:
    """Split the trailing ``:{...}`` zone suffix off the raw pattern, honoring
    LDML quoting — a brace inside '...' literals is content, never syntax."""
    in_quote = False
    suffix_start = -1
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "'":
            # LDML escape: '' is a literal quote — skip both
            if i + 1 < len(pattern) and pattern[i + 1] == "'":
                i += 2
                continue
            in_quote = not in_quote
            i += 1
            continue
        if not in_quote and ch == "{" and i - 1 >= 0 and pattern[i - 1] == ":" and suffix_start == -1:
            # candidate only if it closes at the very end
            if pattern.endswith("}"):
                suffix_start = i - 1
        i += 1
    if suffix_start == -1:
        return pattern, None
    inner = pattern[suffix_start + 2 : -1]
    return pattern[:suffix_start], inner


def _parse_zone_spec(suffix: str | None) -> dict[str, Any]:
    if suffix is None:
        return {"kind": "utc"}
    if suffix == "iana":
        return {"kind": "record-iana"}
    offset = re.fullmatch(r"([+-])(\d{2}):(\d{2})", suffix)
    if offset:
        sign = -1 if offset.group(1) == "-" else 1
        minutes = sign * (int(offset.group(2)) * 60 + int(offset.group(3)))
        return {"kind": "offset", "minutes": minutes}
    _assert_valid_iana(suffix)
    return {"kind": "iana", "name": suffix}


def parse_ldml_pattern(pattern: str, column_key: str) -> dict[str, Any]:
    """Parse + validate the dev pattern. Every malformation is a loud
    construction error naming the column — never a silent degradation.
    Messages are byte-identical to the reference (conformance surface)."""
    if not isinstance(pattern, str) or len(pattern) == 0:
        raise Error(f'export pattern for column "{column_key}" must be a non-empty string')
    body, suffix = _split_zone_suffix(pattern)
    zone = _parse_zone_spec(suffix)

    tokens: list[dict[str, Any]] = []
    i = 0
    literal = ""

    def flush_literal() -> None:
        nonlocal literal
        if len(literal) > 0:
            tokens.append({"kind": "literal", "text": literal})
            literal = ""

    while i < len(body):
        ch = body[i]
        if ch == "'":
            if i + 1 < len(body) and body[i + 1] == "'":
                literal += "'"
                i += 2
                continue
            # ICU quoting semantics: inside a quoted section a doubled '' is a
            # literal apostrophe, NOT the close — the quote closes only at a
            # single undoubled '. A naive find-close would eat the escape and
            # lose the apostrophe (measured divergence, fixed in both languages).
            j = i + 1
            segment_closed = False
            while j < len(body):
                if body[j] == "'":
                    if j + 1 < len(body) and body[j + 1] == "'":
                        literal += "'"
                        j += 2
                        continue
                    segment_closed = True
                    break
                literal += body[j]
                j += 1
            if not segment_closed:
                raise Error(
                    f'export pattern for column "{column_key}": unterminated quoted literal in "{pattern}"'
                )
            i = j + 1
            continue
        hit = next((tok for tok in _TOKEN_TABLE if body.startswith(tok[0], i)), None)
        if hit:
            flush_literal()
            tokens.append({"kind": hit[1]})
            i += len(hit[0])
            continue
        if re.match(r"[a-zA-Z]", ch):
            raise Error(
                f'export pattern for column "{column_key}": unknown token letter "{ch}" in "{pattern}" — '
                "the supported subset is yyyy yy MMMM MMM MM dd HH mm ss (letters never pass silently: typo-guard)"
            )
        literal += ch
        i += 1
    flush_literal()
    if all(t["kind"] == "literal" for t in tokens):
        raise Error(f'export pattern for column "{column_key}" carries no date tokens at all — "{pattern}"')
    return {"tokens": tokens, "zone": zone, "body": body}


# Memoized parse — patterns are immutable strings validated once upfront at
# export construction; the consumption layers hit this cache per cell and
# never re-tokenize. Keyed by the pattern string — collision-free by
# construction.
_parse_cache: dict[str, dict[str, Any]] = {}


def cached_parse_ldml(pattern: str, column_key: str) -> dict[str, Any]:
    hit = _parse_cache.get(pattern)
    if hit is None:
        hit = parse_ldml_pattern(pattern, column_key)
        _parse_cache[pattern] = hit
    return hit


def validate_ldml_for_column(
    parsed: dict[str, Any],
    export_type: str,
    timezone_field: str | None,
    column_key: str,
) -> None:
    """Validate the parsed pattern against the column's meta-derived export
    type. Returns nothing — raises the construction error. Byte-mirror of the
    reference ratified semantics: datetime-family only in Fase 3a; time
    tokens on dateonly are a loud error; zone suffix on dateonly is
    meaningless and rejected; ``{iana}`` requires the meta-derived
    timezoneField."""
    if export_type not in ("datetime", "date", "dateonly"):
        raise Error(
            f'export pattern for column "{column_key}": datetime-family pattern on type "{export_type}" — '
            "the pattern family must match the column type family (datetime patterns apply to datetime/date/dateonly)"
        )
    if export_type == "dateonly":
        time_token = next((t for t in parsed["tokens"] if t["kind"] in _TIME_KINDS), None)
        if time_token:
            raise Error(
                f'export pattern for column "{column_key}": time tokens on a dateonly civil-date column are a construction error — '
                "a calendar date has no hours and is never a fake midnight"
            )
        if parsed["zone"]["kind"] != "utc":
            raise Error(
                f'export pattern for column "{column_key}": a zone suffix on a dateonly civil-date column is meaningless — '
                "a calendar date belongs to no timezone"
            )
    if parsed["zone"]["kind"] == "record-iana" and not timezone_field:
        raise Error(
            f'export pattern for column "{column_key}": {{iana}} requires the meta-derived timezoneField — '
            "the column carries no datetime_iana_toggle sibling, so per-row conversion has no source (never silent)"
        )


# ---------------------------------------------------------------------------
# culture tables — probe-derived statics from the node Intl/ICU reference
# (the reference implementation derives them from Intl at runtime; python is
# stdlib-pure by doctrine so the measured bytes are codified as DATA).
# en-GB September is "Sept" (4 chars) — a measured CLDR fact, not a typo.
# Unknown locales fall back to en-GB — the platform default, same doctrine
# as the numeric separator tables in export_helpers.
# ---------------------------------------------------------------------------

_MONTH_NAMES: dict[str, dict[str, list[str]]] = {
    "en-GB": {
        "long": [
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December",
        ],
        "short": [
            "Jan", "Feb", "Mar", "Apr", "May", "Jun",
            "Jul", "Aug", "Sept", "Oct", "Nov", "Dec",
        ],
    },
    "it-IT": {
        "long": [
            "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
            "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre",
        ],
        "short": [
            "gen", "feb", "mar", "apr", "mag", "giu",
            "lug", "ago", "set", "ott", "nov", "dic",
        ],
    },
}


def month_names(locale: str) -> dict[str, list[str]]:
    return _MONTH_NAMES.get(locale, _MONTH_NAMES["en-GB"])


# ---------------------------------------------------------------------------
# zone resolution + component extraction
# ---------------------------------------------------------------------------


def _parse_instant(value: datetime | str) -> datetime | None:
    """Parse a temporal input to its instant — byte-mirror of the reference
    parseInstant: naive forms read as UTC, NEVER process-local (the canonical
    doctrine — the platform's storage zone is UTC by construction). Aware
    inputs convert to UTC; the result is always an aware UTC datetime."""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _components_of(dt: datetime) -> dict[str, int]:
    """UTC-or-naive wall components — the input datetime's own fields,
    exactly the reference componentsOf over the re-anchored instant."""
    return {
        "year": dt.year,
        "month": dt.month,
        "day": dt.day,
        "hour": dt.hour,
        "minute": dt.minute,
        "second": dt.second,
    }


def resolve_wall_components(
    value: datetime | str,
    parsed: dict[str, Any],
    record: dict[str, Any],
    timezone_field: str | None,
    default_timezone: str,
) -> dict[str, int] | None:
    """Resolve the wall-clock components the pattern renders. Zone resolution
    is ENTIRELY dev-declared (F6): naked pattern = UTC; declared suffixes
    convert; record-iana reads the row's own sibling (missing sibling value
    falls back to the request default zone — the same honest fallback the
    meta-derived toggle uses, culture-input never ambient guessing)."""
    instant = _parse_instant(value)
    if instant is None:
        return None
    zone = parsed["zone"]
    if zone["kind"] == "utc":
        return _components_of(instant)
    if zone["kind"] == "offset":
        return _components_of(instant + timedelta(minutes=zone["minutes"]))
    if zone["kind"] == "iana":
        return _components_of(instant.astimezone(ZoneInfo(zone["name"])))
    # record-iana — validated upfront that timezone_field exists
    row_tz = record.get(timezone_field) if timezone_field else None
    return _components_of(instant.astimezone(ZoneInfo(row_tz or default_timezone)))


def civil_components(value: datetime | str) -> dict[str, int] | None:
    """Civil-date components — face value, zone-free by construction."""
    text = value.isoformat() if isinstance(value, datetime) else str(value).strip()
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if not match:
        return None
    return {
        "year": int(match.group(1)),
        "month": int(match.group(2)),
        "day": int(match.group(3)),
        "hour": 0,
        "minute": 0,
        "second": 0,
    }


# ---------------------------------------------------------------------------
# rendering — csv/html byte-exact in the request culture
# ---------------------------------------------------------------------------


def render_ldml(tokens: list[dict[str, Any]], wall: dict[str, int], locale: str) -> str:
    names = month_names(locale)
    out = ""
    for t in tokens:
        kind = t["kind"]
        if kind == "year4":
            out += f"{wall['year']:04d}"
        elif kind == "year2":
            out += f"{wall['year'] % 100:02d}"
        elif kind == "month2":
            out += f"{wall['month']:02d}"
        elif kind == "month-short":
            out += names["short"][wall["month"] - 1]
        elif kind == "month-long":
            out += names["long"][wall["month"] - 1]
        elif kind == "day2":
            out += f"{wall['day']:02d}"
        elif kind == "hour2":
            out += f"{wall['hour']:02d}"
        elif kind == "minute2":
            out += f"{wall['minute']:02d}"
        elif kind == "second2":
            out += f"{wall['second']:02d}"
        elif kind == "literal":
            out += t.get("text") or ""
    return out


# ---------------------------------------------------------------------------
# xlsx conversion — LDML → Excel numFmt with culture pinning (F7 ratified,
# probe-proven on real Excel: `[$-<locale>]` renders textual months in the
# pinned culture for EVERY reader; hh without AM/PM is 24h; mm resolves
# month-vs-minute positionally).
# ---------------------------------------------------------------------------

_EXCEL_TOKEN_MAP = {
    "year4": "yyyy",
    "year2": "yy",
    "month2": "mm",
    "month-short": "mmm",
    "month-long": "mmmm",
    "day2": "dd",
    "hour2": "hh",
    "minute2": "mm",
    "second2": "ss",
}


def _excel_literal(text: str) -> str:
    """numFmt literals: date/time separators pass verbatim (probe-verified);
    anything letter-bearing is double-quoted the Excel way."""
    if re.fullmatch(r"[\s/.:\-]+", text):
        return text
    return '"' + text.replace('"', '""') + '"'


def ldml_to_excel_numfmt(parsed: dict[str, Any], locale: str) -> str:
    out = ""
    textual = False
    for t in parsed["tokens"]:
        if t["kind"] == "literal":
            out += _excel_literal(t.get("text") or "")
            continue
        if t["kind"] in ("month-short", "month-long"):
            textual = True
        out += _EXCEL_TOKEN_MAP[t["kind"]]
    return f"[$-{locale}]{out}" if textual else out


def format_pattern_value(
    value: datetime | str,
    parsed: dict[str, Any],
    locale: str,
    record: dict[str, Any],
    timezone_field: str | None,
    default_timezone: str,
) -> str | None:
    """One-call convenience for the consumption layers: format a
    datetime-family value through the dev pattern to its final byte form
    (csv/html)."""
    wall = resolve_wall_components(value, parsed, record, timezone_field, default_timezone)
    if wall is None:
        return None
    return render_ldml(parsed["tokens"], wall, locale)


def format_pattern_civil_value(
    value: datetime | str,
    parsed: dict[str, Any],
    locale: str,
) -> str | None:
    """Civil-date variant — face value, never any zone math."""
    wall = civil_components(value)
    if wall is None:
        return None
    return render_ldml(parsed["tokens"], wall, locale)
