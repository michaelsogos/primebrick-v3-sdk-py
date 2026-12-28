"""primebrick_sdk.cache — the cache plane: best-effort Redis caching for
single-row entity reads, owned by the sdk exactly like the reference
(primebrick-v3-sdk/src/cache/) — the DAL is never involved.
"""

from .decorators import cache_key, cached, get_cache_key_property, get_entity_cache_ttl, is_entity_cached
from .etag import compute_etag, compute_version_etag, etag_matches, wrap_cache_entry
from .port import CacheKeyBuilder, CachePort
from .redis_port import RedisCachePort
from .cached_repository import with_cache
from .service_integration import (
    EntityCacheIntegration,
    cache_integration_for,
    get_cache_port,
)

__all__ = [
    "cached",
    "cache_key",
    "is_entity_cached",
    "get_entity_cache_ttl",
    "get_cache_key_property",
    "compute_etag",
    "compute_version_etag",
    "etag_matches",
    "wrap_cache_entry",
    "CacheKeyBuilder",
    "CachePort",
    "RedisCachePort",
    "with_cache",
    "EntityCacheIntegration",
    "cache_integration_for",
    "get_cache_port",
]
