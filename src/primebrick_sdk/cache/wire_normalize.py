"""wire normalization — the python answer to a real divergence: TS
extJsonStringify serializes Date natively, python ext-json is strict
(ext_json.py:148 raises on datetime) and python rows carry driver-native
types (datetime for timestamptz, UUID objects, Decimal for numeric). The
cache round trip must serialize what the row carries; normalization mirrors
the TS degradation contract exactly — a datetime enters the cache as its
ISO-8601 string and comes back a string on hits (golden evidence:
cache-runtime hit cases project created_at as plain strings, never tagged
instants).
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

__all__ = ["wire_normalize", "js_iso"]


def js_iso(value: datetime) -> str:
    """Mirror of JS Date.toISOString() — millisecond precision, Zulu suffix:
    `2026-03-15T10:00:00.000Z`. Naive datetimes are read as UTC (the pg wire
    carries timestamptz tz-aware; a naive value is already a contract drift
    and UTC is the honest reading)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def wire_normalize(value):
    if isinstance(value, datetime):
        return js_iso(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        # ledgered wave decision: TS receives numerics as driver strings,
        # python receives Decimal — str() is the honest lossless mirror
        # (no float precision destruction). Frontier: numeric columns are
        # absent from the oracle fixture; revisit when they enter.
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: wire_normalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [wire_normalize(v) for v in value]
    return value
