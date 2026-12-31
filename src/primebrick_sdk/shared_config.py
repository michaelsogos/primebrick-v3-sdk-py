"""Shared config protocol — python port of the fabric config-resolution
contract. NATS `config.get` governed correlation-reply + `config.changed`
broadcast, exactly as the TS reference:

- fetch_shared_config is TRI-STATE by contract (reference
  shared-config.ts:204-242): a resolved dict — even an empty one — is
  DOWNLOADED TRUTH (the BE answered and this is what it carries, deletions
  included); None is FAILURE — timeout, no responder, transport error,
  error envelope or absent payload: nothing was downloaded and the caller
  MUST NOT treat it as configuration. The correct consumer reaction is to
  keep the last known-good config: a failed fetch indistinguishable from
  an empty config is exactly how the total-replacement holder silently
  drops every security/telemetry/cache key until the next restart.
- config.changed is an unqueued fire-and-forget broadcast: every service
  instance must receive it.
"""

from __future__ import annotations

import sys
from typing import Any, Awaitable, Callable

from .nats_events import MessageKeyProvider
from .logger import logger
from .service_registrar import call_nats, decode_inbound_message

SHARED_CONFIG_SUBJECT = "config.get"
CONFIG_CHANGED_SUBJECT = "config.changed"
SHARED_CONFIG_TIMEOUT_MS = 5000


async def fetch_shared_config(nc: Any, key_provider: MessageKeyProvider) -> dict[str, Any] | None:
    """Fetch the BE-owned shared config through the governed correlation.

    Tri-state: the resolved dict is downloaded truth (even empty); None is
    failure — no responder, timeout, transport error or an absent/non-dict
    payload. The healthy responder always answers with a dict (possibly
    empty), so a non-dict reply is never configuration truth either."""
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
        return None
    except Exception:
        return None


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
            logger.error(f"config.changed frame rejected: {exc}")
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
