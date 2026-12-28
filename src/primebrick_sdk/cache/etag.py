"""etag — python port of primebrick-v3-sdk etag.ts: the content hash riding
every cache entry. Shape is contract: the first 16 hex chars of the sha256
over the ext-json serialization, double-quoted.
"""

from __future__ import annotations

import hashlib

__all__ = ["compute_etag", "compute_version_etag", "wrap_cache_entry", "etag_matches"]


def compute_etag(value) -> str:
    """Mirror of computeETag — `"` + sha256hex(extJsonStringify(value))[0:16] + `"`."""
    from .wire_normalize import wire_normalize
    from primebrick_core.ext_json import dumps

    json_text = dumps(wire_normalize(value))
    return f'"{hashlib.sha256(json_text.encode("utf-8")).hexdigest()[:16]}"'


def compute_version_etag(version) -> str:
    return f'"v{version}"'


def wrap_cache_entry(data, etag: str | None = None) -> dict:
    """Mirror of wrapCacheEntry — {data, etag, cached_at milliseconds}."""
    import time

    return {
        "data": data,
        "etag": etag if etag is not None else compute_etag(data),
        "cached_at": int(time.time() * 1000),
    }


def etag_matches(request_etag: str | None, cached_etag: str) -> bool:
    if not request_etag:
        return False

    def normalize(e: str) -> str:
        return e.removeprefix("W/").strip()

    return normalize(request_etag) == normalize(cached_etag)
