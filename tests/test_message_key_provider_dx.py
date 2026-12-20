"""DX tests for the message-key-provider python unit — in-process edges only.
The derivation conformance is measured by the fabric harness; here we pin the
refresh robustness semantics conforming to the corrected TS reference
(primebrick-v3-sdk a4548e2 — atomic swap, null-material early return)."""

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))

from primebrick_sdk.message_key_provider import MessageKeyProvider  # noqa: E402

PART_A = "fixture-part-a"
MATERIAL_12 = {"generation": 2, "generations": {"1": "part-b-gen-1", "2": "part-b-gen-2"}}
MATERIAL_23 = {"generation": 3, "generations": {"2": "part-b-gen-2", "3": "part-b-gen-3"}}


class TestMessageKeyProviderRefreshRobustness(unittest.TestCase):
    def test_transient_null_material_never_wipes_valid_keys(self):
        """Fully deterministic oracle, mirror of the TS vitest spec: the reader
        provisions the vault on the first read, then answers null (PG restart,
        network blip, table locked mid-rotation). Valid keys must outlive the
        outage — the retained window spans days by design, a transient read
        failure must never interrupt service."""

        async def run():
            reads = {"n": 0}

            async def reader():
                reads["n"] += 1
                return MATERIAL_12 if reads["n"] == 1 else None

            provider = MessageKeyProvider(reader, PART_A, 60_000)
            await provider.refresh()
            self.assertIsNotNone(provider.key_for_generation(2))

            await provider.refresh()  # the transient outage — answers null
            self.assertIsNotNone(provider.key_for_generation(2))
            self.assertIsNotNone(provider.current_key())

        asyncio.run(run())

    def test_refresh_with_new_material_rotates_and_retires(self):
        """Non-vacuity control: a degenerate fix that never updates keys would
        pass the wipeout oracle. A refresh carrying rotated material MUST swap
        the current generation forward and retire generations no longer carried
        — exactly the golden scenario refresh-rotation-swaps-current semantics."""

        async def run():
            material = {"current": MATERIAL_12}

            async def reader():
                return material["current"]

            provider = MessageKeyProvider(reader, PART_A, 60_000)
            await provider.refresh()
            before = provider.current_key()
            self.assertEqual(before["generation"], 2)

            material["current"] = MATERIAL_23
            await provider.refresh()
            after = provider.current_key()
            self.assertEqual(after["generation"], 3)
            self.assertIsNotNone(provider.key_for_generation(2))  # retained window
            self.assertIsNone(provider.key_for_generation(1))  # retired

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
