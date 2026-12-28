"""Gateway-resolved auth verification — python port of the fabric
auth-gateway-identity contract.

Deserializes the pre-resolved user from headers. Anti-spoofing is NOT a
transmitted secret: provenance is the transport-edge proof-of-possession
(sealed envelope on NATS, signed proof on HTTP) verified before this chain
runs — there is no secret to verify here. What this unit enforces: an
absent identity is an authentication failure, never a confused-deputy
empty user flowing downstream.
"""

from __future__ import annotations

from typing import Any, Mapping

from .auth_user_serializer import deserialize_auth_user_from_headers


class AuthError(Exception):
    """Auth failure carrying the machine-readable internal code — the code
    is contract exactly like the message."""

    def __init__(self, internal_code: str, message: str) -> None:
        super().__init__(message)
        self.internal_code = internal_code


async def verify_auth_gateway_resolved(headers: Mapping[str, str], config: Mapping[str, Any]) -> dict[str, Any]:
    """Verify auth in GATEWAY-RESOLVED mode (microservices). No ports needed.
    A completely absent identity is a 401 authentication failure — the empty
    user must never flow downstream as a confused deputy."""
    user = deserialize_auth_user_from_headers(headers, config)
    if not user.get("id"):
        raise AuthError(
            "AUTH_USER_CONTEXT_MISSING",
            "No user identity in the verified request — user context is required on this route",
        )
    return user
