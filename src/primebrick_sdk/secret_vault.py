"""SecretVaultReader — python port of the direct-DAL vault read contract.

Driver note: psycopg paramstyle is `%s` — a mechanical driver-level rendering of
the same positional parameter contract (`$n` in the TS reference). The semantic
statement shape, parameter order and outcomes are the measured contract.

Consumer services read the vault through direct DAL — never over NATS. The
writer rotation engine is BE-owned and out of scope for consumer SDKs: rows
older than the retention window no longer exist, so everything present
belongs to the live key window and readers need no policy knowledge.
"""
import re

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .kms_mesh import parse_wrapped_blob, WrappedBlobFormatError

_SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
TABLE = "secret_vault_generations"
_WRAP_PREFIX = "wrapped:v1:"
_IV_BYTES = 12
_TAG_BYTES = 16


class VaultUnwrapUnavailableError(Exception):
    """Custody fail-closed violation (wave-5, FLE piece-11 ratified) — python
    mirror of the TS reference class. A wrapped row cannot be opened: the mesh
    root generation that sealed it is absent from the local RAM view (never
    synced, retired, or the reader was wired without a mesh store at all).
    Machine-readable by class, never silent: consumers stay unavailable and
    retry, never fall back to treating the wrapped blob as key material."""


def _b64url_decode(text: str) -> bytes:
    import base64

    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


async def _unwrap_material_with_mesh(mesh_store, stored: str) -> str:
    """Open one self-describing blob through the mesh RAM view — the exact
    mirror of the TS reference helper: only the blob's own generation root is
    required, never the current generation. Fail-closed typed, never garbage."""
    try:
        generation, payload = parse_wrapped_blob(stored)
    except WrappedBlobFormatError as exc:
        raise VaultUnwrapUnavailableError(f"VAULT_UNWRAP_UNAVAILABLE: malformed wrapped blob in vault row: {exc}") from exc
    root = mesh_store.root_for(generation)
    if root is None:
        raise VaultUnwrapUnavailableError(
            f"VAULT_UNWRAP_UNAVAILABLE: mesh root generation {generation} absent from the local RAM view — sync missing or generation retired"
        )
    raw = _b64url_decode(payload)
    if len(raw) < _IV_BYTES + _TAG_BYTES:
        raise VaultUnwrapUnavailableError("VAULT_UNWRAP_UNAVAILABLE: wrapped payload too short to be authentic")
    iv = raw[:_IV_BYTES]
    ct_tag = raw[_IV_BYTES:]
    try:
        return AESGCM(root).decrypt(iv, ct_tag, None).decode("utf-8")
    except Exception as exc:
        raise VaultUnwrapUnavailableError(
            f"VAULT_UNWRAP_UNAVAILABLE: GCM authentication failed on vault row sealed by mesh generation {generation}"
        ) from exc


class SecretVaultReader:
    """Read-only access to vault generations. `pool` is structural: any object
    with an async `query(text, params)` returning a row-dict sequence — the
    owning DAL supplies it, this module never opens connections."""

    def __init__(self, pool, schema: str, mesh_store=None):
        if not _SCHEMA_RE.match(schema):
            raise ValueError(f'SECRET_VAULT_SCHEMA_INVALID: "{schema}" is not a safe SQL identifier')
        self._pool = pool
        self._mesh_store = mesh_store
        self._qualified_table = f"{schema}.{TABLE}"

    async def read_generations(self, scope: str, name: str) -> dict | None:
        rows = await self._pool.query(
            f"SELECT generation, material FROM {self._qualified_table}\n"
            "       WHERE scope = %s AND name = %s\n"
            "       ORDER BY generation DESC",
            [scope, name],
        )
        if not rows:
            return None
        # wave-5 custody: rows are self-describing per record — wrapped:v1 blobs
        # open through the wired mesh RAM view, raw rows pass through unchanged
        # (graduation window tolerance), exactly like the TS reference.
        generations = {}
        for row in rows:
            stored = str(row["material"])
            if stored.startswith(_WRAP_PREFIX):
                if self._mesh_store is None:
                    raise VaultUnwrapUnavailableError(
                        f"VAULT_UNWRAP_UNAVAILABLE: wrapped vault rows present for {scope}/{name} but the reader has no mesh store wired — custody configuration defect"
                    )
                generations[str(int(row["generation"]))] = await _unwrap_material_with_mesh(self._mesh_store, stored)
            else:
                generations[str(int(row["generation"]))] = stored
        return {
            "generation": int(rows[0]["generation"]),
            "generations": generations,
        }
