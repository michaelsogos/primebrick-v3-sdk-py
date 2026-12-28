"""RedisCachePort — python port of primebrick-v3-sdk redis-cache-port.ts.
ext-json value serialization, SET PX ttl in milliseconds, del_by_prefix as
SCAN MATCH batched delete. The port owns no error policy — failures raise
to the wrapper, whose warns are the contract surface.
"""

from __future__ import annotations

from primebrick_core.ext_json import dumps, loads

from .wire_normalize import wire_normalize

__all__ = ["RedisCachePort"]


class RedisCachePort:
    def __init__(self, redis):
        self.redis = redis

    def get(self, key: str):
        raw = self.redis.get(key)
        if not raw:
            return None
        # redis-py answers bytes; ext-json parses str — iterating bytes
        # yields ints and the parser's char tests implode (empirical:
        # "'in <string>' requires string as left operand, not int")
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        return loads(raw)

    def set(self, key: str, value, ttl: int | None = None) -> None:
        raw = dumps(wire_normalize(value))
        if ttl and ttl > 0:
            self.redis.set(key, raw, px=ttl)
        else:
            self.redis.set(key, raw)

    def set_if_absent(self, key: str, value, ttl: int) -> bool:
        if not isinstance(ttl, (int, float)) or ttl <= 0:
            raise ValueError("set_if_absent requires a positive bounded ttl in milliseconds")
        result = self.redis.set(key, dumps(wire_normalize(value)), px=int(ttl), nx=True)
        return bool(result)

    def delete(self, key: str) -> None:
        self.redis.delete(key)

    def del_by_prefix(self, prefix: str) -> None:
        batch = []
        for key in self.redis.scan_iter(match=f"{prefix}*", count=100):
            batch.append(key)
            if len(batch) >= 100:
                self.redis.delete(*batch)
                batch = []
        if batch:
            self.redis.delete(*batch)

    def ping(self) -> bool:
        try:
            return bool(self.redis.ping())
        except Exception:
            return False
