"""Anti-replay nonce cache for internal HTTP provenance — python port of
`primebrick-v3-sdk/src/auth/nonce-cache.ts` (D6 ratified).

Contract: the verifier asks `is_nonce_replay(service, nonce)` for every
WRITE-method internal request; the first occurrence registers the nonce and
returns False, a repeat within the skew window returns True and the request
dies with AUTH_REPLAY_DETECTED. GET/HEAD never consult it — the replay of a
read is inert by construction.

Backend: in-memory sliding window. The TypeScript reference prefers a shared
Redis client (`SET key NX PX`) when one is connected — correct across
multi-replica deployments. The python SDK has no redis client surface yet
(honest boundary of the W4 wave, ledgered in the python microservices plan):
single-instance dev/topology is correct with the in-memory window, and the
fail-closed doctrine is preserved by construction because the window never
errors.

The window is the signature skew (30s) plus margin — a nonce that expires
can only be replayed together with a timestamp that is itself already
stale, so expiry never reopens the window.
"""

from __future__ import annotations

import time

from .http_signing import SIGNATURE_SKEW_MS

# TTL = skew window + margin so expiry can never precede timestamp staleness.
NONCE_TTL_MS = SIGNATURE_SKEW_MS + 15_000

KEY_PREFIX = "pb:nonce:"

_memory_store: dict[str, float] = {}
_last_sweep = 0.0


def _now_ms() -> float:
    return time.time() * 1000


def _memory_is_replay(key: str) -> bool:
    global _last_sweep
    now = _now_ms()
    if now - _last_sweep > NONCE_TTL_MS:
        for k, at in list(_memory_store.items()):
            if now - at > NONCE_TTL_MS:
                del _memory_store[k]
        _last_sweep = now
    if key in _memory_store:
        return True
    _memory_store[key] = now
    return False


async def is_nonce_replay(service: str, nonce: str) -> bool:
    """Register-or-report the nonce. True = already seen (replay). False =
    first sighting, now recorded."""
    key = f"{KEY_PREFIX}{service}:{nonce}"
    return _memory_is_replay(key)


def reset_nonce_cache_for_test() -> None:
    """Test-only hook — clears the in-memory store."""
    global _last_sweep
    _memory_store.clear()
    _last_sweep = 0.0
