"""Internal HTTP provenance — proof-of-possession signing and sensitive-header
sealing for every service-to-service HTTP call. Python port of the TypeScript
reference `primebrick-v3-sdk/src/auth/http-signing.ts`, measured byte-exact
against the language-neutral contract `golden/http-provenance/vectors.json`
(25 cases — canonical construction, signing header shape, verification
ordering taxonomy, sealed-blob open semantics).

Doctrine: never transmit the secret, transmit a proof of possessing it.
Key derivation reuses the vault-backed message-key material per generation,
separated by label:

    signing_key(service, gen) = HMAC(message_key(gen), "http-sign:"+service+":"+gen)
    sealing_key(gen)          = HMAC(message_key(gen), "http-seal:"+gen)

Wire format on every internal HTTP request:
    x-pb-service / x-pb-keygen / x-pb-timestamp / x-pb-nonce / x-pb-signature
    x-pb-sealed — AES-GCM blob carrying the sensitive headers so identity
    never travels in cleartext.
"""

from __future__ import annotations

import base64
import hashlib
import hmac as hmac_mod
import math
import os
import time
import uuid

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from primebrick_core.ext_json import dumps as ext_json_stringify
from primebrick_core.ext_json import loads as ext_json_parse

from .auth_config import get_loaded_auth_config
from .auth_verify import AuthError
from .message_key_provider import get_message_key_provider

SIGNING_HEADERS = {
    "service": "x-pb-service",
    "keygen": "x-pb-keygen",
    "timestamp": "x-pb-timestamp",
    "nonce": "x-pb-nonce",
    "signature": "x-pb-signature",
    "sealed": "x-pb-sealed",
}

# Backwards-compatible alias — the signing surface raises the ONE shared
# AuthError taxonomy exactly like the TypeScript reference does.
AuthSignError = AuthError

# Clock-skew window for timestamp acceptance (±30s) — contractual.
SIGNATURE_SKEW_MS = 30_000

_IV_BYTES = 12

_WRITE_METHODS = frozenset(("POST", "PUT", "PATCH", "DELETE"))

# Derived-key caches — derivations are deterministic, so no invalidation is
# ever needed; memory is bounded by the key window (few hundred entries).
_signing_cache: dict[str, bytes] = {}
_sealing_cache: dict[int, bytes] = {}


def is_sensitive_internal_header(name: str) -> bool:
    """Sensitive-internal-header classification — ONE definition shared by the
    publisher (seal), the edge (strip cleartext + merge unsealed) and any
    future funnel. x-user-* plus the auth headers configured for gateway
    mode: identity material never travels cleartext on internal hops."""
    lower = name.lower()
    if lower.startswith("x-user-"):
        return True
    auth_config = get_loaded_auth_config()
    if auth_config:
        gateway = auth_config.get("gateway") or {}
        headers = gateway.get("headers") or {}
        for configured in headers.values():
            if isinstance(configured, str) and configured.lower() == lower:
                return True
    return False


def _message_key_for_generation(generation: int) -> bytes | None:
    provider = get_message_key_provider()
    return provider.key_for_generation(generation) if provider else None


def _current_message_key() -> dict | None:
    provider = get_message_key_provider()
    return provider.current_key() if provider else None


def _derive_signing_key(service: str, generation: int) -> bytes | None:
    cache_key = f"{service}:{generation}"
    hit = _signing_cache.get(cache_key)
    if hit:
        return hit
    material = _message_key_for_generation(generation)
    if not material:
        return None
    key = hmac_mod.new(material, f"http-sign:{service}:{generation}".encode("utf-8"), hashlib.sha256).digest()
    _signing_cache[cache_key] = key
    return key


def _derive_sealing_key(generation: int) -> bytes | None:
    hit = _sealing_cache.get(generation)
    if hit:
        return hit
    material = _message_key_for_generation(generation)
    if not material:
        return None
    key = hmac_mod.new(material, f"http-seal:{generation}".encode("utf-8"), hashlib.sha256).digest()
    _sealing_cache[generation] = key
    return key


def _sha256hex(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _hmac_hex(key: bytes, data: str) -> str:
    return hmac_mod.new(key, data.encode("utf-8"), hashlib.sha256).hexdigest()


def _b64url_encode(data: bytes) -> str:
    # Contractual wire encoding: base64url UNPADDED (fabric-crypto doctrine —
    # python urlsafe_b64encode emits '=' padding, stripped here).
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def build_canonical(
    *,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: str | bytes | None,
    sealed: str,
) -> str:
    """Canonical string the signature commits to — order and separators are
    the contract."""
    body_hash = _sha256hex(body if body is not None else "")
    sealed_hash = _sha256hex(sealed)
    return "\n".join((
        method.upper(),
        path,
        timestamp,
        nonce,
        body_hash,
        sealed_hash,
    ))


def _auth_error(code: str, message: str) -> AuthError:
    return AuthError(code, f"{code}: {message}")


# ─── sensitive header sealing ────────────────────────────────────────────────


def seal_sensitive_headers(headers: dict[str, str]) -> dict | None:
    """Seal sensitive headers into the transport blob (current generation).
    Returns {"blob": ..., "generation": ...} or None when key material is
    unavailable."""
    current = _current_message_key()
    if not current:
        return None
    key = _derive_sealing_key(current["generation"])
    if not key:
        return None
    iv = os.urandom(_IV_BYTES)
    plaintext = ext_json_stringify(headers).encode("utf-8")
    sealed = AESGCM(key).encrypt(iv, plaintext, None)  # ciphertext||tag appended — contractual layout
    return {
        "blob": f"{_b64url_encode(iv)}.{_b64url_encode(sealed)}",
        "generation": current["generation"],
    }


def open_sensitive_headers(blob: str, generation: int) -> dict[str, str]:
    """Open a transport blob. Raises on tampering — GCM authentication is the
    integrity proof."""
    key = _derive_sealing_key(generation)
    if not key:
        raise _auth_error("AUTH_KEY_GENERATION_UNKNOWN", f"no sealing key for generation {generation}")
    dot = blob.find(".")
    if dot <= 0:
        raise _auth_error("AUTH_SEALED_MALFORMED", "sealed header blob is malformed")
    iv = _b64url_decode(blob[:dot])
    sealed = _b64url_decode(blob[dot + 1:])
    try:
        plaintext = AESGCM(key).decrypt(iv, sealed, None).decode("utf-8")
        return ext_json_parse(plaintext)
    except AuthError:
        raise
    except Exception:
        raise _auth_error("AUTH_SEALED_INTEGRITY", "sealed headers failed GCM authentication — tampered or foreign")


# ─── publisher side ──────────────────────────────────────────────────────────


def sign_internal_request(
    *,
    service: str,
    method: str,
    path: str,
    body: str | bytes | None = None,
    sensitive_headers: dict[str, str] | None = None,
    nonce: str | None = None,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Sign an outbound internal request. Fail-closed (A7 doctrine): without
    key material this RAISES — an unsigned internal request must never reach
    the wire."""
    current = _current_message_key()
    if not current:
        raise _auth_error(
            "AUTH_SIGNING_KEY_UNAVAILABLE",
            "refusing to emit an unsigned internal request — vault key material not provisioned (boot ordering broken)",
        )
    signing_key = _derive_signing_key(service, current["generation"])
    if not signing_key:
        raise _auth_error("AUTH_SIGNING_KEY_UNAVAILABLE", f"no signing key derivable for service {service}")
    ts = str(timestamp if timestamp is not None else int(time.time() * 1000))
    nonce_value = nonce if nonce is not None else str(uuid.uuid4())
    sealed = ""
    if sensitive_headers:
        s = seal_sensitive_headers(sensitive_headers)
        if not s:
            raise _auth_error("AUTH_SIGNING_KEY_UNAVAILABLE", "no sealing key available for sensitive headers")
        sealed = s["blob"]
    canonical = build_canonical(
        method=method,
        path=path,
        timestamp=ts,
        nonce=nonce_value,
        body=body,
        sealed=sealed,
    )
    signature = _hmac_hex(signing_key, canonical)
    headers = {
        SIGNING_HEADERS["service"]: service,
        SIGNING_HEADERS["keygen"]: str(current["generation"]),
        SIGNING_HEADERS["timestamp"]: ts,
        SIGNING_HEADERS["nonce"]: nonce_value,
        SIGNING_HEADERS["signature"]: signature,
    }
    if sealed:
        headers[SIGNING_HEADERS["sealed"]] = sealed
    return headers


# ─── verifier side ───────────────────────────────────────────────────────────


async def verify_internal_request(
    *,
    method: str,
    path: str,
    body: str | bytes | None = None,
    get_header,
    is_nonce_replay=None,
    now: int | float | None = None,
) -> dict:
    """Verify the provenance proof on an inbound internal request. Ordering is
    the contract — every failure is a distinct 401 code. Returns
    {"service": ..., "sensitive_headers": ...}."""
    service = get_header(SIGNING_HEADERS["service"])
    keygen = get_header(SIGNING_HEADERS["keygen"])
    timestamp = get_header(SIGNING_HEADERS["timestamp"])
    nonce = get_header(SIGNING_HEADERS["nonce"])
    signature = get_header(SIGNING_HEADERS["signature"])
    if not service or not keygen or not timestamp or not nonce or not signature:
        raise _auth_error("AUTH_SIGNATURE_MISSING", "internal provenance headers missing")
    try:
        ts = float(timestamp)
    except (TypeError, ValueError):
        ts = math.nan
    now_ms = now if now is not None else time.time() * 1000
    if not math.isfinite(ts) or abs(now_ms - ts) > SIGNATURE_SKEW_MS:
        raise _auth_error("AUTH_SIGNATURE_STALE", "internal provenance timestamp outside the accepted skew window")
    if method.upper() in _WRITE_METHODS and is_nonce_replay is not None:
        replay = is_nonce_replay(service, nonce)
        if hasattr(replay, "__await__"):
            replay = await replay
        if replay:
            raise _auth_error("AUTH_REPLAY_DETECTED", "internal provenance nonce already seen — replay rejected")
    try:
        generation_f = float(keygen)
    except (TypeError, ValueError):
        generation_f = math.nan
    if not math.isfinite(generation_f):
        raise _auth_error("AUTH_KEY_GENERATION_UNKNOWN", "malformed key generation header")
    # Reference TS carries generation as number into the key lookup, where a
    # fractional value can never resolve — the lookup failure IS the rejection
    # (same typed error, same wire behavior). The python mirror rejects at the
    # boundary instead: observable behavior byte-identical (same error code,
    # same message shape, same 401 — zero golden coverage of the fractional
    # path measured in http-provenance vectors), and generation stays honestly
    # int-typed through the whole derive/seal chain — no int|float noise
    # propagating into the keyed dicts.
    if generation_f != int(generation_f):
        raise _auth_error("AUTH_KEY_GENERATION_UNKNOWN", f"no signing key for generation {generation_f}")
    generation = int(generation_f)
    signing_key = _derive_signing_key(service, generation)
    if not signing_key:
        raise _auth_error("AUTH_KEY_GENERATION_UNKNOWN", f"no signing key for generation {generation}")
    sealed = get_header(SIGNING_HEADERS["sealed"]) or ""
    canonical = build_canonical(
        method=method,
        path=path,
        timestamp=timestamp,
        nonce=nonce,
        body=body,
        sealed=sealed,
    )
    expected = bytes.fromhex(_hmac_hex(signing_key, canonical))
    try:
        provided = bytes.fromhex(signature)
    except ValueError:
        provided = b""
    if len(expected) != len(provided) or not hmac_mod.compare_digest(expected, provided):
        raise _auth_error("AUTH_SIGNATURE_INVALID", "internal provenance signature mismatch — forged or tampered")
    sensitive_headers = open_sensitive_headers(sealed, generation) if sealed else {}
    return {"service": service, "sensitive_headers": sensitive_headers}


def reset_http_signing_for_test() -> None:
    """Test-only hook — clears the derived-key caches."""
    _signing_cache.clear()
    _sealing_cache.clear()
