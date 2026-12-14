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
    """Port the reference's lossy applyTimezone chain.

    The reference formats the instant in the target IANA timezone and then
    re-parses that wall-clock text as host-local time. The result here is a
    NAIVE datetime carrying the UTC components of that final JS Date — exactly
    the components spreadsheet serials preserve.
    """
    tz = ZoneInfo(timezone_name or default_timezone)
    instant = parse_date_value(date_value)
    wall = instant.astimezone(tz).replace(tzinfo=None, microsecond=0)
    # Re-interpret the target-zone wall clock in the host-local zone, exactly
    # like new Date(Intl-en-US-text) in the reference. Then retain UTC parts.
    final_utc = datetime.fromtimestamp(wall.timestamp(), timezone.utc)
    return final_utc.replace(tzinfo=None)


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
