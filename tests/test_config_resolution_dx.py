"""DX tests for the config-resolution python units — in-process edges only,
no broker. The wire behavior is measured by the fabric harness; here we pin
the fail-closed vocabulary and degradation semantics."""

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))

from primebrick_sdk.config_loader import ConfigLoader  # noqa: E402
from primebrick_sdk.shared_config import fetch_shared_config  # noqa: E402


class MemoryPort:
    def __init__(self, rows):
        self.rows = rows

    async def find_all(self):
        return self.rows


ROWS = [
    {"key": "present", "value": "yes"},
    {"key": "nullable", "value": None},
    {"key": "empty", "value": ""},
]


class TestConfigLoaderDx(unittest.TestCase):
    def load(self, rows=ROWS):
        loader = ConfigLoader(MemoryPort(rows))
        asyncio.run(loader.load())
        return loader

    def test_get_before_load_throws_exact_vocabulary(self):
        loader = ConfigLoader(MemoryPort([]))
        with self.assertRaises(RuntimeError) as ctx:
            loader.get("x")
        self.assertEqual(str(ctx.exception), "ConfigLoader.load() must be called before get()")

    def test_get_hit_null_missing(self):
        loader = self.load()
        self.assertEqual(loader.get("present"), "yes")
        self.assertIsNone(loader.get("nullable"))
        self.assertIsNone(loader.get("absent"))

    def test_require_rejects_missing_null_empty_identically(self):
        loader = self.load()
        for key in ("absent", "nullable", "empty"):
            with self.assertRaises(RuntimeError) as ctx:
                loader.require(key)
            self.assertEqual(str(ctx.exception), f"Missing required config key: {key}")
        self.assertEqual(loader.require("present"), "yes")

    def test_typed_converters(self):
        loader = self.load([{"key": "port", "value": "3042"}])
        self.assertEqual(loader.get_typed("port", int), 3042)
        self.assertIsNone(loader.get_typed("absent", int))
        self.assertEqual(loader.require_typed("port", int), 3042)

    def test_get_all_preserves_null_and_insertion_order(self):
        loader = self.load()
        all_cfg = loader.get_all()
        self.assertEqual(list(all_cfg.keys()), ["present", "nullable", "empty"])
        self.assertIsNone(all_cfg["nullable"])

    def test_invalidate_forces_reload_and_sees_new_rows(self):
        port = MemoryPort([{"key": "k", "value": "v1"}])
        loader = ConfigLoader(port)
        asyncio.run(loader.load())
        self.assertEqual(loader.get("k"), "v1")
        port.rows = [{"key": "k", "value": "v2"}]
        # cache is stale until invalidated — load-time snapshot semantics
        self.assertEqual(loader.get("k"), "v1")
        loader.invalidate()
        with self.assertRaises(RuntimeError):
            loader.get("k")
        asyncio.run(loader.load())
        self.assertEqual(loader.get("k"), "v2")


class ExplodingNats:
    """Any request raises — stands in for no-responders/timeout/undecodable."""

    def new_inbox(self):
        return "_INBOX.x"

    async def publish(self, *a, **k):
        raise RuntimeError("simulated wire failure")

    async def subscribe(self, *a, **k):
        raise RuntimeError("simulated wire failure")


class TestSharedConfigDx(unittest.TestCase):
    def test_fetch_tri_state_null_on_any_wire_failure(self):
        # TRI-STATE contract (reference shared-config.ts:204-242): failure is
        # None — silence — never an empty dict. `{}` is downloaded truth
        # ("the BE answered and carries nothing"), None is "nothing was ever
        # downloaded" — the consumer must distinguish the two states because
        # only the empty dict authorizes replacing the last known-good.
        result = asyncio.run(fetch_shared_config(ExplodingNats(), object()))
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
