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


# ---------------------------------------------------------------------------
# locale formatting tables — probe-derived from the node Intl/ICU reference,
# conformance-enforced byte-exactly. Adding a locale = measuring the reference
# and adding rows here; the harness adjudicates every byte.
# ---------------------------------------------------------------------------

# group/decimal separators per locale. Fallback en-GB — the platform default.
_LOCALE_SEPARATORS = {
    "en-GB": (",", "."),
    "it-IT": (".", ","),
}

# currency DISPLAY string per (locale, code) — CLDR carries a symbol only
# where the locale data defines one, otherwise the fallback is the ISO code
# itself (the CLDR fallback rule, mirrored honestly).
_CURRENCY_DISPLAY = {
    ("it-IT", "EUR"): "\u20ac",
    ("en-GB", "EUR"): "\u20ac",
    ("en-GB", "USD"): "US$",
    ("en-GB", "JPY"): "JP\u00a5",
}

# currency placement per locale — probe-measured:
# it-IT: number + U+00A0 + display-after; en-GB: display-before, no space.
_CURRENCY_AFTER = {"it-IT": True, "en-GB": False}

# ISO 4217 minor units — the fiscal decimal width is a fact of the currency.
# Table of exercised currencies; fallback 2 mirrors the platform FE helper.
_MINOR_UNITS = {"EUR": 2, "USD": 2, "JPY": 0, "KWD": 3}


def _separators(locale: str) -> tuple[str, str]:
    return _LOCALE_SEPARATORS.get(locale, _LOCALE_SEPARATORS["en-GB"])


def display_decimal_cap(scale: int | None) -> int:
    """Byte-mirror of the reference displayDecimalCap — ratified F5: never
    fewer than 5 decimal digits available, extended by the physical pg scale."""
    return max(5, scale or 0)


def currency_minor_units(code: str) -> int:
    return _MINOR_UNITS.get(code, 2)


def currency_decimal_width(code: str, scale: int | None) -> int:
    """Ratified F5 Q2: max(fiscal minor units, physical scale)."""
    return max(currency_minor_units(code), scale or 0)


def _round_cap_text(value: float | int, cap: int) -> str:
    """Decimal text rounded at cap but NEVER zero-padded — quality preserved,
    noise never (ratified F5 Q1 no-padding)."""
    quantum = Decimal(1).scaleb(-cap)
    dec = Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP)
    text = f"{dec:.{cap}f}" if cap > 0 else f"{dec:.0f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _group_whole(whole: str, sep: str) -> str:
    # Ratified GROUP: grouping-always — every integer part of 4+ digits
    # groups, every locale. Uniform by construction; xlsx groups always
    # by format. (CLDR minimumGroupingDigits deliberately overridden.)
    if len(whole) < 4:
        return whole
    rev = whole[::-1]
    return sep.join(rev[i:i + 3] for i in range(0, len(rev), 3))[::-1]


def format_html_number(value: float | int | None, locale: str, precision: int = 5) -> str:
    """`precision` is the display CAP (display_decimal_cap at call site) —
    up to cap decimals, zero padding. Byte-mirror of the ratified reference."""
    if value is None:
        return ""
    text = _round_cap_text(value, precision)
    negative = text.startswith("-")
    if negative:
        text = text[1:]
    whole, dot, frac = text.partition(".")
    group_sep, decimal_sep = _separators(locale)
    whole = _group_whole(whole, group_sep)
    return ("-" if negative else "") + whole + (decimal_sep + frac if dot else "")


def format_html_currency(value: float | int | None, locale: str, currency_code: str, precision: int = 2) -> str:
    """Money is the ONLY padded surface — fiscal fixed width (ratified F5).
    `precision` is currency_decimal_width(code, scale) resolved per-row."""
    if value is None:
        return ""
    text = _fixed_decimal_text(value, precision)
    negative = text.startswith("-")
    if negative:
        text = text[1:]
    whole, dot, frac = text.partition(".")
    group_sep, decimal_sep = _separators(locale)
    whole = _group_whole(whole, group_sep)
    number = ("-" if negative else "") + whole + (decimal_sep + frac if dot else "")
    display = _CURRENCY_DISPLAY.get((locale, currency_code), currency_code)
    if _CURRENCY_AFTER.get(locale, False):
        return number + "\u00a0" + display
    return display + number


def format_html_percentage(value: float | int | None, locale: str, precision: int = 5) -> str:
    """Canonical fraction x 100 — percent is a display transform of the
    fraction. No-padding cap semantics like plain numbers."""
    if value is None:
        return ""
    text = _round_cap_text(value * 100, precision)
    negative = text.startswith("-")
    if negative:
        text = text[1:]
    whole, dot, frac = text.partition(".")
    group_sep, decimal_sep = _separators(locale)
    whole = _group_whole(whole, group_sep)
    return ("-" if negative else "") + whole + (decimal_sep + frac if dot else "") + "%"


def get_excel_date_pattern(locale: str) -> str:
    return "dd/mm/yyyy"


def get_excel_datetime_pattern(locale: str) -> str:
    return "dd/mm/yyyy hh:mm:ss"


def get_excel_number_pattern(cap: int) -> str:
    # `#` digits are OPTIONAL in numFmt — no-padding quality standard (F5).
    return "#,##0" if cap == 0 else "#,##0." + ("#" * cap)


def get_excel_currency_pattern(locale: str, currency_code: str, precision: int) -> str:
    """Money padded at the fiscal width — the ONLY padded numFmt surface.
    Placement/display mirror the html probe facts."""
    display = _CURRENCY_DISPLAY.get((locale, currency_code), currency_code)
    number = "#,##0" if precision == 0 else "#,##0." + ("0" * precision)
    if _CURRENCY_AFTER.get(locale, False):
        return number + '"' + display + '"'
    return '"' + display + '"' + number


def get_excel_percentage_pattern(cap: int) -> str:
    decimals = "." + ("#" * cap) if cap > 0 else ""
    return "0" + decimals + "%"


def parse_civil_date(value):
    """Byte-mirror of the reference parseCivilDate: face-value midnight-UTC,
    never zone-shifted — a civil date is not an instant."""
    # NAIVE midnight like the reference wall-anchor chain: the xlsx serial
    # carries exactly the face-value components; openpyxl rejects tz-aware.
    if isinstance(value, datetime):
        return datetime(value.year, value.month, value.day)
    return datetime.strptime(str(value)[:10], "%Y-%m-%d")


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


def serialize_csv_value(
    value: Any,
    field_type: str | None = None,
    *,
    pattern: str | None = None,
    locale: str = "en-GB",
    record: dict[str, Any] | None = None,
    timezone_field: str | None = None,
    currency_field: str | None = None,
    default_timezone: str = "UTC",
) -> str:
    """Canonical csv type serialization — byte-mirror of the reference TS
    `serializeCsvValue`. csv is a DATA surface (user-ratified design
    2026-12-17): machine-canonical forms, never locale-shaped, never
    zone-converted. Strings pass verbatim ALWAYS — including formula-leading
    values: no injection mangling, the bytes are the data.

    Dev pattern override (Fase 3a): when present the datetime-family value
    renders through the LDML pattern in the request culture, never the
    canonical machine form — conversion ONLY where the pattern declares it
    (F6). Unparseable input keeps the canonical doctrine: verbatim
    passthrough, never hidden corruption."""
    if value is None:
        return ""
    if (
        pattern
        and field_type in ("number", "currency", "percentage")
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
    ):
        # Dev numeric pattern wins (Fase 3b): culture resolution is F8 — naked
        # renders culture-INVARIANT on this data surface, the suffix pins
        # explicitly; ¤ resolves per-row from the row's own currency data.
        # Byte-mirror of the reference.
        from .export_numeric import cached_parse_numeric, render_numeric_value, resolve_numeric_culture_key

        parsed_num = cached_parse_numeric(pattern, "")
        return render_numeric_value(parsed_num, value, {
            "cultureKey": resolve_numeric_culture_key(parsed_num, "csv", locale),
            "currencyCode": (record or {}).get(currency_field) if currency_field else None,
        })
    if pattern and field_type in ("date", "datetime"):
        from .export_ldml import cached_parse_ldml, format_pattern_value

        parsed = cached_parse_ldml(pattern, timezone_field or "")
        rendered = format_pattern_value(value, parsed, locale, record or {}, timezone_field, default_timezone)
        return rendered if rendered is not None else str(value)
    if pattern and field_type == "dateonly":
        from .export_ldml import cached_parse_ldml, format_pattern_civil_value

        parsed = cached_parse_ldml(pattern, "")
        rendered = format_pattern_civil_value(value, parsed, locale)
        return rendered if rendered is not None else str(value)
    if field_type in ("date", "datetime"):
        canonical = canonical_iso_utc(value)
        if canonical is not None:
            return canonical
        return str(value)
    if field_type == "dateonly":
        # Civil calendar date — YYYY-MM-DD verbatim, never an instant
        # (ratified F2-a). A hydrated datetime strips to its calendar day.
        if isinstance(value, datetime):
            canonical = canonical_iso_utc(value)
            return canonical[:10] if canonical else str(value)
        return str(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return canonical_js_number(value)
    if isinstance(value, datetime):
        canonical = canonical_iso_utc(value)
        return canonical if canonical is not None else str(value)
    return str(value)
