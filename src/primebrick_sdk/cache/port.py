"""cache port — python port of primebrick-v3-sdk cache-port.ts: the CachePort
abstraction surface plus the CacheKeyBuilder. Key format is contract:
`dal:<table>:` prefix per entity, the row key from @cache_key prop, else
row.uuid, else the @Key column — null for non-entity-shaped rows, a throw
only when the class carries no key source at all.
"""

from __future__ import annotations

from typing import Any, Protocol

from .decorators import get_cache_key_property

__all__ = ["CachePort", "CacheKeyBuilder"]


class CachePort(Protocol):
    def get(self, key: str) -> Any: ...
    def set(self, key: str, value: Any, ttl: int | None = None) -> None: ...
    def set_if_absent(self, key: str, value: Any, ttl: int) -> bool: ...
    def delete(self, key: str) -> None: ...
    def del_by_prefix(self, prefix: str) -> None: ...
    def ping(self) -> bool: ...


def _entity_decl(cls):
    decl = getattr(cls, "__entity_decl__", None)
    if decl is None:
        raise TypeError(f"{getattr(cls, '__name__', cls)} carries no __entity_decl__ — the cache key builder reads entity facts from the declaration")
    return decl


class CacheKeyBuilder:
    """Mirror of cache-port.ts CacheKeyBuilder — the key identity is derived
    from the RESULT ROW, never from the finder input."""

    @staticmethod
    def for_entity(cls) -> str:
        decl = _entity_decl(cls)
        return f"dal:{decl.table}:"

    @staticmethod
    def for_row_from_meta(cls, row) -> str | None:
        decl = _entity_decl(cls)
        prefix = CacheKeyBuilder.for_entity(cls)

        cache_key_prop = get_cache_key_property(cls)
        if cache_key_prop and row.get(cache_key_prop) is not None:
            return f"{prefix}{row[cache_key_prop]}"

        if row.get("uuid") is not None:
            return f"{prefix}{row['uuid']}"

        key_col = next((c for c in decl.columns if getattr(c, "key", False)), None)
        if key_col is not None and row.get(key_col.name) is not None:
            return f"{prefix}{row[key_col.name]}"

        if not cache_key_prop and key_col is None:
            raise ValueError(
                f"Entity {cls.__name__} has no @cache_key property and no key column "
                "exposed on the declaration — cannot build cache key. Declare cache_key "
                "on the property to use as the cache key, or key() on the primary key."
            )

        return None
