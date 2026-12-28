"""with_cache — python port of primebrick-v3-sdk cached-repository.ts, the
higher-order wrapper adding best-effort Redis caching to a DAL Repository.
Mirror discipline: the behavior contract is ported byte-exact; the text of
the reference docstring below is the authoritative semantics.

Contract (critical, cached-repository.ts:13-41):
 1. Writes go to the DB first, always. Cache invalidation happens after a
    successful DB write, swallowing Redis errors as warn — the caller never
    sees a cache error.
 2. Reads fall through on any cache failure — port.get throws → warn + DB;
    miss → DB; port.set after a miss is fire-and-forget.
 3. The cache key derives from the RESULT ROW. find_by_uuid can try the
    cache before the DB (the input IS the uuid) when the key property is
    uuid; find_by_id/find always go DB-first.

Only entities marked @cached are cached; other entities pass through.
Only single-row finders are cached — find_all/find_by_page NEVER
(high-cardinality keys, memory bomb risk, stale-on-write window).
`add` never invalidates: an INSERT creates a row that was never cached.
"""

from __future__ import annotations

from .decorators import get_cache_key_property, is_entity_cached
from .port import CacheKeyBuilder
from .service_integration import (
    conflict_error_code,
    evict_cache_on_conflict,
    invalidate_cache_prefix,
    populate_cache_row,
)

__all__ = ["with_cache"]


def _warn(logger, message: str) -> None:
    if logger is not None and hasattr(logger, "warn"):
        logger.warn(message)


def _entity_name(cls) -> str:
    return getattr(cls, "__name__", str(cls))


def with_cache(repo, port, logger=None):
    """Wrap a Repository with best-effort Redis caching. Returns the same
    instance with the single-row finders and the write methods overridden
    (monkeypatch mirror — the reference rebinds repo methods in place)."""
    orig = {
        "find_by_id": repo.find_by_id,
        "find_by_uuid": repo.find_by_uuid,
        "find": repo.find,
        "add": repo.add,
        "update": repo.update,
        "delete": repo.delete,
        "restore": repo.restore,
        "hard_delete": repo.hard_delete,
        "update_many": repo.update_many,
    }

    # ─── reads ───────────────────────────────────────────────────────────

    def _populate_after_db(row, cls):
        """Shared miss path — the one implementation lives in
        service_integration.populate_cache_row (cached-repository.ts:157-167
        verbatim semantics), shared with the entity-service integration."""
        populate_cache_row(cls, row, port, logger)

    def find_by_id(cls, id_value, opts=None, **kwargs):
        if not is_entity_cached(cls):
            return orig["find_by_id"](cls, id_value, opts, **kwargs)
        row = orig["find_by_id"](cls, id_value, opts, **kwargs)
        _populate_after_db(row, cls)
        return row

    def find_by_uuid(cls, uuid_value, opts=None, **kwargs):
        if not is_entity_cached(cls):
            return orig["find_by_uuid"](cls, uuid_value, opts, **kwargs)
        cache_key_prop = get_cache_key_property(cls)
        # pre-DB cache lookup ONLY when the cache key is the uuid property
        # (the input) — an explicit cache_key on another field degrades to
        # DB-first exactly like find_by_id (cached-repository.ts:138-141).
        if not cache_key_prop or cache_key_prop == "uuid":
            key = f"{CacheKeyBuilder.for_entity(cls)}{uuid_value}"
            try:
                cached = port.get(key)
                if cached is not None:
                    # unwrap CacheEntry — callers see the raw row verbatim,
                    # degraded types included (the contract); legacy raw
                    # entries pass through (cached-repository.ts:145-150).
                    if isinstance(cached, dict) and "data" in cached and "etag" in cached:
                        return cached["data"]
                    return cached
            except Exception as e:
                _warn(logger, f"[cache] get failed for {_entity_name(cls)} uuid={uuid_value}: {e}")
        row = orig["find_by_uuid"](cls, uuid_value, opts, **kwargs)
        _populate_after_db(row, cls)
        return row

    def find(cls, fields=None, opts=None, **kwargs):
        if not is_entity_cached(cls):
            return orig["find"](cls, fields, opts, **kwargs)
        row = orig["find"](cls, fields, opts, **kwargs)
        _populate_after_db(row, cls)
        return row

    # ─── writes — invalidate AFTER successful DB write ───────────────────

    def invalidate(cls):
        if not is_entity_cached(cls):
            return
        invalidate_cache_prefix(cls, port, logger)

    def _wrap_write(name):
        fn = orig[name]

        def wrapped(cls, *args, **kwargs):
            try:
                result = fn(cls, *args, **kwargs)
                invalidate(cls)
                return result
            except Exception as e:
                # A failed guarded write proves the cached row is stale:
                # ERR01 = someone else wrote after our read, ERR03 = the row
                # vanished. Evicting is always safe — self-heals staleness
                # from out-of-band writes bypassing invalidation. Surgical
                # key delete when the match carries the uuid; prefix fallback
                # otherwise. Best-effort, then rethrow
                # (cached-repository.ts:223-242 verbatim).
                code = conflict_error_code(e)
                if code in ("ERR01", "ERR03") and is_entity_cached(cls):
                    match = args[0] if args else None
                    uuid_value = match["uuid"] if isinstance(match, dict) and isinstance(match.get("uuid"), str) else None
                    evict_cache_on_conflict(cls, uuid_value, port, logger)
                raise

        return wrapped

    repo.find_by_id = find_by_id
    repo.find_by_uuid = find_by_uuid
    repo.find = find
    # write methods that invalidate the entity prefix after success —
    # `add` is NOT included: an INSERT creates a row that was never cached
    # and does not modify any existing cached row
    # (cached-repository.ts:204-215).
    for name in ("update", "delete", "restore", "hard_delete", "update_many"):
        setattr(repo, name, _wrap_write(name))

    return repo
