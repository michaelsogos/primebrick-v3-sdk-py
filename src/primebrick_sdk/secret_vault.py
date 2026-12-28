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

_SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
TABLE = "secret_vault_generations"


class SecretVaultReader:
    """Read-only access to vault generations. `pool` is structural: any object
    with an async `query(text, params)` returning a row-dict sequence — the
    owning DAL supplies it, this module never opens connections."""

    def __init__(self, pool, schema: str):
        if not _SCHEMA_RE.match(schema):
            raise ValueError(f'SECRET_VAULT_SCHEMA_INVALID: "{schema}" is not a safe SQL identifier')
        self._pool = pool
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
        generations = {}
        for row in rows:
            generations[str(int(row["generation"]))] = str(row["material"])
        return {
            "generation": int(rows[0]["generation"]),
            "generations": generations,
        }
