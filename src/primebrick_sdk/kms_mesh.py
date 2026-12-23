"""
Mesh root custody — the python mirror of the TS KMS consumer chain
(feature-field-security-fle piece 1/10/11): the fleet mesh root lives in
RAM copies + the Redis rendezvous, never at-rest with the data; wrapping is
LOCAL with the mesh-resident root — KMS-service-down never stops custody ops.

Mirror inventory (doc receipts in the lane ledger, W-FLE.2):
- redis-mesh-root-store.ts → MeshRootStore (RAM window view)
- mesh-payload.ts → encode/decode_mesh_window (ext-json canonical + legacy)
- mesh-blob-format.ts → the frozen wrapped:v1 grammar
- internal-kms-provider.ts → InternalKmsProvider (wrap/unwrap gates)
- dek-custody.ts → MeshDekCustody (per-record DEK get-or-create)
- mesh-client-sync.ts → sync_mesh_from_infra (boot/hint pull)

Crypto anatomy inherited: AES-256-GCM, 12B random iv, 16B tag, ciphertext‖tag
contiguous — byte-exact the node-era assembly. wrap/unwrap carry NO AAD
(the reference binds nothing here — the key separation IS the binding).
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import weakref
from typing import Callable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from primebrick_core.ext_json import loads as ext_json_loads, dumps as ext_json_dumps

try:
    from primebrick_dal.field_write_path import FleKeyDestroyedError
except ImportError:  # sibling-dal resolution seam — same pattern as entity_meta
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[3] / "primebrick-v3-dal-py" / "src"))
    from primebrick_dal.field_write_path import FleKeyDestroyedError

IV_BYTES = 12
TAG_BYTES = 16
ROOT_BYTES = 32
DEK_BYTES = 32

# The rendezvous key — fleet-wide constant, pinned by the reference M2 live
# spec (`kms:mesh:*` survival scan). Consumers never hardcode their own.
KMS_MESH_RENDEZVOUS_KEY = "kms:mesh:root"

WRAPPED_BLOB_VERSION = "v1"


class WrappedBlobFormatError(Exception):
    """Input claims the `wrapped:` shape but violates the format grammar."""


class KmsOperationError(Exception):
    """A custody operation failed — generation absent from the window,
    integrity violation, or an operation the internal KMS never exposes."""


class FleCustodyUnsealedError(Exception):
    """Custody fail-closed violation — the durability chain is incomplete
    (no root in mesh, or anchor not yet sealed). Mirrors the reference
    codified FLE_CUSTODY_UNSEALED."""

    code = "FLE_CUSTODY_UNSEALED"


# FleKeyDestroyedError is NOT defined here — W-FLE.7 reunification: exactly
# one class exists in the python ecosystem, defined in the dal (the custody
# error home, mirror of crypto/field-key-custody.ts) and re-exported from
# this module (mirror of dek-custody.ts `export { FleKeyDestroyedError }`).
# The import at module top IS the re-export — consumers importing it from
# primebrick_sdk.kms_mesh keep working byte-identically, and isinstance now
# matches across the whole ecosystem. Before the reunification this module
# carried a twin definition and isinstance across the modules never matched.


# ── wrapped blob grammar (pure data — the frozen shape) ────────────────────

_BLOB_RE = re.compile(r"^wrapped:v1:(\d+):([A-Za-z0-9_-]+=*)$")


def parse_wrapped_blob(value: str) -> tuple[int, str]:
    """Parse a wrapped blob into (generation, payload) — raises
    WrappedBlobFormatError on malformed input."""
    match = _BLOB_RE.match(value)
    if match is None:
        raise WrappedBlobFormatError("not a v1 wrapped blob")
    generation = int(match.group(1))
    if generation < 1:
        raise WrappedBlobFormatError("generation must be a positive integer")
    return generation, match.group(2)


def build_wrapped_blob(generation: int, payload: str) -> str:
    if generation < 1:
        raise WrappedBlobFormatError("generation must be a positive integer")
    return f"wrapped:{WRAPPED_BLOB_VERSION}:{generation}:{payload}"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ── mesh rendezvous payload codec (ext-json canonical + legacy tolerance) ──


def encode_mesh_window(entries: dict[int, bytes]) -> str:
    """Encode the authoritative window — writer side (KMS). Every generation
    in-window travels; root material is base64-STANDARD (never base64url —
    the two alphabets live in the same payload family and drift is corrupt)."""
    if len(entries) == 0:
        raise ValueError("mesh window encode refused: an empty window is never a valid rendezvous")
    roots: dict[str, str] = {}
    current = 0
    for generation, material in entries.items():
        if len(material) != ROOT_BYTES:
            raise ValueError(f"mesh window encode refused: generation {generation} material is not 32 bytes")
        roots[str(generation)] = base64.b64encode(material).decode("ascii")
        if generation > current:
            current = generation
    return ext_json_dumps({"current_generation": current, "roots": roots})


def _normalize_generation(value: object) -> int:
    try:
        n = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        n = 0
    if n < 1:
        raise ValueError("mesh rendezvous corrupt: generation is not a positive integer")
    return n


def _decode_root(b64: object) -> bytes:
    try:
        root = base64.b64decode(b64 if isinstance(b64, str) else "")
    except Exception:
        root = b""
    if len(root) != ROOT_BYTES:
        raise ValueError("mesh rendezvous corrupt: root material is not 32 bytes")
    return root


def decode_mesh_window(raw: str) -> dict[int, bytes]:
    """Decode the rendezvous into the window map — reader side. Tolerant of
    the legacy single-generation shape; strict on corruption (a corrupt
    rendezvous is a fail-closed boot, never a guess)."""
    parsed = ext_json_loads(raw)
    window: dict[int, bytes] = {}
    roots = parsed.get("roots") if isinstance(parsed, dict) else None
    if isinstance(roots, dict):
        for generation_key, b64 in roots.items():
            generation = _normalize_generation(int(generation_key))
            window[generation] = _decode_root(b64)
        if len(window) == 0:
            raise ValueError("mesh rendezvous corrupt: canonical shape carries an empty window")
        return window
    # legacy single-generation shape — decodes as a one-entry window.
    if isinstance(parsed, dict) and isinstance(parsed.get("root_material_b64"), str) and parsed.get("generation") is not None:
        window[_normalize_generation(int(parsed["generation"]))] = _decode_root(parsed["root_material_b64"])
        return window
    raise ValueError("mesh rendezvous corrupt: neither canonical nor legacy shape recognized")


# ── the RAM-resident fleet mesh view ────────────────────────────────────────


class MeshRootStore:
    """Pure state holder — the truthful local view of the fleet mesh.
    Sync accessors by design: steady-state wrap/unwrap is a local memory
    operation, never a network round-trip."""

    def __init__(self) -> None:
        self._roots: dict[int, bytes] = {}
        self._sealed = False

    def current_generation(self) -> int | None:
        return max(self._roots.keys()) if self._roots else None

    def root_for(self, generation: int) -> bytes | None:
        return self._roots.get(generation)

    def anchor_sealed(self) -> bool:
        return self._sealed

    def adopt_root(self, generation: int, root_material: bytes) -> None:
        """Adopt root material — monotonic-additive; older generations stay
        in-window for unwraps of historical ciphertext."""
        self._roots[generation] = root_material

    def mark_anchor_sealed(self) -> None:
        """Flips exactly once per generation lifecycle — never back: unsealing
        would mean the durability chain broke, a platform-fatal operator
        procedure, not a runtime state."""
        self._sealed = True

    def window_generations(self) -> list[int]:
        return sorted(self._roots.keys())

    def replace_window(self, entries: dict[int, bytes]) -> None:
        """Authoritative window replacement (D9.13): the rendezvous payload
        IS the truth — generations absent from it are retired and die from
        RAM. Safe because retirement only happens when zero stale-generation
        live rows exist fleet-wide."""
        self._roots = dict(entries)


# ── the custody provider ────────────────────────────────────────────────────


class InternalKmsProvider:
    """The Primebrick internal KMS custody provider — python mirror.
    Never knows HOW the mesh store is backed — Redis/RAM mesh in production,
    in-memory doubles in tests. It only knows the contract."""

    def __init__(self, mesh: MeshRootStore) -> None:
        self._mesh = mesh

    def _require_sealed_root(self) -> tuple[int, bytes]:
        """The fail-closed WRITE gate — ciphertext birth requires the complete
        durability chain (root in mesh AND anchor sealed)."""
        generation, root = self._require_root()
        if not self._mesh.anchor_sealed():
            raise FleCustodyUnsealedError(
                "FLE custody unsealed: the anchor ceremony has not committed — writing ciphertext now would violate the key-durability law (keys die exactly when data dies)"
            )
        return generation, root

    def _require_root(self) -> tuple[int, bytes]:
        """Root presence only — the physical precondition of ANY custody op."""
        generation = self._mesh.current_generation()
        root = self._mesh.root_for(generation) if generation is not None else None
        if generation is None or root is None:
            raise FleCustodyUnsealedError(
                "FLE custody unavailable: no root key present in the memory-mesh — the platform is pre-genesis or the mesh lost coherence"
            )
        return generation, root

    def wrap(self, plaintext_key: bytes) -> str:
        """Wrap key material under the CURRENT generation root — fail-closed
        on the anchor seal (writes only, ratified asymmetry)."""
        generation, root = self._require_sealed_root()
        iv = os.urandom(IV_BYTES)
        ct_tag = AESGCM(root).encrypt(iv, plaintext_key, None)
        return build_wrapped_blob(generation, _b64url_encode(iv + ct_tag))

    def unwrap(self, wrapped_key: str) -> bytes:
        """Open a wrapped blob — gated on ROOT PRESENCE ONLY, never on the
        anchor seal (ratified F11.3 asymmetry: the fail-closed block is the
        write path; reading existing ciphertext with live keys violates no
        durability law). Any in-window generation opens."""
        self._require_root()
        generation, payload = parse_wrapped_blob(wrapped_key)
        root = self._mesh.root_for(generation)
        if root is None:
            raise KmsOperationError(
                f"root generation {generation} is not in the mesh window — retired or never existed; the blob is unopenable by design"
            )
        raw = _b64url_decode(payload)
        if len(raw) < IV_BYTES + TAG_BYTES:
            raise WrappedBlobFormatError("payload too short to be authentic")
        iv = raw[:IV_BYTES]
        ct_tag = raw[IV_BYTES:]
        try:
            return AESGCM(root).decrypt(iv, ct_tag, None)
        except (InvalidTag, ValueError) as exc:
            raise KmsOperationError("wrapped blob integrity violation — tampered or foreign") from exc

    def rotate_key(self) -> None:
        """Rotation is NEVER a direct call — it is a human ceremony by
        ratified arithmetic (the anchor rewrap requires the passphrase,
        which the system never knows)."""
        raise KmsOperationError(
            "rotateKey is not a direct operation of the internal KMS — root rotation is a human ceremony (piece 10 ratified): use the ceremony surface"
        )


# ── the per-record DEK custody port ─────────────────────────────────────────

_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


class MeshDekCustody:
    """Consumer-side implementation of the dal FieldKeyCustodyPort —
    python mirror of dek-custody.ts. The per-record DEK is born lazy at the
    first secured write: 32 bytes of entropy, wrapped with the mesh-resident
    root, stored in `<schema>.crypto_keys` — the plaintext DEK never persists
    anywhere. Resolution is get-or-create within the caller's transaction;
    concurrent first-writes race on the PRIMARY KEY: the loser re-reads the
    winner's wrapped DEK — one key per subject, always."""

    def __init__(self, mesh: MeshRootStore) -> None:
        self._provider = InternalKmsProvider(mesh)

    def resolve_dek(self, schema: str, subject: str, execute: Callable[[str, list], list]) -> bytes:
        """Get-or-create the subject's DEK. `execute` is the tx-scoped query
        channel of the in-flight write (sql, params) -> rows — implementations
        must use it for every custody read/write so atomicity holds."""
        if not _IDENTIFIER_RE.match(schema):
            raise ValueError(f"invalid schema identifier: {schema}")
        table = f'"{schema}".crypto_keys'

        found = execute(
            f"SELECT subject_id, wrapped_dek, destroyed_at FROM {table} WHERE subject_id = %s",
            [subject],
        )
        existing = found[0] if found else None
        if existing is not None:
            destroyed_at = existing[2] if not isinstance(existing, dict) else existing.get("destroyed_at")
            wrapped = existing[1] if not isinstance(existing, dict) else existing.get("wrapped_dek")
            if destroyed_at is not None:
                raise FleKeyDestroyedError(
                    f"crypto key for subject {subject} was destroyed — the data is erased by construction and custody never resurrects it"
                )
            if isinstance(wrapped, str):
                return self._provider.unwrap(wrapped)

        # Absent (or null-wrapped legacy row): mint fresh custody — 32B
        # entropy, mesh-root wrapped, inserted race-safe. The loser's re-read
        # observes the winner's row: exactly one DEK per subject, fleet-wide.
        dek = os.urandom(DEK_BYTES)
        wrapped = self._provider.wrap(dek)
        execute(
            f"INSERT INTO {table} (subject_id, wrapped_dek) VALUES (%s, %s) ON CONFLICT (subject_id) DO NOTHING",
            [subject, wrapped],
        )
        winner = execute(
            f"SELECT subject_id, wrapped_dek, destroyed_at FROM {table} WHERE subject_id = %s",
            [subject],
        )
        winner_row = winner[0] if winner else None
        if winner_row is not None:
            winner_wrapped = winner_row[1] if not isinstance(winner_row, dict) else winner_row.get("wrapped_dek")
            if isinstance(winner_wrapped, str):
                return self._provider.unwrap(winner_wrapped)
        raise RuntimeError(f"crypto key resolution for subject {subject} failed after insert — inconsistent custody state")


# ── boot/hint sync — pull the mesh rendezvous into the RAM store ────────────
#
# Collective-memory self-heal (python port of TS cf0b555, user directive
# 2026-12-21): when the rendezvous is gone but this process holds legitimate
# material in RAM, the sync republishes it — same material, byte-identical,
# NEVER minting. Guards, all mandatory:
#  1. anchor sealed — the durability chain was complete when the material
#     was adopted, so the material is legitimate custody, never minting;
#  2. RAM-current == max anchored generation — anti-regression: a stale
#     consumer (rotation hint lost) refuses, the fresh one heals;
#  3. SET NX — first writer wins atomically; concurrent healers race
#     harmlessly, everyone converges via window-replace on next sync.
# The per-store watchdog re-syncs every interval (default 30s, env override
# KMS_MESH_SELFHEAL_INTERVAL_MS): loss-while-alive heals within one interval
# instead of waiting for a hint that may never come.


_self_heal_watchdogs: weakref.WeakSet = weakref.WeakSet()


def _ensure_self_heal_watchdog(
    store: MeshRootStore,
    redis_get: Callable[[str], str | None],
    anchor_exists: Callable[[], bool],
    redis_set_nx: Callable[[str, str], bool] | None,
    max_anchor_generation: Callable[[], int | None] | None,
    self_heal_interval_ms: int | None,
) -> None:
    """One asyncio task per store, started on the first adoption with
    write-capable ports. The periodic re-sync IS the "first occasion" of the
    ratified anatomy. Without a running loop there is nothing the task can
    live on — the watchdog simply does not start (a later sync inside a loop
    remains free to start it: the store is registered only on success)."""
    if redis_set_nx is None or max_anchor_generation is None:
        return
    if store in _self_heal_watchdogs:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _self_heal_watchdogs.add(store)
    interval_ms = self_heal_interval_ms if self_heal_interval_ms is not None else int(os.environ.get("KMS_MESH_SELFHEAL_INTERVAL_MS", "30000"))

    async def _watchdog() -> None:
        while True:
            await asyncio.sleep(interval_ms / 1000.0)
            try:
                sync_mesh_from_infra(
                    store,
                    redis_get,
                    anchor_exists,
                    redis_set_nx=redis_set_nx,
                    max_anchor_generation=max_anchor_generation,
                    self_heal_interval_ms=self_heal_interval_ms,
                )
            except Exception:
                # fail-silent by design: a transient Redis/PG error must never
                # kill the watchdog — the next interval is the next occasion.
                pass

    loop.create_task(_watchdog())


def anchor_exists_pg(execute: Callable[[str, list], list]) -> bool:
    """Canonical PG-metadata anchor probe — mirror of anchorExistsPg. True when
    the anchor row exists (ceremony committed). Metadata-only — the query is
    an existence check, never key material."""
    rows = execute("SELECT 1 AS one FROM galahad.root_anchor LIMIT 1", [])
    return len(rows) > 0


def max_anchor_generation_pg(execute: Callable[[str, list], list]) -> int | None:
    """Canonical PG-metadata max-generation oracle — the anti-regression guard
    input. Metadata-only: generation numbers, never key material."""
    rows = execute("SELECT max(generation) AS max_gen FROM galahad.root_anchor", [])
    if not rows:
        return None
    row = rows[0]
    value = row.get("max_gen") if isinstance(row, dict) else row[0]
    return int(value) if value is not None else None


def sync_mesh_from_infra(
    store: MeshRootStore,
    redis_get: Callable[[str], str | None],
    anchor_exists: Callable[[], bool],
    *,
    redis_set_nx: Callable[[str, str], bool] | None = None,
    max_anchor_generation: Callable[[], int | None] | None = None,
    self_heal_interval_ms: int | None = None,
) -> dict:
    """Boot/hint sync — pull the mesh rendezvous into the RAM store and pin
    the custody-seal fact. Idempotent and monotonic: safe on every hint
    event. Consumers NEVER generate — a consumer finding an empty mesh
    observes "no root" and every custody operation fails closed.
    Window-replace semantics: the rendezvous IS the authoritative window.
    Keyword ports redis_set_nx/max_anchor_generation are optional — absent
    means read-only sync exactly as before the self-heal wave."""
    raw = redis_get(KMS_MESH_RENDEZVOUS_KEY)
    sealed = anchor_exists()
    if sealed:
        store.mark_anchor_sealed()
    if raw is None:
        ram_current = store.current_generation()
        if sealed and ram_current is not None and redis_set_nx is not None and max_anchor_generation is not None:
            anchored = max_anchor_generation()
            if anchored is not None and ram_current == anchored:
                window = {}
                for generation in store.window_generations():
                    material = store.root_for(generation)
                    if material is not None:
                        window[generation] = material
                won = redis_set_nx(KMS_MESH_RENDEZVOUS_KEY, encode_mesh_window(window))
                if won:
                    return {"action": "adopted", "generation": ram_current, "anchor_sealed": sealed}
        return {"action": "mesh-empty", "generation": None, "anchor_sealed": sealed}
    window = decode_mesh_window(raw)
    store.replace_window(window)
    current = max(window.keys()) if window else None
    _ensure_self_heal_watchdog(store, redis_get, anchor_exists, redis_set_nx, max_anchor_generation, self_heal_interval_ms)
    return {"action": "adopted", "generation": current, "anchor_sealed": sealed}
