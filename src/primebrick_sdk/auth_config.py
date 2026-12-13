"""Cached auth configuration loader — python port of the fabric
auth-gateway-identity contract (boot step 4).

Same module-level cache semantics as the TS reference: the port is injected
once at startup, the config is loaded once into memory and reused on the hot
path with zero config-store hits. The error strings ARE the contract — the
golden vectors pin them verbatim.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Protocol


class AuthConfigPort(Protocol):
    """Port for loading auth configuration — microservices implement it
    reading their own config table via the ConfigLoader."""

    def load(self) -> Awaitable[dict[str, Any]]:
        """Load the auth configuration object."""


_cached: dict[str, Any] | None = None
_port: AuthConfigPort | None = None


def init_auth_config(port: AuthConfigPort) -> None:
    """Initialize the auth config with a port implementation — once at startup."""
    global _port
    _port = port


async def load_auth_config() -> dict[str, Any]:
    """Load auth config from the port into the in-memory cache. Throws if the
    port is not initialized or the store is unreachable."""
    global _cached
    if _port is None:
        raise RuntimeError("AuthConfigPort not initialized. Call initAuthConfig() first.")
    _cached = await _port.load()
    return _cached


def get_auth_config() -> dict[str, Any]:
    """The cached config — throws if not loaded yet. Never touches the store."""
    if _cached is None:
        raise RuntimeError("Auth configuration is not loaded. Call loadAuthConfig() at startup.")
    return _cached


def get_loaded_auth_config() -> dict[str, Any] | None:
    """The cached config or None — never throws."""
    return _cached


def invalidate_auth_config() -> None:
    """Drop the cache — the next read throws until load_auth_config() runs."""
    global _cached
    _cached = None
