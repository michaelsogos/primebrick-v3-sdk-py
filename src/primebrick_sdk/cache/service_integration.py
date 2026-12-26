"""service integration — the cache plane inside the python entity service.

Why this module exists (the python architectural divergence, ledgered in
arch-polyglot-python-microservices.md W-CACHE.2): the TS reference never
integrates the cache inside the entity service — it wraps the Repository
the service reads through (withCache at the dal gateway), because the TS
service composes its reads BY CALLING the repository finders. The python
service composes inline instead (fused SQL in entity_service.get/list —
the architecture the python lane owns) — there is no repository seam for
the reads to flow through. The cache participation therefore enters the
service the way every behavioral plane enters it: construction-injected
port, exactly like fle_custody and event_port. The DAL never imports this
module — the composition wires it (sdk/brick side), the service consumes
the small adapter protocol and nothing else.

The semantics are NOT reimplemented here: populate/invalidate/conflict-evict
are the same operations the with_cache wrapper performs, sharing the one
implementation so the byte-exact oracle contract (golden/cache-runtime,
8/8) binds both consumers identically.

  - populate: after a single-row read composes — fire-and-forget set,
    key derived from the RESULT ROW, entry pre-decrypt (the caller wires
    the call before the decrypt edge — ciphertext at rest in redis, never
    plaintext);
  - invalidate: after a successful write — prefix delete, redis errors
    swallowed as warn, the caller never sees a cache failure;
  - conflict-evict: a failed guarded write (ERR01/ERR03) proves the cached
    row stale — surgical single-key delete when the uuid is known, prefix
    fallback otherwise; best-effort, then the original exception rethrows.
"""

from __future__ import annotations

from .decorators import get_entity_cache_ttl, is_entity_cached
from .etag import wrap_cache_entry
from .port import CacheKeyBuilder

__all__ = [
    "EntityCacheIntegration",
    "cache_integration_for",
    "get_cache_port",
    "populate_cache_row",
    "invalidate_cache_prefix",
]


def _warn(logger, message: str) -> None:
    if logger is not None and hasattr(logger, "warn"):
        logger.warn(message)


def _entity_name(cls) -> str:
    return getattr(cls, "__name__", str(cls))


# ─── shared primitives — the ONE implementation wrapper and service share ───


def populate_cache_row(cls, row, port, logger=None) -> None:
    """The miss-path populate — fire-and-forget semantics of
    cached-repository.ts:157-167: set errors land in the warns channel,
    never in the caller. Non-entity-shaped rows skip silently."""
    if not row:
        return
    try:
        key = CacheKeyBuilder.for_row_from_meta(cls, row)
        if key is None:
            return  # non-entity-shaped row → skip cache silently
        entry = wrap_cache_entry(row)
        try:
            port.set(key, entry, get_entity_cache_ttl(cls))
        except Exception as e:
            _warn(logger, f"[cache] set failed for {_entity_name(cls)}: {e}")
    except Exception as e:
        _warn(logger, f"[cache] key build failed for {_entity_name(cls)}: {e}")


def invalidate_cache_prefix(cls, port, logger=None) -> None:
    """The post-write prefix invalidation — best-effort, warn-only failure
    (cached-repository.ts:113-121 verbatim semantics)."""
    try:
        port.del_by_prefix(CacheKeyBuilder.for_entity(cls))
    except Exception as e:
        _warn(logger, f"[cache] invalidate failed for {_entity_name(cls)}: {e}")


def evict_cache_on_conflict(cls, uuid_value, port, logger=None) -> None:
    """Surgical self-heal after a failed guarded write — single-key delete
    when the uuid is known, prefix fallback otherwise
    (cached-repository.ts:223-242 verbatim semantics)."""
    try:
        if isinstance(uuid_value, str):
            port.delete(f"{CacheKeyBuilder.for_entity(cls)}{uuid_value}")
        else:
            port.del_by_prefix(CacheKeyBuilder.for_entity(cls))
    except Exception as cache_err:
        _warn(logger, f"[cache] conflict-evict failed for {_entity_name(cls)}: {cache_err}")


def conflict_error_code(exc) -> str | None:
    """The guarded-write conflict vocabulary — ERR01 (someone else wrote)
    ERR03 (the row vanished); psycopg carries pg-raised sqlstate on the
    exception, never a `.code` (measured W-CACHE.1)."""
    return (
        getattr(exc, "code", None)
        or getattr(type(exc), "code", None)
        or getattr(exc, "sqlstate", None)
    )


# ─── the lazy port holder — mirror of cache-port-holder.ts ─────────────────

_port_memo = {}
_PORT_ABSENT = object()


def get_cache_port():
    """The process cache port — a RedisCachePort over the one redis client
    singleton (redis_client.py: the cache plane consumes the same client the
    mesh rendezvous uses, never a second connection). None when redis was
    never wired in this process — the cache is a feature, not a requirement:
    every consumer degrades to pass-through. Memoized per client identity —
    a client swap (tests) rewraps, an absent client costs one attribute read.
    """
    from ..redis_client import get_redis_client

    client = get_redis_client()
    if client is None:
        return None
    if client not in _port_memo:
        from .redis_port import RedisCachePort

        _port_memo[client] = RedisCachePort(client)
    return _port_memo[client]


# ─── the per-service adapter ────────────────────────────────────────────────


class EntityCacheIntegration:
    """The construction-injected cache port the entity service consumes.
    Carries only runtime facts — the class-keyed decoration facts (cached?
    ttl?) are resolved at factory time and never re-consulted; the runtime
    operations need the row alone. Method semantics are the shared primitives
    above — the same operations the with_cache wrapper performs."""

    def __init__(self, cls, port, logger=None):
        self._cls = cls
        self._port = port
        self._logger = logger

    def populate(self, row) -> None:
        populate_cache_row(self._cls, row, self._port, self._logger)

    def invalidate(self) -> None:
        invalidate_cache_prefix(self._cls, self._port, self._logger)

    def conflict_evict(self, exc, uuid_value=None) -> None:
        """The failed-guarded-write self-heal — evicts only when the exception
        carries the conflict vocabulary; any other exception passes through
        untouched. Never raises."""
        if conflict_error_code(exc) not in ("ERR01", "ERR03"):
            return
        evict_cache_on_conflict(self._cls, uuid_value, self._port, self._logger)


def cache_integration_for(cls, logger=None):
    """The composition-time factory — the brick author's wiring line:
    `cache_integration=cache_integration_for(TestItemEntity)` inside the
    make_entity_service composition, exactly like fle_custody=mesh_custody().

    Returns None — zero-cost absence, the service never changes behavior —
    when the entity class was never marked @cached (the OPT-IN ratified
    contract: undecorated entities pass through untouched) or when redis
    was never wired in the process (best-effort degradation)."""
    if not is_entity_cached(cls):
        return None
    port = get_cache_port()
    if port is None:
        return None
    if logger is None:
        try:
            from ..logger import logger as sdk_logger

            logger = sdk_logger
        except Exception:
            logger = None
    return EntityCacheIntegration(cls, port, logger)
