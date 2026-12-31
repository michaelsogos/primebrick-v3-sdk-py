"""API key verification — machine-to-machine auth with RBAC. Python port of
the reference contract measured by golden/route-apikey-auth.

API keys are first-class auth credentials mapped to permissions. Keys are
never stored in plaintext: lookup is by SHA-256 hex of the presented key.

Header contract:
  - `Authorization: ApiKey <key>`
  - `Authorization: Bearer <key>` — ONLY when the key starts with "pbk_"

R3 actor grammar: the key identifies as `machine:<uuid>` — the namespaced
actor family of the platform (system:<code>, machine:<uuid>) — never the
legacy `apikey:` shape.

Ordered taxonomy (the order IS the contract):
  missing header / wrong format / empty  → AUTH_API_KEY_MISSING
  unknown hash                           → AUTH_API_KEY_INVALID
  is_active false                        → AUTH_API_KEY_INACTIVE
  expires_at in the past                 → AUTH_API_KEY_EXPIRED
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol

from .auth_verify import AuthError


def hash_api_key(key: str) -> str:
    """SHA-256 hex of the key — stdlib hashlib, exactly the reference semantics."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


class ApiKeyPort(Protocol):
    """Port for looking up API keys by hash — fixture-injected in the
    conformance harness; the NATS/Redis transport behind it is a different
    lane, never this module's concern."""

    async def find_by_hash(self, hash: str) -> Mapping[str, Any] | None: ...


async def verify_api_key(headers: Mapping[str, str], api_key_port: ApiKeyPort) -> dict[str, Any]:
    """Verify an API key from headers and return the resolved user — snake_case
    inside the python implementation, exactly like the gateway-resolved user."""
    auth_header = headers.get("authorization")
    if not auth_header:
        raise AuthError("AUTH_API_KEY_MISSING", "Missing Authorization header")

    lower = auth_header.lower()
    if lower.startswith("apikey "):
        key = auth_header[7:].strip()
    elif lower.startswith("bearer ") and auth_header[7:].strip().startswith("pbk_"):
        key = auth_header[7:].strip()
    else:
        raise AuthError("AUTH_API_KEY_MISSING", "Missing API key in Authorization header")

    if not key:
        raise AuthError("AUTH_API_KEY_MISSING", "Empty API key")

    record = await api_key_port.find_by_hash(hash_api_key(key))
    if record is None:
        raise AuthError("AUTH_API_KEY_INVALID", "Invalid API key")

    if not record["is_active"]:
        raise AuthError("AUTH_API_KEY_INACTIVE", "API key is inactive")

    expires_at = record.get("expires_at")
    if expires_at is not None:
        exp = expires_at if expires_at.tzinfo is not None else expires_at.replace(tzinfo=timezone.utc)
        if exp.timestamp() < datetime.now(timezone.utc).timestamp():
            raise AuthError("AUTH_API_KEY_EXPIRED", "API key has expired")

    if record["is_system"]:
        return {
            "id": f"machine:{record['uuid']}",
            "idp_code": f"machine:{record['uuid']}",
            "email": None,
            "name": record["name"],
            "roles": [],
            "permissions": ["*"],  # operator god-mode lives in the `*` grant (wildcard match), never in the is_system flag
            "is_admin": False,
            "is_system": True,
            "idp_org": None,
            "idp_username": None,
        }

    return {
        "id": f"machine:{record['uuid']}",
        "idp_code": f"machine:{record['uuid']}",
        "email": None,
        "name": record["name"],
        "roles": [],
        "permissions": list(record["permissions"]),
        "is_admin": False,
        "is_system": False,
        "idp_org": None,
        "idp_username": None,
    }
