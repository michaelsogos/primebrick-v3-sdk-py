"""AuthUser serialization/deserialization for GATEWAY-RESOLVED mode —
python port of the fabric auth-gateway-identity contract.

The BE (STANDALONE mode) resolves the full AuthUser and serializes it into
headers; microservices deserialize it back with zero DB access. The header
wire format — exact names, join separators, presence/absence rules, boolean
encoding — IS the polyglot contract measured by the golden vectors.

Anti-spoofing honesty: no secret rides these headers. Provenance is
proof-of-possession verified at the transport edge — a different surface.

User objects are plain dicts with snake_case keys (is_admin/is_system) —
the pythonic internal representation; the contract projection onto the
golden shape is the harness's concern, never the implementation's.
`permissions` is an insertion-ordered duplicate-free list — the join order
on the wire is contract, and python sets do not preserve it.
"""

from __future__ import annotations

from typing import Any, Mapping

DEFAULT_HEADER_NAMES = {
    "user_id": "x-user-id",
    "email": "x-user-email",
    "name": "x-user-name",
    "roles": "x-user-roles",
    "idp_code": "x-user-idp-code",
    "idp_org": "x-user-idp-org",
    "org_uuid": "x-user-org-uuid",
    "team_uuids": "x-user-team-uuids",
    "idp_username": "x-user-idp-username",
    "permissions": "x-user-permissions",
    "is_admin": "x-user-is-admin",
    "is_system": "x-user-is-system",
    "locale": "x-user-locale",
}

_FIELDS = (
    "user_id",
    "email",
    "name",
    "roles",
    "idp_code",
    "idp_org",
    "org_uuid",
    "team_uuids",
    "idp_username",
    "permissions",
    "is_admin",
    "is_system",
    "locale",
)


def _header_names(config: Mapping[str, Any]) -> dict[str, str]:
    overrides = (config.get("gateway") or {}).get("headers") or {}
    return {field: overrides.get(field) or DEFAULT_HEADER_NAMES[field] for field in _FIELDS}


def serialize_auth_user_to_headers(user: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, str]:
    """Serialize a fully resolved user into a headers object for forwarding
    to microservices. Presence rules are contract: id/roles/idp_code/
    permissions/is_admin/is_system are ALWAYS emitted (empty string when
    empty); optional null/absent fields produce NO header, never an
    empty-string one. Booleans ride as the exact strings "true"/"false"."""
    names = _header_names(config)
    headers: dict[str, str] = {}

    headers[names["user_id"]] = user.get("id") or ""
    if user.get("email"):
        headers[names["email"]] = user["email"]
    if user.get("name"):
        headers[names["name"]] = user["name"]
    headers[names["roles"]] = ",".join(user.get("roles") or [])
    headers[names["idp_code"]] = user.get("idp_code") or ""
    if user.get("idp_org"):
        headers[names["idp_org"]] = user["idp_org"]
    if user.get("org_uuid"):
        headers[names["org_uuid"]] = user["org_uuid"]
    if user.get("team_uuids"):
        headers[names["team_uuids"]] = ",".join(user["team_uuids"])
    if user.get("idp_username"):
        headers[names["idp_username"]] = user["idp_username"]
    headers[names["permissions"]] = ",".join(user.get("permissions") or [])
    headers[names["is_admin"]] = "true" if user.get("is_admin") else "false"
    headers[names["is_system"]] = "true" if user.get("is_system") else "false"
    if user.get("locale"):
        headers[names["locale"]] = user["locale"]

    return headers


def deserialize_auth_user_from_headers(headers: Mapping[str, str], config: Mapping[str, Any]) -> dict[str, Any]:
    """Deserialize a user from headers — microservice side, GATEWAY-RESOLVED.
    Missing headers decode to empty strings/empty lists/False flags/None —
    never an exception here; the empty-identity rejection lives in the
    verification step. `headers` keys are matched exactly — framework
    adapters lowercase HTTP header names before they reach this unit."""
    names = _header_names(config)

    roles_str = headers.get(names["roles"]) or ""
    perms_str = headers.get(names["permissions"]) or ""
    teams_str = headers.get(names["team_uuids"]) or ""

    # Reference-exact null/empty semantics: absent header decodes to None
    # (null), but a PRESENT empty header stays an empty string — the TS
    # `?? null` coalescing only catches absence, never emptiness.
    user: dict[str, Any] = {
        "id": headers.get(names["user_id"]) or "",
        "idp_code": headers.get(names["idp_code"]) or "",
        "email": headers.get(names["email"]),
        "name": headers.get(names["name"]),
        "roles": [r for r in roles_str.split(",") if r] if roles_str else [],
        # insertion-ordered duplicate-free — the wire join order is contract
        "permissions": list(dict.fromkeys(p for p in perms_str.split(",") if p)) if perms_str else [],
        "is_admin": headers.get(names["is_admin"]) == "true",
        "is_system": headers.get(names["is_system"]) == "true",
        "idp_org": headers.get(names["idp_org"]),
        "org_uuid": headers.get(names["org_uuid"]),
        # always-present list — empty when the header is absent, the split
        # order on the wire is contract exactly like roles
        "team_uuids": [t for t in teams_str.split(",") if t] if teams_str else [],
        "idp_username": headers.get(names["idp_username"]),
    }
    locale = headers.get(names["locale"])
    if locale is not None:
        user["locale"] = locale

    return user
