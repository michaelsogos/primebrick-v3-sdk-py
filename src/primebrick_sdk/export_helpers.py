"""export_helpers — deterministic python port of the export formatting helpers.

The implementations are conformance-driven for the fabric-measured locales
(en-GB/it-IT). They are not a claim of general ICU parity: the contract
surface fixes the observable formats and this module reproduces those formats
exactly.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from zoneinfo import ZoneInfo


def parse_date_value(value: datetime | str) -> datetime:
    """Parse the wire date forms accepted by the measured contract into an
    aware UTC datetime when possible. ISO Z is the fixture-native form."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        # JavaScript Date.parse treats date-time strings without an offset as
        # local time. datetime.timestamp() applies the host-local rules,
        # including DST, which is the same host behavior being measured.
        return datetime.fromtimestamp(dt.timestamp(), timezone.utc)
    return dt.astimezone(timezone.utc)


def apply_timezone(date_value: datetime | str, timezone_name: str | None, default_timezone: str) -> datetime:
    """Port the reference's applyTimezone — wall-clock anchoring, process-tz independent.

    The reference extracts the wall-clock components in the target IANA zone
    and re-anchors them as UTC components (xlsx-tz lane 2026-12-16 — the older
    lossy locale-string reparse chain was fixed upstream). Spreadsheet serials
    preserve exactly those components, so the NAIVE datetime returned here is
    the target-zone wall clock itself.
    """
    tz = ZoneInfo(timezone_name or default_timezone)
    instant = parse_date_value(date_value)
    return instant.astimezone(tz).replace(tzinfo=None, microsecond=0)


def _pad2(n: int) -> str:
    return f"{n:02d}"


def format_html_date(
    date_value: datetime | str | None,
    locale: str,
    timezone_name: str | None,
    default_timezone: str,
    include_time: bool = False,
) -> str:
    if date_value is None or date_value == "":
        return ""
    tz = ZoneInfo(timezone_name or default_timezone)
    local = parse_date_value(date_value).astimezone(tz)
    date = f"{_pad2(local.day)}/{_pad2(local.month)}/{local.year:04d}"
    if not include_time:
        return date
    return f"{date}, {_pad2(local.hour)}:{_pad2(local.minute)}:{_pad2(local.second)}"


def _fixed_decimal_text(value: float | int, precision: int) -> str:
    quantum = Decimal(1).scaleb(-precision)
    dec = Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP)
    return f"{dec:.{precision}f}"


def format_html_number(value: float | int | None, locale: str, precision: int = 2) -> str:
    if value is None:
        return ""
    text = _fixed_decimal_text(value, precision)
    negative = text.startswith("-")
    if negative:
        text = text[1:]
    whole, dot, frac = text.partition(".")
    # ICU minimumGroupingDigits: it-IT does not group four-digit numbers;
    # en-GB groups from 1,000 upward. Measured explicitly against the runtime.
    grouping = len(whole.lstrip("0")) >= 4 if locale == "en-GB" else len(whole.lstrip("0")) >= 5
    if grouping:
        sep = "," if locale == "en-GB" else "."
        rev = whole[::-1]
        whole = sep.join(rev[i:i + 3] for i in range(0, len(rev), 3))[::-1]
    decimal_sep = "." if locale == "en-GB" else ","
    return ("-" if negative else "") + whole + (decimal_sep + frac if dot else "")


def get_excel_date_pattern(locale: str) -> str:
    return "dd/mm/yyyy"


def get_excel_datetime_pattern(locale: str) -> str:
    return "dd/mm/yyyy hh:mm:ss"


def get_excel_number_pattern(precision: int) -> str:
    return "#,##0" if precision == 0 else "#,##0." + ("0" * precision)


def js_number_to_string(value: int | float) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if value == int(value):
        return str(int(value))
    return format(value, ".15g")


def convert_to_csv_row(values: list[Any]) -> str:
    """Exact RFC4180-like row conversion of the reference: quote only when
    quote/comma/CR/LF is present; double embedded quotes; LF terminator."""
    out = []
    for value in values:
        if value is None:
            out.append("")
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            text = js_number_to_string(value)
        elif isinstance(value, datetime):
            # The measured csv vectors never carry datetimes (the localized JS
            # Date.toString form is host-copy, not portable contract). Keep a
            # deterministic representation rather than pretending ICU parity.
            text = value.isoformat(sep=" ")
        else:
            text = str(value)
        if any(ch in text for ch in ('"', ",", "\n", "\r")):
            text = '"' + text.replace('"', '""') + '"'
        out.append(text)
    return ",".join(out) + "\n"


def canonical_js_number(value: Any) -> str:
    """ECMAScript Number::toString shortest round-trip — the canonical csv
    number form, byte-mirror of the reference. Python repr() yields the same
    shortest digit sequence; this reformats it by the ECMA decimal/exponent
    rules (decimal notation inside the spec range, exponential outside,
    unpadded lowercase exponent). Verified digit-exact against node on the
    boundary family (0.1+0.2, 1e-6/1e21 edges, 5e-7, integral floats)."""
    if isinstance(value, int):
        return str(value)
    v = float(value)
    if v != v:
        return "NaN"
    if v == 0:
        return "0"
    sign = "-" if v < 0 else ""
    r = repr(abs(v))
    if "e" in r or "E" in r:
        mantissa, exp_s = r.lower().split("e")
        exp10 = int(exp_s)
    else:
        mantissa, exp10 = r, 0
    if "." in mantissa:
        intpart, fracpart = mantissa.split(".")
    else:
        intpart, fracpart = mantissa, ""
    raw = intpart + fracpart
    point_pos = len(intpart) + exp10
    digits = (raw.lstrip("0") or "0").rstrip("0") or "0"
    if digits == "0":
        return "0"
    lead_zeros = len(raw) - len(raw.lstrip("0"))
    n = point_pos - lead_zeros
    k = len(digits)
    if k <= n <= 21:
        return sign + digits + "0" * (n - k)
    if 0 < n <= 21:
        return sign + digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return sign + "0." + "0" * (-n) + digits
    mant = digits[0] + ("." + digits[1:] if k > 1 else "")
    e = n - 1
    return sign + mant + "e" + ("+" if e >= 0 else "-") + str(abs(e))

def canonical_iso_utc(value: Any) -> str | None:
    """Canonical ISO-UTC instant form — byte-mirror of the reference TS
    `canonicalIsoUtc` (csv-serializer.ts): exactly 3 millis digits, Z suffix.
    Naive date-time inputs are read as UTC — the platform's storage zone is
    UTC by construction; unlike JS (process-local) and unlike the xlsx/html
    path, the csv serializer never interprets wall clock. Returns None for
    unparseable values — the caller decides the verbatim passthrough."""
    dt: datetime
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        trimmed = value.strip()
        try:
            dt = datetime.fromisoformat(trimmed)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    # exactly 3 millis digits, truncation — the JS Date millisecond precision
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def serialize_csv_value(value: Any, field_type: str | None = None) -> str:
    """Canonical csv type serialization — byte-mirror of the reference TS
    `serializeCsvValue`. csv is a DATA surface (user-ratified design
    2026-12-17): machine-canonical forms, never locale-shaped, never
    zone-converted. Strings pass verbatim ALWAYS — including formula-leading
    values: no injection mangling, the bytes are the data."""
    if value is None:
        return ""
    if field_type in ("date", "datetime"):
        canonical = canonical_iso_utc(value)
        if canonical is not None:
            return canonical
        return str(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return canonical_js_number(value)
    if isinstance(value, datetime):
        canonical = canonical_iso_utc(value)
        return canonical if canonical is not None else str(value)
    return str(value)
