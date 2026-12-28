"""Framework-agnostic RBAC evaluation — python port of the reference contract.

The ordering IS the contract measured by golden/route-auth-rbac:
  1. sentinel _public → always allowed
  2. sentinel _authenticated_user → allowed when a user exists
  3. is_admin bypass — total, before everything below
  4. is_system bypass — total
  5. sentinel _authenticated_admin → denied for non-admins (after the bypasses)
  6. sentinels filtered out; empty remainder → allowed
  7. mode any: missing = ALL real perms; mode all: missing = only ungranted
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

PERMISSION_PUBLIC = "_public"
PERMISSION_AUTHENTICATED_USER = "_authenticated_user"
PERMISSION_AUTHENTICATED_ADMIN = "_authenticated_admin"

_SENTINELS = {PERMISSION_PUBLIC, PERMISSION_AUTHENTICATED_USER, PERMISSION_AUTHENTICATED_ADMIN}


def wildcard_to_regex(pattern: str) -> re.Pattern:
    """`*` matches any sequence — the reference wildcard semantics."""
    return re.compile("^" + re.escape(pattern).replace("\\*", ".*") + "$")


def matches_wildcard(pattern: str, permission: str) -> bool:
    if "*" not in pattern:
        return pattern == permission
    return wildcard_to_regex(pattern).match(permission) is not None


def is_permission_granted(user_permissions: Iterable[str], required_permission: str) -> bool:
    """Exact match first (fast path), then wildcard patterns — the user
    permissions may carry wildcards, the required never does."""
    perms = set(user_permissions)
    if required_permission in perms:
        return True
    return any("*" in p and matches_wildcard(p, required_permission) for p in perms)


def check_rbac(user: Mapping[str, Any], required_permissions: list[str], mode: str = "any") -> dict[str, Any]:
    """Evaluate RBAC for a user against required permissions — the exact
    ordered semantics of the reference."""
    if PERMISSION_PUBLIC in required_permissions:
        return {"allowed": True}
    if PERMISSION_AUTHENTICATED_USER in required_permissions:
        return {"allowed": True}
    if user.get("is_admin"):
        return {"allowed": True}
    if user.get("is_system"):
        return {"allowed": True}
    if PERMISSION_AUTHENTICATED_ADMIN in required_permissions:
        return {"allowed": False}

    real_perms = [p for p in required_permissions if p not in _SENTINELS]
    if len(real_perms) == 0:
        return {"allowed": True}

    user_perms = user.get("permissions") or []
    if mode == "all":
        missing = [p for p in real_perms if not is_permission_granted(user_perms, p)]
        return {"allowed": True} if len(missing) == 0 else {"allowed": False, "missing": missing}

    passes = any(is_permission_granted(user_perms, p) for p in real_perms)
    return {"allowed": True} if passes else {"allowed": False, "missing": list(real_perms)}


class RbacDeniedError(Exception):
    """Thrown when the RBAC check fails — message carries the missing list,
    the wire body never does."""

    def __init__(self, missing: list[str], required: list[str] | None = None) -> None:
        super().__init__("RBAC_PERMISSION_DENIED: missing " + ", ".join(missing))
        self.name = "RbacDeniedError"
        self.missing = missing
        self.required = required


def enforce_rbac(user: Mapping[str, Any], required_permissions: list[str], mode: str = "any") -> None:
    result = check_rbac(user, required_permissions, mode)
    if not result["allowed"]:
        raise RbacDeniedError(result.get("missing") or [], required_permissions)
