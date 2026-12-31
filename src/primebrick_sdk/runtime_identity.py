"""runtime_identity — python port of the wave-4 boot-time credential holder
(arch-module-certification §11): the brick generates its runtime keypair
in-process at boot, enrolls against galahad over the governed plaintext
seam, and holds the resulting certificate in volatile memory — never
persisted, never traveling. The identity feeds the registration and
heartbeat signing: the certificate becomes the continuous credential of
the running service.

Self-heal doctrine (zero-instance): galahad may be down at cold boot —
enrollment never blocks boot and never raises; the loop retries with a
fixed cadence until the certificate lands, and re-enrolls when the mesh
rotates (the certificate is pinned to the mesh generation at issuance).
A typed rejection is a VERDICT, not a transient failure: the loop stops —
retrying would re-audit the same rejection forever, and the audit row in
galahad already says exactly why.

Mirror of primebrick-v3-sdk src/brick/runtime-identity.ts.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Callable

from .logger import logger
from .brick_enrollment import (
    generate_runtime_keypair,
    build_enrollment_request,
    enrollment_request,
)

ENROLL_RETRY_SECONDS = 15
MANIFEST_FILENAME = "brick-manifest.json"


def read_brick_manifest(cwd: str) -> dict[str, Any] | None:
    """Read the signed brick manifest from the artifact root — the SAME
    convention as the reference (process cwd is the service root in every
    deployment geometry). Returns None when the artifact is unsigned: an
    unsigned artifact simply never certifies — observe-mode by construction."""
    try:
        with open(os.path.join(cwd, MANIFEST_FILENAME), encoding="utf8") as fh:
            parsed = json.load(fh)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("brick"), dict):
            return None
        return parsed
    except Exception:
        return None


class RuntimeIdentityHolder:
    """Asyncio mirror of the reference holder. `current()` is None until the
    first successful enrollment; `reenroll()` drops the identity and retries
    (mesh rotation: re-certify the SAME boot key against the new generation);
    `stop()` is shutdown hygiene."""

    def __init__(self, manifest: dict[str, Any], nc: Any, module_tag: str) -> None:
        self._manifest = manifest
        self._nc = nc
        self._tag = module_tag
        self._identity: dict[str, Any] | None = None
        self._keypair: dict[str, Any] | None = None  # born once per boot — re-enrollment re-certifies the SAME key
        self._stopped = False
        self._in_flight = False
        self._task: asyncio.Task[None] | None = None

    def current(self) -> dict[str, Any] | None:
        return self._identity

    async def _attempt(self) -> None:
        if self._stopped or self._in_flight:
            return
        self._in_flight = True
        try:
            if self._keypair is None:
                self._keypair = generate_runtime_keypair()
            request = build_enrollment_request(self._manifest, self._keypair)
            response = await enrollment_request(request, self._nc, timeout_ms=10000)
            if response is None:
                logger.warn("enrollment unanswered — galahad unreachable, retrying in background", {"tags": ["core", "certification", self._tag]})
                self._schedule()
                return
            if not response.get("ok"):
                # typed rejection = verdict — the loop stops, the service runs
                # uncertified, the galahad audit row already says exactly why
                logger.error(f"enrollment rejected — the service runs uncertified: {response.get('error_code')}", {"tags": ["core", "certification", self._tag]})
                return
            certificate = response.get("certificate")
            # ext-json wire coherence: numeric fields may revive as bigint on
            # the TS side — python ints are unbounded, the canonical math is
            # integer-type-agnostic, so no normalization is needed here.
            self._identity = {"seed": self._keypair["seed"], "certificate": certificate}
            logger.done("brick runtime certificate enrolled — registration proof active", {"tags": ["core", "certification", self._tag]})
        except Exception as exc:
            logger.warn(f"enrollment attempt failed — retrying in background: {exc}", {"tags": ["core", "certification", self._tag]})
            self._schedule()
        finally:
            self._in_flight = False

    def _schedule(self) -> None:
        if self._stopped:
            return

        async def _later() -> None:
            await asyncio.sleep(ENROLL_RETRY_SECONDS)
            await self._attempt()

        self._task = asyncio.ensure_future(_later())

    def start(self) -> "RuntimeIdentityHolder":
        """Fire the first attempt in the background — never blocks boot."""
        self._task = asyncio.ensure_future(self._attempt())
        return self

    def reenroll(self) -> None:
        """Mesh rotation hook: the certificate pins the generation at
        issuance — re-certify the same boot key against the new generation."""
        self._identity = None
        asyncio.ensure_future(self._attempt())

    def stop(self) -> None:
        self._stopped = True
        if self._task is not None and not self._task.done():
            self._task.cancel()


def start_enrollment_loop(manifest: dict[str, Any], nc: Any, module_tag: str) -> RuntimeIdentityHolder:
    return RuntimeIdentityHolder(manifest, nc, module_tag).start()
