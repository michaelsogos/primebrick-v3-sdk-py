"""brick_enrollment — python port of the wave-3/4 module-certification
machinery (arch-module-certification §9/§11), contract measured by
primebrick-v3-fabric-spec golden/brick-certification.

The anatomy (ratified Q1=B 2026-12-30): the brick generates its own runtime
keypair in-process — the private key NEVER moves. Only public data travels:
the signed brick manifest, the runtime public key, and the certificate the
KMS issues after proof. The bootstrap channel is therefore a plaintext
core-NATS subject (ratified Q2=A): nothing secret ever transits; integrity
comes from ed25519 signatures, never from transport.

Mirror of primebrick-v3-sdk src/brick/enrollment.ts — same wire shapes,
same math, same governed-seam constants. Crypto primitives come from
primebrick_core.ed25519 (wave-1 conformance, byte-exact); canonical
serialization from primebrick_core.canonical_json (wave-4 closeout
conformance).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from typing import Any

from primebrick_core.canonical_json import canonical_json
from primebrick_core.ed25519 import derive_public, sign, verify, fingerprint_hex
from primebrick_core.ext_json import dumps as ext_json_dumps, loads as ext_json_loads

from .logger import logger

# ─── governed seam constants — never parameterizable ─────────────────────
ENROLL_SUBJECT = "service.enroll"
CERT_SIGNING_PURPOSE = "brick-cert-signing-v1"
REGISTRY_SIGNING_PURPOSE = "trusted-author-registry-v1"

_SPKI_ED25519_PREFIX = bytes.fromhex("302a300506032b6570032100")  # RFC 8410 envelope


def _b64e(raw: bytes) -> str:
    import base64

    return base64.b64encode(raw).decode("ascii")


def _b64d(text: str) -> bytes:
    import base64

    return base64.b64decode(text)


# ─── keypair generation — the private key never leaves the process ───────
def runtime_keypair_from_seed(seed: bytes) -> dict[str, Any]:
    """Derive the full runtime keypair shape from a seed — the single producer
    for both fresh generation and persistence adoption (wave-6 mirror): the
    seed IS the identity, everything else is derived, never trusted from
    storage. Mirror of runtimeKeypairFromSeed in the TS reference."""
    raw_pub = derive_public(seed)
    spki = _SPKI_ED25519_PREFIX + raw_pub
    return {
        "seed": seed,
        "public_key_spki_base64": _b64e(spki),
        "public_key_raw": raw_pub,
        "fingerprint": fingerprint_hex(raw_pub),
    }


def generate_runtime_keypair() -> dict[str, Any]:
    return runtime_keypair_from_seed(os.urandom(32))


def spki_raw_public(spki_base64: str) -> bytes | None:
    """Extract the raw 32-byte ed25519 key from the spki envelope — None on
    any malformed input, never an exception (verifier semantics)."""
    try:
        spki = _b64d(spki_base64)
        if len(spki) != len(_SPKI_ED25519_PREFIX) + 32:
            return None
        if spki[: len(_SPKI_ED25519_PREFIX)] != _SPKI_ED25519_PREFIX:
            return None
        return spki[-32:]
    except Exception:
        return None


# ─── manifest math — artifact identity + author-signature gate ────────────
def artifact_hash_of_manifest(manifest: dict[str, Any]) -> str:
    """sha256 hex of the canonical unsigned manifest — the artifact identity
    pinned in installed_bricks at install time."""
    unsigned = {k: v for k, v in manifest.items() if k != "signature"}
    return hashlib.sha256(canonical_json(unsigned).encode("utf8")).hexdigest()


def verify_manifest_signature(manifest: dict[str, Any]) -> bool:
    """Gate-a math: the manifest signature must verify against the embedded
    author public key. Universal offline ed25519 — no KMS involved.
    Mismatch is boolean false, NEVER an exception (contract)."""
    try:
        signature = manifest.get("signature")
        public_key = manifest.get("public_key")
        if not isinstance(signature, str) or not isinstance(public_key, str):
            return False
        if manifest.get("algo") != "sig:v1":
            return False
        raw_pub = spki_raw_public(public_key)
        if raw_pub is None:
            return False
        unsigned = {k: v for k, v in manifest.items() if k != "signature"}
        message = canonical_json(unsigned).encode("utf8")
        return verify(raw_pub, message, _b64d(signature))
    except Exception:
        return False


def author_fingerprint_of_manifest(manifest: dict[str, Any]) -> str | None:
    """sha256 hex of the raw embedded author key — matches the keygen output
    the author publishes out-of-band."""
    try:
        public_key = manifest.get("public_key")
        if not isinstance(public_key, str):
            return None
        raw_pub = spki_raw_public(public_key)
        if raw_pub is None:
            return None
        return fingerprint_hex(raw_pub)
    except Exception:
        return None


# ─── certificate math — emission (KMS side) + offline verification ───────
def sign_certificate(unsigned: dict[str, Any], cert_seed: bytes) -> dict[str, Any]:
    message = canonical_json(unsigned).encode("utf8")
    sig = sign(cert_seed, message)
    return {**unsigned, "signature": _b64e(sig)}


def verify_certificate_offline(cert: dict[str, Any], kms_raw_public_key: bytes) -> bool:
    """Offline mathematical verification — the verifier needs NOTHING but
    the certificate and the KMS certification public key. Mismatch is
    boolean false, never an exception."""
    try:
        signature = cert.get("signature")
        if not isinstance(signature, str):
            return False
        unsigned = {k: v for k, v in cert.items() if k != "signature"}
        message = canonical_json(unsigned).encode("utf8")
        return verify(kms_raw_public_key, message, _b64d(signature))
    except Exception:
        return False


# ─── proof-of-possession — CSR semantics (wave-4) ────────────────────────
def sign_enrollment_pop(unsigned: dict[str, Any], runtime_seed: bytes) -> str:
    message = canonical_json(unsigned).encode("utf8")
    return _b64e(sign(runtime_seed, message))


def verify_enrollment_pop(request: dict[str, Any]) -> bool:
    """Verify the pop against the very key being certified — extracted from
    the request's own spki envelope. Mismatch is boolean false."""
    try:
        pop_signature = request.get("pop_signature")
        if not isinstance(pop_signature, str):
            return False
        runtime_public_key = request.get("runtime_public_key")
        if not isinstance(runtime_public_key, str):
            return False
        raw_pub = spki_raw_public(runtime_public_key)
        if raw_pub is None:
            return False
        unsigned = {k: v for k, v in request.items() if k != "pop_signature"}
        message = canonical_json(unsigned).encode("utf8")
        return verify(raw_pub, message, _b64d(pop_signature))
    except Exception:
        return False


def build_enrollment_request(manifest: dict[str, Any], keypair: dict[str, Any]) -> dict[str, Any]:
    """The ONE construction path — enforcement by construction: no caller can
    build a valid unsigned-or-forgotten-pop request because the pop is not
    optional in the shape this returns."""
    unsigned = {
        "version": 1,
        "module_code": manifest["brick"]["code"],
        "artifact_hash": artifact_hash_of_manifest(manifest),
        "runtime_public_key": keypair["public_key_spki_base64"],
        "manifest": manifest,
    }
    return {**unsigned, "pop_signature": sign_enrollment_pop(unsigned, keypair["seed"])}


# ─── service-payload proof — registration/heartbeat signing (wave-4) ─────
def sign_service_payload(payload: dict[str, Any], runtime_seed: bytes) -> str:
    """ed25519 over canonicalJson of the payload verbatim — every volatile
    field covered exactly as sent; mutation of any bit after signing kills
    the proof."""
    message = canonical_json(payload).encode("utf8")
    return _b64e(sign(runtime_seed, message))


def verify_service_payload_proof(payload: dict[str, Any], payload_signature: str, certificate: dict[str, Any]) -> bool:
    """ONE of the two verification legs — the verifier must ALSO verify the
    certificate itself against the KMS key (verify_certificate_offline):
    a valid signature under a forged certificate is worthless."""
    try:
        runtime_public_key = certificate.get("runtime_public_key")
        if not isinstance(runtime_public_key, str):
            return False
        raw_pub = spki_raw_public(runtime_public_key)
        if raw_pub is None:
            return False
        message = canonical_json(payload).encode("utf8")
        return verify(raw_pub, message, _b64d(payload_signature))
    except Exception:
        return False


# ─── the plaintext seam — client side ─────────────────────────────────────
async def enrollment_request(payload: dict[str, Any], nc: Any, timeout_ms: int = 10000) -> dict[str, Any] | None:
    """Raw core-NATS request on the hardcoded enrollment subject. NEVER routed
    through the message codec: nothing secret transits by design, and the
    uncertified brick has no bus keys yet — that circularity is exactly why
    this seam exists. None means "no answer" — distinct from a typed
    rejection, so the caller tells dead-KMS apart from refused.

    ext-json on the wire: python ints are unbounded and revive as-is; the
    TS side reads them as bigint — the canonical signature math is
    integer-type-agnostic exactly for this crossing."""
    try:
        body = ext_json_dumps(payload).encode("utf8")
        reply = await nc.request(ENROLL_SUBJECT, body, timeout=timeout_ms / 1000)
        return ext_json_loads(reply.data.decode("utf8"))
    except asyncio.TimeoutError:
        return None
    except Exception as exc:
        logger.warn(f"enrollment request transport failure: {exc}", {"tags": ["core", "certification"]})
        return None
