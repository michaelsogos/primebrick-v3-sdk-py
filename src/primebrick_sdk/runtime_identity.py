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
    runtime_keypair_from_seed,
    build_enrollment_request,
    enrollment_request,
)

ENROLL_RETRY_SECONDS = 15
MANIFEST_FILENAME = "brick-manifest.json"

# ─── wave-6 private-volume persistence (mirror of the TS reference) ─────
# The ratified custody doctrine (arch-module-certification §2.6): the runtime
# private key "vive SOLO nel volume di deployment di quella installazione".
# The volume is per-module-per-installation (replicas share it) and the
# machinery mounts it at the fixed path below; bricks born outside the
# machinery degrade to the pre-wave ephemeral behavior, loud, never fatal.

BRICK_STATE_DIR_DEFAULT = "/var/lib/primebrick/brick-state"
IDENTITY_FILENAME = "runtime-identity.json"


def _b64url_encode(raw: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(raw).decode("ascii")


def _b64url_decode(text: str) -> bytes:
    import base64

    return base64.urlsafe_b64decode(text)


def _parse_identity_file(raw: str) -> tuple[bytes | None, str | None]:
    """Returns (seed, module_code) when valid, (None, None) otherwise."""
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or parsed.get("version") != 1:
            return None, None
        seed_text = parsed.get("seed_base64url")
        if not isinstance(seed_text, str):
            return None, None
        seed = _b64url_decode(seed_text)
        if len(seed) != 32:
            return None, None
        module_code = parsed.get("module_code")
        return seed, module_code if isinstance(module_code, str) else None
    except Exception:
        return None, None


def _persist_identity_file(path: str, content: str, overwrite: bool) -> str:
    """Atomic write — temp + fsync + hard-link. The link is the atomic
    create-or-fail primitive: the first writer wins, concurrent first-boot
    replicas adopt the winner's file. Returns written/lost-race/failed."""
    import secrets

    temp = f"{path}.tmp.{secrets.token_hex(6)}"
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, content.encode("utf8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(temp, 0o600)
        if overwrite:
            os.replace(temp, path)
            return "written"
        try:
            os.link(temp, path)
            os.unlink(temp)
            return "written"
        except FileExistsError:
            os.unlink(temp)
            return "lost-race"
    except Exception:
        try:
            os.unlink(temp)
        except Exception:
            pass
        return "failed"


def load_or_generate_runtime_keypair(state_dir: str | None = None, module_code: str | None = None) -> dict[str, Any]:
    """Load the persisted runtime identity from the brick private volume, or
    generate and persist it on first boot. Never raises: any filesystem
    failure degrades to the ephemeral pre-wave behavior with a loud log —
    the brick still certifies, it just forgets who it is at every boot.
    Mirror of loadOrGenerateRuntimeKeypair in the TS reference."""
    state_dir = state_dir or os.environ.get("PRIMEBRICK_BRICK_STATE_DIR") or BRICK_STATE_DIR_DEFAULT
    path = os.path.join(state_dir, IDENTITY_FILENAME)

    overwrite_corrupt = False
    if os.path.exists(path):
        try:
            with open(path, encoding="utf8") as fh:
                seed, file_module = _parse_identity_file(fh.read())
            if seed is not None:
                if module_code is not None and file_module is not None and file_module != module_code:
                    # a valid identity of a DIFFERENT module: the volume is
                    # miswired — never adopt another module's identity, never
                    # overwrite it. Ephemeral + loud is the fail-closed answer.
                    logger.error(
                        "brick-state volume carries a foreign module identity — miswired volume, running ephemeral",
                        {"tags": ["core", "certification"], "error": f"volume has '{file_module}', this brick is '{module_code}'"},
                    )
                    kp = generate_runtime_keypair()
                    kp["persistence"] = "ephemeral-fallback"
                    return kp
                adopted = runtime_keypair_from_seed(seed)
                adopted["persistence"] = "adopted-existing"
                return adopted
            overwrite_corrupt = True
            logger.warn(
                "brick-state identity file corrupt — regenerating (the previous identity is lost)",
                {"tags": ["core", "certification"]},
            )
        except Exception:
            overwrite_corrupt = True

    fresh = generate_runtime_keypair()
    content = json.dumps(
        {
            "version": 1,
            "module_code": module_code,
            "seed_base64url": _b64url_encode(fresh["seed"]),
            "public_key_spki_base64": fresh["public_key_spki_base64"],
            "key_fingerprint": fresh["fingerprint"],
            "created_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        },
        indent=2,
    )
    try:
        os.makedirs(state_dir, exist_ok=True)
        outcome = _persist_identity_file(path, content, overwrite_corrupt)
        if outcome == "written":
            fresh["persistence"] = "generated-fresh"
            return fresh
        if outcome == "lost-race":
            # a concurrent first-boot replica won — adopt the winner's
            # identity: replicas of one module ARE one identity.
            try:
                with open(path, encoding="utf8") as fh:
                    seed, _ = _parse_identity_file(fh.read())
                if seed is not None:
                    adopted = runtime_keypair_from_seed(seed)
                    adopted["persistence"] = "adopted-existing"
                    return adopted
            except Exception:
                pass
    except Exception:
        pass
    logger.warn(
        "brick-state volume unavailable or unwritable — runtime identity is EPHEMERAL this boot (pre-wave-6 behavior)",
        {"tags": ["core", "certification"]},
    )
    fresh["persistence"] = "ephemeral-fallback"
    return fresh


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
            # wave-6: the keypair persists in the brick private volume — the
            # SAME identity across boots, adopted by every replica of the
            # module. The volume is the custody boundary; absent, the identity
            # is ephemeral (pre-wave behavior) and the log says so, loudly.
            if self._keypair is None:
                module_code = (self._manifest.get("brick") or {}).get("code")
                self._keypair = load_or_generate_runtime_keypair(module_code=module_code)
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
