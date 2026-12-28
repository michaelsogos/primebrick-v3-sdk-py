"""ConfigLoader — python port of the fabric config-resolution contract.

Contract measured by primebrick-v3-fabric-spec golden/config-resolution:
load once at startup into an in-memory cache, get() on the hot path with
zero DB hits, fail-closed vocabulary identical to the TS reference — the
error strings ARE the contract. The repository port is injected: the loader
never knows which DAL backs it.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Protocol


class ConfigRepositoryPort(Protocol):
    """Minimal port for reading config rows — same shape as the TS contract."""

    async def find_all(self) -> list[dict[str, Any]]:
        """Return all config rows as {"key": ..., "value": str | None}."""


class ConfigLoader:
    """Dictionary-style config loader backed by a config table.

    Load once at startup → cache in memory → get(key) on hot path.
    invalidate() forces a reload on next load() — the unit-level semantic
    the config.changed hot-reload builds on.
    """

    def __init__(self, repo: ConfigRepositoryPort) -> None:
        self._repo = repo
        self._cache: dict[str, str | None] | None = None

    async def load(self) -> dict[str, str | None]:
        """Load all config rows into the in-memory cache. Throws if the
        repository is unreachable — callers decide whether boot survives."""
        rows = await self._repo.find_all()
        self._cache = {}
        for row in rows:
            self._cache[row["key"]] = row.get("value")
        return dict(self._cache)

    def get(self, key: str) -> str | None:
        """Config value from cache — None if key missing or value null.
        Throws if load() has not been called."""
        if self._cache is None:
            raise RuntimeError("ConfigLoader.load() must be called before get()")
        return self._cache.get(key)

    def require(self, key: str) -> str:
        """Config value, throwing if missing, null or empty."""
        value = self.get(key)
        if value is None or value == "":
            raise RuntimeError(f"Missing required config key: {key}")
        return value

    def get_typed(self, key: str, converter: Callable[[str], Any]) -> Any:
        """Typed config value via converter — None if the key is missing."""
        value = self.get(key)
        if value is None:
            return None
        return converter(value)

    def require_typed(self, key: str, converter: Callable[[str], Any]) -> Any:
        """Typed config value, throwing if missing."""
        return converter(self.require(key))

    def get_all(self) -> dict[str, str | None]:
        """All config as a plain dict — null values preserved."""
        if self._cache is None:
            raise RuntimeError("ConfigLoader.load() must be called before getAll()")
        return dict(self._cache)

    def invalidate(self) -> None:
        """Drop the cache — the next read throws until load() runs again."""
        self._cache = None
