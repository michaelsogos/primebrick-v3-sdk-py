"""dal_error_mapper.py — shared DAL → RFC 7807 error mapper (python port).

Mirror of the reference `sdk/src/errors/dal-error-mapper.ts` — a pure
function, zero I/O, keyed structurally on the error's stable `code` and
`detail` attributes. Contract receipts: the reference module and the
canonical census doc `sdk/docs/dev-guide/error-mapping.mdx` — "a code
reaching default is a census violation".

The psycopg impedance seam (measured, W-ERR.1 TIC): node-pg surfaces PG
errors with `.code` = sqlstate and `.detail` = message_detail; psycopg3
exposes `.sqlstate` and `.diag.message_detail` instead, never `.code`/
`.detail`. The mapper normalizes both vocabularies before the census —
dal-py typed classes carry `.code`/`.detail` directly.

The ext-json bigint asymmetry (frozen in the golden, byte-parity contract):
the reference `parseDetail` runs string details through extJsonParse, where
every integer materializes as bigint — and `typeof bigint` is never
`"number"`, so the count key (stale/conflicts/missing/frozen) NEVER enters
`extra` on the jsonb-string path. Native-object details carry genuine TS
numbers, so the count key enters there. Python ints are arbitrary-precision
in both paths with no type-level distinction — the port carries the
provenance explicitly (`from_string`) and reproduces the reference OUTCOME
exactly: integers from a parsed string fail the number check, integers
from a native object pass it, floats pass it everywhere.
"""

from __future__ import annotations

import sys
from typing import Any

try:
    from primebrick_core.ext_json import loads as ext_json_loads
except ImportError:  # sibling-core resolution seam — same pattern as http_server
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[4] / "primebrick-v3-core-py" / "src"))
    from primebrick_core.ext_json import loads as ext_json_loads

__all__ = ["map_dal_error"]

Severity = str  # "LOW" | "MEDIUM" | "HIGH" | "CRITICAL"


def _wire_code(err: Any) -> str | None:
    """The stable census code — `.code` (dal-py typed vocabulary, node-pg
    mirror) first, `.sqlstate` (psycopg driver-native) as the seam fallback."""
    code = getattr(err, "code", None)
    if isinstance(code, str) and code:
        return code
    sqlstate = getattr(err, "sqlstate", None)
    if isinstance(sqlstate, str) and sqlstate:
        return sqlstate
    return None


def _raw_detail(err: Any) -> Any:
    """The detail payload — `.detail` (typed vocabulary) first, then the
    psycopg `diag.message_detail` jsonb-string seam."""
    raw = getattr(err, "detail", None)
    if raw is not None:
        return raw
    diag = getattr(err, "diag", None)
    if diag is not None:
        return getattr(diag, "message_detail", None)
    return None


def _parse_detail(err: Any) -> tuple[dict, bool]:
    """Parse err.detail — jsonb string (PG wire) or object (typed DalError).
    Returns (info, from_string): the provenance flag carries the reference
    bigint distinction python cannot express at the type level."""
    raw = _raw_detail(err)
    if isinstance(raw, dict):
        return raw, False
    if not isinstance(raw, str):
        return {}, False
    try:
        parsed = ext_json_loads(raw)
        return (parsed, True) if isinstance(parsed, dict) else ({}, True)
    except Exception:
        return {}, True


def _message_of(err: Any, fallback: str) -> str:
    """Mirror of the reference messageOf — err.message when truthy, the
    census fallback otherwise. python str(err) of an arg-less exception is
    empty, matching the reference empty-message fallback semantics."""
    try:
        message = str(err)
    except Exception:
        return fallback
    return message if message else fallback


def _is_reference_number(value: Any, from_string: bool) -> bool:
    """Mirror of TS `typeof x === "number"` across the ext-json impedance.
    bool excluded first (python bool IS int — language trap); floats are
    decimal-token numbers in both languages; integers pass only when they
    did NOT come through the ext-json string channel (the bigint analog)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return True
    if isinstance(value, int):
        return not from_string
    return False


def _bulk_extra(info: dict, count_key: str, from_string: bool) -> dict:
    """Shared `extra` assembly for bulk-raise details ({entity, table, rows}).
    Key order is wire contract: count, issues, entity, table — the reference
    spread order."""
    extra: dict[str, Any] = {}
    if count_key in info and _is_reference_number(info[count_key], from_string):
        extra[count_key] = info[count_key]
    if isinstance(info.get("rows"), list):
        extra["issues"] = info["rows"]
    if isinstance(info.get("entity"), str):
        extra["entity"] = info["entity"]
    if isinstance(info.get("table"), str):
        extra["table"] = info["table"]
    return extra


def _body(
    code: str,
    status: int,
    title: str,
    detail: str,
    severity: Severity,
    instance: str | None = None,
    extra: dict | None = None,
    type_override: str | None = None,
) -> dict:
    """The RFC 7807 mapped shape — key order type/title/status/detail/
    instance/internal_code/severity/extra is wire contract (the reference
    object-literal order); instance/extra present only when set."""
    body: dict[str, Any] = {
        "type": type_override if type_override is not None else f"urn:primebrick:{code.lower()}",
        "title": title,
        "status": status,
        "detail": detail,
    }
    if instance is not None:
        body["instance"] = instance
    body["internal_code"] = code
    body["severity"] = severity
    if extra and len(extra) > 0:
        body["extra"] = extra
    return {"status": status, "body": body}


def map_dal_error(err: Any, instance: str | None = None) -> dict | None:
    """Map a DAL error to an RFC 7807 response {"status", "body"}.
    Returns None for errors the DAL does not own (caller falls back to its
    own error path — ApiError, database-unavailable, generic 500…)."""
    if err is None or isinstance(err, (str, bytes, int, float, bool)):
        return None
    code = _wire_code(err)
    if code is None:
        return None

    if code == "ERR01":
        # Optimistic concurrency — 409. Bulk raises carry {stale, rows[≤10]}.
        info, fs = _parse_detail(err)
        return _body(
            "ERR01",
            409,
            "Optimistic concurrency violation",
            _message_of(err, "The record was modified by another user. Please refresh and try again."),
            "HIGH",
            instance,
            _bulk_extra(info, "stale", fs),
        )
    if code == "ERR02":
        # Missing version — 400. Bulk carries {missing, rows[≤10]}.
        info, fs = _parse_detail(err)
        return _body(
            "ERR02",
            400,
            "Missing version field",
            _message_of(err, "The version field is required for this operation."),
            "MEDIUM",
            instance,
            _bulk_extra(info, "missing", fs),
        )
    if code == "ERR03":
        # Record vanished — 404. Bulk carries {stale, rows[≤10]} with code ERR03.
        info, fs = _parse_detail(err)
        return _body(
            "ERR03",
            404,
            "Record vanished",
            _message_of(err, "The record was deleted by another user."),
            "MEDIUM",
            instance,
            _bulk_extra(info, "stale", fs),
        )
    if code in ("ERR04", "ERR05"):
        # Unique-constraint conflict — 409. ERR05 = every conflict hits a
        # soft-deleted row (caller can offer a direct restore).
        info, fs = _parse_detail(err)
        extra: dict[str, Any] = {}
        if isinstance(info.get("uuid"), str):
            extra["uuid"] = info["uuid"]
        if isinstance(info.get("constraint"), str):
            extra["constraint"] = info["constraint"]
        if isinstance(info.get("keys"), dict):
            extra["keys"] = info["keys"]
        extra.update(_bulk_extra(info, "conflicts", fs))
        if code == "ERR05":
            extra["deleted"] = True
        return _body(
            code,
            409,
            "Record already exists (deleted)" if code == "ERR05" else "Record already exists",
            _message_of(
                err,
                "A record with these unique fields already exists but is deleted. Restore it instead."
                if code == "ERR05"
                else "A record with these unique fields already exists.",
            ),
            "MEDIUM",
            instance,
            extra,
        )
    if code == "ERR06":
        # Bulk wall-clock timeout — 408. Whole transaction rolled back.
        return _body(
            "ERR06",
            408,
            "Bulk operation timeout",
            _message_of(err, "The bulk operation exceeded its maximum execution time and was rolled back."),
            "HIGH",
            instance,
        )
    if code == "57014":
        # PG statement_timeout (query_canceled) → logical ERR07, typed 500.
        return _body(
            "ERR07",
            500,
            "Statement timeout",
            _message_of(err, "A database statement exceeded the configured timeout."),
            "HIGH",
            instance,
        )
    if code == "23505":
        # Raw PG unique violation that bypassed the DAL conflict CTEs
        # (constraint not declared as @Unique) → logical ERR08, 409.
        return _body(
            "ERR08",
            409,
            "Unique constraint violation",
            _message_of(err, "A record with these unique fields already exists."),
            "MEDIUM",
            instance,
        )
    if code == "ERR09":
        # Illegal match selector — 422. Never reaches SQL.
        info, _fs = _parse_detail(err)
        return _body(
            "ERR09",
            422,
            "Invalid match selector",
            _message_of(err, "The match selector does not uniquely identify a single row."),
            "MEDIUM",
            instance,
            dict(info) if info and len(info) > 0 else None,
        )
    if code == "ERR10":
        # Identity incoherence / multi-row match — 412.
        info, _fs = _parse_detail(err)
        extra = {}
        if isinstance(info.get("match"), dict):
            extra["match"] = info["match"]
        if isinstance(info.get("table"), str):
            extra["table"] = info["table"]
        return _body(
            "ERR10",
            412,
            "Identity conflict",
            _message_of(err, "The supplied identity fields are inconsistent or ambiguous."),
            "HIGH",
            instance,
            extra,
        )
    if code == "ERR11":
        # Reversed-pair circular reference — 409. Same conflict family as
        # ERR04/ERR05; never a generic 500.
        info, fs = _parse_detail(err)
        extra = {}
        if isinstance(info.get("uuid"), str):
            extra["uuid"] = info["uuid"]
        if isinstance(info.get("constraint"), str):
            extra["constraint"] = info["constraint"]
        if isinstance(info.get("keys"), dict):
            extra["keys"] = info["keys"]
        extra.update(_bulk_extra(info, "conflicts", fs))
        return _body(
            "ERR11",
            409,
            "Circular reference conflict",
            _message_of(
                err,
                "This relationship already exists in the reverse direction — the pair cannot be duplicated mirrored.",
            ),
            "MEDIUM",
            instance,
            extra,
        )
    if code == "ERR12":
        # Write-once freeze violation in a bulk write — 400. `extra.issues`
        # carries the offending rows (≤10) with match identity + frozen columns.
        info, fs = _parse_detail(err)
        return _body(
            "ERR12",
            400,
            "Write-once fields cannot be changed",
            _message_of(
                err,
                "One or more rows already hold a value in a write-once field — the bulk update was rejected entirely.",
            ),
            "MEDIUM",
            instance,
            _bulk_extra(info, "frozen", fs),
        )
    if code == "ERR13":
        # Page-size ceiling exceeded — 422. Fail-closed, never clamped.
        return _body(
            "ERR13",
            422,
            "Page size exceeds maximum",
            _message_of(err, "The requested page size exceeds the maximum of 250."),
            "MEDIUM",
            instance,
        )
    if code == "ERR14":
        # Reason-vocabulary orphaning refused — 400. The type stays the stable
        # urn:primebrick:err14 — the FE branches on it.
        return _body(
            "ERR14",
            400,
            "Reason deletion would orphan a graph path",
            _message_of(
                err,
                "The deletion would orphan an active reason-graph path — remove the path first, or keep one active reason.",
            ),
            "MEDIUM",
            instance,
        )
    if code == "PAGE_OUT_OF_RANGE":
        # Out-of-range list page — 400. `extra` carries {page, last_page,
        # total} so a legitimately-stale client can clamp-and-retry.
        info, _fs = _parse_detail(err)
        return _body(
            "PAGE_OUT_OF_RANGE",
            400,
            "Page out of range",
            _message_of(err, "The requested page is out of range."),
            "MEDIUM",
            instance,
            dict(info) if len(info) > 0 else None,
            "/errors/validation-error",
        )
    # Generic DAL codes — `/errors/*` type format (BE parity).
    if code == "NOT_FOUND":
        return _body("NOT_FOUND", 404, "Not found", _message_of(err, "Not found"), "MEDIUM", instance, None, "/errors/not-found")
    if code in ("VALIDATION", "UNKNOWN_COLUMN", "MULTIPLE_ROWS"):
        return _body(
            code,
            400,
            "Validation error",
            _message_of(err, "Request validation failed"),
            "MEDIUM",
            instance,
            None,
            "/errors/validation-error",
        )
    return None
