"""DX tests — mesh FLE collective-memory self-heal (R.49 port of TS cf0b555).

RED spec for the python port: before the implementation sync_mesh_from_infra
is a boot/hint pull only — no republication, no watchdog. The end-user
contract pinned here, in plain terms: when the redis rendezvous is lost, a
live service holding legitimate material republishes it byte-identical within
one watchdog interval — and a service that missed a rotation re-aligns its
window within one interval, never waiting for a hint that may never come.

Guards, all mandatory (mirror of the reference):
  1. anchor sealed — the durability chain was complete at adoption
  2. RAM-current == max anchored generation — anti-regression oracle: a stale
     consumer whose rotation hint was lost can never regress the mesh
  3. SET NX first-writer-wins — concurrent healers race harmlessly

stdlib unittest, in-memory ports — never a mock of the unit under test.
"""

import asyncio
import sys
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO.parent / "primebrick-v3-core-py" / "src"))

from primebrick_sdk.kms_mesh import (  # noqa: E402
    KMS_MESH_RENDEZVOUS_KEY,
    MeshRootStore,
    decode_mesh_window,
    encode_mesh_window,
    sync_mesh_from_infra,
)

GEN3 = bytes(range(32))
GEN2 = bytes(range(32, 64))
GEN1 = bytes(range(64, 96))


def make_store(window):
    store = MeshRootStore()
    for generation, material in window.items():
        store.adopt_root(generation, material)
    return store


class FakeRedis:
    """In-memory redis rendezvous double — SET NX semantics truthful."""

    def __init__(self, initial=None):
        self.data = dict(initial or {})
        self.set_nx_calls = []

    def get(self, key):
        return self.data.get(key)

    def set_nx(self, key, value):
        self.set_nx_calls.append((key, value))
        if key in self.data:
            return False
        self.data[key] = value
        return True


class TestSelfHealRepublication(unittest.TestCase):
    def test_lost_rendezvous_is_republished_byte_identical_when_all_guards_pass(self):
        window = {1: GEN1, 2: GEN2, 3: GEN3}
        store = make_store(window)
        redis = FakeRedis()  # rendezvous GONE
        outcome = sync_mesh_from_infra(
            store,
            redis.get,
            lambda: True,  # anchor sealed
            redis_set_nx=redis.set_nx,
            max_anchor_generation=lambda: 3,  # RAM-current == anchored — fresh consumer
        )
        self.assertEqual(outcome["action"], "adopted")
        self.assertEqual(outcome["generation"], 3)
        republished = redis.data.get(KMS_MESH_RENDEZVOUS_KEY)
        self.assertIsNotNone(republished, "the rendezvous must be republished")
        self.assertEqual(republished, encode_mesh_window(window), "byte-identical same-material republication")
        self.assertEqual(decode_mesh_window(republished), window)

    def test_never_republishes_when_anchor_not_sealed(self):
        store = make_store({3: GEN3})
        redis = FakeRedis()
        outcome = sync_mesh_from_infra(
            store, redis.get, lambda: False,
            redis_set_nx=redis.set_nx, max_anchor_generation=lambda: 3,
        )
        self.assertEqual(outcome["action"], "mesh-empty")
        self.assertEqual(redis.set_nx_calls, [], "unsealed custody must never republish")

    def test_never_republishes_when_ram_empty(self):
        store = make_store({})
        redis = FakeRedis()
        outcome = sync_mesh_from_infra(
            store, redis.get, lambda: True,
            redis_set_nx=redis.set_nx, max_anchor_generation=lambda: 3,
        )
        self.assertEqual(outcome["action"], "mesh-empty")
        self.assertEqual(redis.set_nx_calls, [], "nothing in RAM — nothing legitimate to republish")

    def test_anti_regression_stale_consumer_never_republishes(self):
        """The walking-dead guard: RAM holds generation 2 but PG anchored 3 —
        this consumer missed the rotation (hint lost). Republication would
        regress the mesh to a retired window: refused by construction."""
        store = make_store({1: GEN1, 2: GEN2})
        redis = FakeRedis()
        outcome = sync_mesh_from_infra(
            store, redis.get, lambda: True,
            redis_set_nx=redis.set_nx, max_anchor_generation=lambda: 3,
        )
        self.assertEqual(outcome["action"], "mesh-empty")
        self.assertEqual(redis.set_nx_calls, [], "stale consumer must never regress the mesh")

    def test_set_nx_race_loss_is_harmless_mesh_empty(self):
        store = make_store({3: GEN3})

        def losing_set_nx(key, value):
            return False  # another healer always wins the race

        outcome = sync_mesh_from_infra(
            store, FakeRedis().get, lambda: True,
            redis_set_nx=losing_set_nx, max_anchor_generation=lambda: 3,
        )
        self.assertEqual(outcome["action"], "mesh-empty", "a lost race never claims adoption")

    def test_readonly_sync_without_selfheal_ports_unchanged(self):
        """Backward compatibility: consumers wiring no write ports observe
        read-only sync exactly as before the wave — never an error."""
        store = make_store({3: GEN3})
        redis = FakeRedis()
        outcome = sync_mesh_from_infra(store, redis.get, lambda: True)
        self.assertEqual(outcome["action"], "mesh-empty")

    def test_normal_adoption_still_replaces_window(self):
        """The pre-existing contract is untouched: a present rendezvous adopts
        authoritative window-replace, retiring generations absent from it."""
        store = make_store({1: GEN1, 2: GEN2})
        authoritative = encode_mesh_window({2: GEN2, 3: GEN3})
        redis = FakeRedis({KMS_MESH_RENDEZVOUS_KEY: authoritative})
        outcome = sync_mesh_from_infra(store, redis.get, lambda: True)
        self.assertEqual(outcome["action"], "adopted")
        self.assertEqual(outcome["generation"], 3)
        self.assertEqual(store.window_generations(), [2, 3], "retirement converges by replace")


class TestSelfHealWatchdog(unittest.IsolatedAsyncioTestCase):
    async def test_watchdog_recovers_lost_rendezvous_within_one_interval(self):
        """The end-user result, compressed: the rendezvous disappears WHILE
        the service is alive — the periodic re-sync republishes it within one
        watchdog interval, without any hint, boot, or human hand."""
        window = {3: GEN3}
        store = make_store(window)
        redis = FakeRedis({KMS_MESH_RENDEZVOUS_KEY: encode_mesh_window(window)})
        outcome = sync_mesh_from_infra(
            store, redis.get, lambda: True,
            redis_set_nx=redis.set_nx, max_anchor_generation=lambda: 3,
            self_heal_interval_ms=50,
        )
        self.assertEqual(outcome["action"], "adopted")
        # the loss event — nobody tells anyone
        redis.data.pop(KMS_MESH_RENDEZVOUS_KEY)
        await asyncio.sleep(0.2)
        republished = redis.data.get(KMS_MESH_RENDEZVOUS_KEY)
        self.assertIsNotNone(republished, "watchdog must republish the lost rendezvous within one interval")
        self.assertEqual(decode_mesh_window(republished), window)

    async def test_watchdog_realigns_a_stale_window_within_one_interval(self):
        """The rotation-miss heal: the service window is stale (gen 2) while
        the fleet moved on (gen 3 in the rendezvous) — the periodic re-sync
        converges RAM within one interval, never waiting for the lost hint."""
        store = make_store({2: GEN2})
        fleet_window = {2: GEN2, 3: GEN3}
        redis = FakeRedis({KMS_MESH_RENDEZVOUS_KEY: encode_mesh_window({2: GEN2})})
        sync_mesh_from_infra(
            store, redis.get, lambda: True,
            redis_set_nx=redis.set_nx, max_anchor_generation=lambda: 2,
            self_heal_interval_ms=50,
        )
        # the fleet rotates while this service misses every hint
        redis.data[KMS_MESH_RENDEZVOUS_KEY] = encode_mesh_window(fleet_window)
        await asyncio.sleep(0.2)
        self.assertEqual(store.window_generations(), [2, 3], "stale RAM must converge to the fleet window")
        self.assertEqual(store.current_generation(), 3)


if __name__ == "__main__":
    unittest.main()
