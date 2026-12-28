"""Redis client factory — singleton SYNC client, python mirror of the
reference cache/redis-client.ts (W-FLE.3 boot wiring).

Why sync-shaped: the python consumers (the FLE mesh machinery of W-FLE.2)
are sync-shaped by port decision, and the brick threading model dispatches
every blocking call through asyncio.to_thread — a sync client inside the
thread is the coherent shape, zero async bridging. The connection itself is
milliseconds-fast, so the boot wiring pays no event-loop stall worth
measuring; connect failures throw to the caller who warns-and-continues,
exactly like the reference.

The URL is passed in by the caller — it arrives through the shared config
the BE publishes (`config.get` over NATS); the sdk NEVER reads env for
redis, exactly like the reference: the only env-sourced setting in any
brick is the PG connection string.

Scope honesty: the reference module also feeds the cache port/decorators —
python bricks do not cache yet, so this module carries exactly the client
singleton the FLE mesh rendezvous consumes. When the cache plane lands in
python, it consumes the same singleton — one client per process, never two.
"""

from __future__ import annotations

import redis

from .logger import logger

_client = None


def create_redis_client(url: str):
    """Create (or return the existing) singleton client. The reference's
    boot-time bound (refuse to hang the service on an unreachable URL)
    mirrors here as a short connect timeout on the first ping: inside dev
    containers the BE-shared loopback URL can be the container itself —
    warn-and-continue must actually fire."""
    global _client
    if _client is not None:
        return _client
    candidate = redis.Redis.from_url(
        url,
        socket_connect_timeout=5,
        socket_timeout=5,
        decode_responses=True,
    )
    try:
        candidate.ping()
    except Exception:
        try:
            candidate.close()
        except Exception:
            pass
        raise
    _client = candidate
    return _client


def get_redis_client():
    """Existing singleton client, or None if never created."""
    return _client


def close_redis_client() -> None:
    """Graceful shutdown — safe to call multiple times."""
    global _client
    if _client is not None:
        client, _client = _client, None
        try:
            client.close()
        except Exception:
            logger.warn("redis close failed — the process is exiting anyway", {"tags": ["cache"]})
