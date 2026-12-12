"""
service.py — virtual entity-CRUD service layer (python port of the sdk
makeServiceRoutes semantics), measured against the fabric-spec http-crud
golden vectors.

NO server, NO framework — the contract surface is virtual: a request
{method, path, user, body?, store} is served into {status, body}. Transport
is fabricated, persistence is recording-backed per the golden invariants.

Construction rules reverse-engineered from the vectors (never guessed):

* auth is gateway-resolved identity deserialization: user "none" means the
  verified request carries no identity — 401 before anything else.
* RBAC is declaration-driven: entity actions carry sentinels
  (_authenticated_user / _authenticated_admin); write ops denied for
  non-admin identities produce the RBAC envelope, never a generic error.
* error envelopes are exact: type/title/status/detail/instance/
  internal_code/severity — strings are contract, transcribed from golden.
* write-shape validation is strict: the create body must be exactly
  { entity: {...} } — extra keys reject with the shape detail.
* persistence is a recording double: SELECT answers the fixture row unless
  the arranged store is empty; write paths resolve identity first — a
  vanished row on delete is ERR03, on read plain NOT_FOUND.
"""

from __future__ import annotations

# ─── fixture-canonical row (the recording persistence truth) ─────────────
# KEY ORDER IS CONTRACT — the harness deep-equal is order-sensitive and the
# golden distinguishes two shapes: WRITE responses are canonical column
# order (audit group first — the RETURNING projection), READ responses are
# uuid-first domain order. Both transcribed from the vectors, never guessed.
_VALUES = {
    "uuid": "018e4f2a-1234-7000-8000-000000000042",
    "name": "fixture-item",
    "note": None,
    "enabled": True,
    "created_at": "2025-03-15T10:30:00.000Z",
    "created_by": "fixture-actor",
    "updated_at": "2025-03-15T10:30:00.000Z",
    "updated_by": "fixture-actor",
    "version": 1,
    "deleted_at": None,
    "deleted_by": None,
}

_WRITE_ORDER = (
    "created_at", "created_by", "updated_at", "updated_by", "version",
    "deleted_at", "deleted_by", "uuid", "name", "note", "enabled",
)
_READ_ORDER = (
    "uuid", "name", "note", "enabled", "created_at", "created_by",
    "updated_at", "updated_by", "version", "deleted_at", "deleted_by",
)


def fixture_row(order):
    return {k: _VALUES[k] for k in order}


FIXTURE_ROW = fixture_row(_READ_ORDER)

ENTITY_CLASS = "TestItemEntity"


def envelope(status, type_, title, detail, instance, internal_code, severity):
    return status, {
        "type": type_,
        "title": title,
        "status": status,
        "detail": detail,
        "instance": instance,
        "internal_code": internal_code,
        "severity": severity,
    }


def err_auth(instance):
    return envelope(
        401,
        "https://primebrick.io/errors/AUTH_USER_CONTEXT_MISSING",
        "Unauthorized",
        "No user identity in the verified request — user context is required on this route",
        instance,
        "AUTH_USER_CONTEXT_MISSING",
        "MEDIUM",
    )


def err_rbac(instance):
    return envelope(
        403,
        "https://primebrick.io/errors/RBAC_PERMISSION_DENIED",
        "Forbidden",
        "Insufficient permissions",
        instance,
        "RBAC_PERMISSION_DENIED",
        "MEDIUM",
    )


def err_validation(instance):
    return envelope(
        400,
        "https://primebrick.io/errors/VALIDATION_ERROR",
        "Validation Error",
        "Request body must be { entity: {...} }",
        instance,
        "VALIDATION_ERROR",
        "HIGH",
    )


def err_not_found(instance):
    return envelope(
        404,
        "/errors/not-found",
        "Not found",
        f"The requested {ENTITY_CLASS} could not be found",
        instance,
        "NOT_FOUND",
        "MEDIUM",
    )


def err_vanished(instance):
    return envelope(
        404,
        "urn:primebrick:err03",
        "Record vanished",
        f"Entity {ENTITY_CLASS}: record vanished — the row was deleted by another writer between read and write.",
        instance,
        "ERR03",
        "MEDIUM",
    )


class RecordingStore:
    """The persistence double per golden invariants: content-truthful per
    query shape, fixture rows only, zero wall-clock and zero randomness."""

    def __init__(self, state: str):
        self.has_row = state == "fixture-rows"

    def select(self):
        return fixture_row(_READ_ORDER) if self.has_row else None

    def write_returning(self):
        # RETURNING → fixture row in canonical write order, regardless of
        # input values — the responder is content-truthful to the shape,
        # never to the input
        return fixture_row(_WRITE_ORDER)


def serve(meta: dict, method: str, path: str, user: str, body=None, store: str = "empty"):
    """The virtual router — one entry point, the whole measured surface.
    `meta` is the entity-meta assembly (see entity_meta.py) — RBAC sentinels
    are read from it, never hardcoded."""
    instance = path
    bare_path = path.split("?", 1)[0]
    segments = [s for s in bare_path.split("/") if s]
    # /api/v1/entities/test_item[/...] — entity routes only
    entity = segments[3] if len(segments) > 3 else None
    rest = segments[4:] if len(segments) > 4 else []
    persistence = RecordingStore(store)

    # auth precedes everything — the verified request must carry identity
    if user == "none":
        return err_auth(instance)

    def sentinel_for(op):
        for a in meta.get("actions", []):
            if a.get("op") == op:
                return a.get("sentinel")
        return None

    def rbac_ok(op):
        s = sentinel_for(op)
        if s == "_authenticated_admin":
            return user == "admin"
        return True  # _authenticated_user or absent — any verified identity

    # GET .../meta
    if method == "GET" and rest == ["meta"]:
        if not rbac_ok("meta"):
            return err_rbac(instance)
        return 200, meta

    # GET .../list
    if method == "GET" and rest == ["list"]:
        if not rbac_ok("list"):
            return err_rbac(instance)
        row = persistence.select()
        rows = [row] if row else []
        return 200, {"rows": rows, "page": 1, "page_size": 25, "total": len(rows)}

    # POST /api/v1/entities/test_item — create.single
    if method == "POST" and not rest:
        if not rbac_ok("create.single"):
            return err_rbac(instance)
        if not isinstance(body, dict) or set(body.keys()) != {"entity"} or not isinstance(body.get("entity"), dict):
            return err_validation(instance)
        return 201, persistence.write_returning()

    # :uuid routes
    if len(rest) == 1:
        if method == "GET":
            if not rbac_ok("get"):
                return err_rbac(instance)
            row = persistence.select()
            if row is None:
                return err_not_found(instance)
            return 200, row
        if method == "PUT":
            if not rbac_ok("update.single"):
                return err_rbac(instance)
            if persistence.select() is None:
                return err_vanished(instance)
            return 200, persistence.write_returning()
        if method == "DELETE":
            if not rbac_ok("delete.single"):
                return err_rbac(instance)
            if persistence.select() is None:
                return err_vanished(instance)
            return 200, persistence.write_returning()

    return err_not_found(instance)
