"""Shared config protocol — python port of the fabric config-resolution
contract. NATS `config.get` governed correlation-reply + `config.changed`
broadcast, exactly as the TS reference:

- fetch_shared_config is best-effort BY CONSTRUCTION: any failure (no
  responders, timeout, reply error, undecodable frame) degrades to an empty
  dict — a service must never crash because shared config is unavailable.
- config.changed is an unqueued fire-and-forget broadcast: every service
  instance must receive it.
"""
# standards-exempt-file: no-print — logger port not yet implemented in sdk-py — defensive stderr diagnostics in exception handlers; tracked as conformance gap (logging surface unmeasured)

from __future__ import annotations

import sys
from typing import Any, Awaitable, Callable

from .nats_events import MessageKeyProvider
from .service_registrar import call_nats, decode_inbound_message

SHARED_CONFIG_SUBJECT = "config.get"
CONFIG_CHANGED_SUBJECT = "config.changed"
SHARED_CONFIG_TIMEOUT_MS = 5000


async def fetch_shared_config(nc: Any, key_provider: MessageKeyProvider) -> dict[str, Any]:
    """Fetch the BE-owned shared config through the governed correlation.

    Best-effort: returns {} if the BE doesn't respond, times out or the
    reply is an error envelope. The caller checks individual fields rather
    than assuming the whole object is populated."""
    try:
        response = await call_nats(
            nc,
            key_provider,
            SHARED_CONFIG_SUBJECT,
            {},
            timeout_ms=SHARED_CONFIG_TIMEOUT_MS,
        )
        if isinstance(response, dict):
            return response
        return {}
    except Exception:
        return {}


async def subscribe_config_changed(
    nc: Any,
    key_provider: MessageKeyProvider,
    handler: Callable[[dict[str, Any]], Awaitable[None]],
) -> Any:
    """Subscribe to config.changed broadcasts — unqueued, every instance
    receives. The frame must open through the fabric envelope; malformed or
    unauthenticated traffic is a no-op, never a trigger."""

    async def on_message(msg: Any) -> None:
        try:
            payload = decode_inbound_message(key_provider, msg.data)
        except Exception as exc:
            print(f"config.changed frame rejected: {exc}", file=sys.stderr)
            return
        await handler(payload if isinstance(payload, dict) else {})

    return await nc.subscribe(CONFIG_CHANGED_SUBJECT, cb=on_message)
_shared_config_cache: dict[str, Any] | None = None


def set_shared_config(config: dict[str, Any]) -> None:
    """Populate the in-process shared-config cache — the boot sequence fills
    this after fetch; the traffic chain reads it on every auth-public request."""
    global _shared_config_cache
    _shared_config_cache = dict(config)


def get_shared_config() -> dict[str, Any]:
    """Mirror of the reference getSharedConfig: throws when uninitialized —
    inside the traffic chain that throw is caught fail-open by construction."""
    if _shared_config_cache is None:
        raise RuntimeError("Shared config cache is not initialized")
    return _shared_config_cache
