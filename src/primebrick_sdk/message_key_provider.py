"""Message key provider — python port of the fabric split-key cache contract."""
import asyncio
import time
from typing import Awaitable, Callable

from primebrick_core.fabric_crypto import derive_message_key

MESSAGE_KEY_PART_A = "pb-mkroot-v1:8f3c2a91e47b4d06f1a593c7d28b4e05a6c1f902d7b3485e96a0c3d51f2e7b89"


class MessageKeyProvider:
    def __init__(self, reader: Callable[[], Awaitable[dict | None]], part_a: str = MESSAGE_KEY_PART_A, refresh_debounce_ms: int = 30_000):
        self._reader = reader
        self._part_a = part_a
        self._refresh_debounce_ms = refresh_debounce_ms
        self._keys: dict[int, bytes] = {}
        self._current_generation: int | None = None
        self._refresh_inflight = False
        self._last_refresh_at = 0.0

    def _refresh_reactive(self) -> None:
        if self._refresh_inflight:
            return
        now = time.time() * 1000
        if now - self._last_refresh_at < self._refresh_debounce_ms:
            return
        self._last_refresh_at = now
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._refresh_inflight = True

        async def run():
            try:
                await self.refresh()
            except Exception:
                pass
            finally:
                self._refresh_inflight = False

        loop.create_task(run())

    async def refresh(self) -> None:
        material = await self._reader()
        if not material:
            return
        next_keys: dict[int, bytes] = {}
        for gen, part_b in (material.get("generations") or {}).items():
            try:
                g = int(gen)
            except (TypeError, ValueError):
                continue
            if part_b:
                next_keys[g] = derive_message_key(self._part_a, part_b, g)
        self._keys = next_keys
        generation = material.get("generation")
        self._current_generation = generation if generation in next_keys else None

    def ready(self) -> bool:
        return self._current_generation is not None

    def current_key(self) -> dict | None:
        if self._current_generation is None:
            self._refresh_reactive()
            return None
        key = self._keys.get(self._current_generation)
        return {"key": key, "generation": self._current_generation} if key else None

    def key_for_generation(self, generation: int) -> bytes | None:
        key = self._keys.get(generation)
        if key is None:
            self._refresh_reactive()
        return key


_active_message_key_provider: MessageKeyProvider | None = None


def set_message_key_provider(provider: "MessageKeyProvider | None") -> None:
    """Process-level accessor — the ONE injection point the boot wiring and
    the harness share (mirror of the TypeScript reference singleton)."""
    global _active_message_key_provider
    _active_message_key_provider = provider


def get_message_key_provider() -> "MessageKeyProvider | None":
    return _active_message_key_provider
