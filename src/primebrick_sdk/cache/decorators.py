"""cache decorators — python port of primebrick-v3-sdk cache-decorators.ts.

`@cached(ttl)` marks an entity class cacheable (ttl in milliseconds, positive
or absent — no-expiry means immutable data only, there is NO default). The
facts live in a class-keyed weak map exactly like the reference WeakMap:
the DAL is never involved, the sdk owns the whole plane.
"""

from __future__ import annotations

import weakref

__all__ = ["cached", "cache_key", "is_entity_cached", "get_entity_cache_ttl", "get_cache_key_property"]

_CACHE_META: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_CACHE_KEY_PROPS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def cached(ttl: int | None = None):
    """Mirror of @Cached(ttl?) — ttl in milliseconds; ttl <= 0 is a
    construction error (cache-decorators.ts:53-58)."""

    def wrap(ctor):
        if ttl is not None and ttl <= 0:
            raise ValueError(f"@cached(): ttl must be a positive number of milliseconds, got {ttl}")
        _CACHE_META[ctor] = {"is_cached": True, "ttl": ttl}
        return ctor

    return wrap


def cache_key(prop_name: str):
    """Mirror of @CacheKey() — python has no property decorators on plain
    attributes, so the fact is declared explicitly:
    `cache_key("code")(MyEntity)` after the class body, or as a class
    decorator. Rare by design — the uuid is the default key."""

    def wrap(ctor):
        _CACHE_KEY_PROPS[ctor] = prop_name
        return ctor

    return wrap


def is_entity_cached(ctor) -> bool:
    meta = _CACHE_META.get(ctor)
    return bool(meta and meta.get("is_cached") is True)


def get_entity_cache_ttl(ctor) -> int | None:
    meta = _CACHE_META.get(ctor)
    return meta.get("ttl") if meta else None


def get_cache_key_property(ctor) -> str | None:
    return _CACHE_KEY_PROPS.get(ctor)
