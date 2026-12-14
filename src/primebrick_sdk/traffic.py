"""traffic — port of primebrick-v3-sdk src/http/traffic/rate-limit.ts chain-visible units.

The Redis-backed port internals (Lua escalation, bucket state) live behind the
TrafficPort interface and are the infrastructure lane — never here. What this
module ports faithfully: ip-key derivation (canonicalization, trusted-proxy
CIDR matching, XFF rightmost composition) and the strict shared-config
validation the chain depends on (a config error inside the chain means
fail-open — validation strictness is therefore contractual)."""
# standards-exempt-file: no-print — logger port not yet implemented in sdk-py — defensive stderr diagnostics in exception handlers; tracked as conformance gap (logging surface unmeasured)

from __future__ import annotations

import ipaddress
from typing import Any

USER_PREFIX = "primebrick:security_rate_limit:user"
IP_PREFIX = "primebrick:security_rate_limit:ip"
BLOCK_PREFIX = "primebrick:security_rate_limit:ip_block"
PENALTY_PREFIX = "primebrick:security_rate_limit:ip_penalty"


class TrafficConfigError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.name = "TrafficConfigError"


def _finite_positive(value: Any, name: str, integer: bool = False) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or value != value
        or value in (float("inf"), float("-inf"))
        or value <= 0
        or (integer and not float(value).is_integer())
    ):
        raise TrafficConfigError(f"{name} must be a positive {'integer' if integer else 'number'}")
    return value


def read_security_rate_limit_config(raw: dict[str, Any]) -> dict[str, Any]:
    """Strict validation mirror of readSecurityRateLimitConfig — the chain
    calls this on every auth-public request; any throw is caught fail-open."""
    config = {
        "security_rate_limit_auth_public_user_points": _finite_positive(
            raw.get("security_rate_limit_auth_public_user_points"), "security_rate_limit_auth_public_user_points", True
        ),
        "security_rate_limit_auth_public_user_duration_sec": _finite_positive(
            raw.get("security_rate_limit_auth_public_user_duration_sec"), "security_rate_limit_auth_public_user_duration_sec"
        ),
        "security_rate_limit_auth_public_user_block_sec": _finite_positive(
            raw.get("security_rate_limit_auth_public_user_block_sec"), "security_rate_limit_auth_public_user_block_sec"
        ),
        "security_rate_limit_auth_public_ip_points": _finite_positive(
            raw.get("security_rate_limit_auth_public_ip_points"), "security_rate_limit_auth_public_ip_points", True
        ),
        "security_rate_limit_auth_public_ip_duration_sec": _finite_positive(
            raw.get("security_rate_limit_auth_public_ip_duration_sec"), "security_rate_limit_auth_public_ip_duration_sec"
        ),
        "security_rate_limit_ip_escalation_steps_sec": (
            [
                _finite_positive(v, "security_rate_limit_ip_escalation_steps_sec[]")
                for v in raw["security_rate_limit_ip_escalation_steps_sec"]
            ]
            if isinstance(raw.get("security_rate_limit_ip_escalation_steps_sec"), list)
            else []
        ),
        "security_rate_limit_ip_escalation_reset_sec": _finite_positive(
            raw.get("security_rate_limit_ip_escalation_reset_sec"), "security_rate_limit_ip_escalation_reset_sec"
        ),
        "security_rate_limit_behind_reverse_proxy": (
            raw["security_rate_limit_behind_reverse_proxy"]
            if isinstance(raw.get("security_rate_limit_behind_reverse_proxy"), bool)
            else (_ for _ in ()).throw(TrafficConfigError("security_rate_limit_behind_reverse_proxy must be boolean"))
        ),
        "security_rate_limit_trusted_proxies": (
            raw["security_rate_limit_trusted_proxies"]
            if isinstance(raw.get("security_rate_limit_trusted_proxies"), str)
            else (_ for _ in ()).throw(TrafficConfigError("security_rate_limit_trusted_proxies must be a string"))
        ),
    }
    if len(config["security_rate_limit_ip_escalation_steps_sec"]) == 0:
        raise TrafficConfigError("security_rate_limit_ip_escalation_steps_sec must be a non-empty number array")
    return config


def _parse_ipv4(ip: str) -> list[int] | None:
    parts = ip.split(".")
    if len(parts) != 4:
        return None
    out = []
    for part in parts:
        if not part.isdigit() or (len(part) > 1 and part.startswith("0") and part != "0"):
            # node isIP rejects non-canonical octets; plain digits only
            if not part.isdigit():
                return None
        if not part.isdigit():
            return None
        value = int(part)
        if value > 255:
            return None
        out.append(value)
    return out


def _parse_ip_bytes(ip_input: str) -> tuple[int, list[int]] | None:
    """Parse to (version, bytes) — ipv4-mapped ipv6 unwraps to version 4,
    mirroring the reference exactly."""
    ip = ip_input.strip().lower()
    v4 = _parse_ipv4(ip)
    if v4 is not None:
        return (4, v4)
    zone = ip.find("%")
    if zone >= 0:
        ip = ip[:zone]
    try:
        v6 = ipaddress.IPv6Address(ip)
    except (ipaddress.AddressValueError, ValueError):
        return None
    raw = list(v6.packed)
    ipv4_mapped = len(raw) == 16 and all(b == 0 for b in raw[:10]) and raw[10] == 0xFF and raw[11] == 0xFF
    if ipv4_mapped:
        return (4, raw[12:])
    return (6, raw)


def _canonical_ip(ip: str) -> str:
    parsed = _parse_ip_bytes(ip)
    if parsed is not None and parsed[0] == 4:
        return ".".join(str(b) for b in parsed[1])
    return ip.strip().lower()


def _cidr_matches(ip_bytes: list[int], network_bytes: list[int], bits: int) -> bool:
    if len(ip_bytes) != len(network_bytes):
        return False
    for bit in range(bits):
        byte_index = bit // 8
        if byte_index >= len(ip_bytes):
            return False
        mask = 0x80 >> (bit % 8)
        if (ip_bytes[byte_index] & mask) != (network_bytes[byte_index] & mask):
            return False
    return True


def _parse_proxy_rules(value: str) -> tuple[list[tuple[list[int], int]], bool]:
    entries = [e.strip().lower() for e in value.split(",") if e.strip()]
    if len(entries) == 0:
        return ([], True)
    rules = []
    for entry in entries:
        pieces = entry.split("/")
        ip_part = pieces[0]
        bits_part = pieces[1] if len(pieces) == 2 else None
        parsed = _parse_ip_bytes(ip_part)
        if parsed is None:
            return ([], True)
        if bits_part is None:
            rules.append((parsed[1], len(parsed[1]) * 8))
            continue
        if not bits_part.isdigit() or len(pieces) != 2:
            return ([], True)
        bits = int(bits_part)
        if bits < 0 or bits > len(parsed[1]) * 8:
            return ([], True)
        rules.append((parsed[1], bits))
    return (rules, False)


_warned_proxy_fingerprints: set[str] = set()


def derive_traffic_ip_key(remote_address: str | None, x_forwarded_for: str | None, config: dict[str, Any]) -> dict[str, Any]:
    """Mirror of deriveTrafficIpKey — socket canonical first; trusted-proxy
    XFF rightmost composes `socketIp:canonicalXff`; invalid proxy config
    degrades to socket-only with a once-per-fingerprint warning."""
    socket_ip = _canonical_ip(remote_address or "unknown")
    if not config["security_rate_limit_behind_reverse_proxy"]:
        return {"ip_key": socket_ip, "proxy_config_invalid": False}

    rules, invalid = _parse_proxy_rules(config["security_rate_limit_trusted_proxies"])
    if invalid:
        fingerprint = config["security_rate_limit_trusted_proxies"]
        if fingerprint not in _warned_proxy_fingerprints:
            _warned_proxy_fingerprints.add(fingerprint)
            import sys

            print("rate-limit trusted proxy configuration is invalid; XFF ignored", file=sys.stderr)
        return {"ip_key": socket_ip, "proxy_config_invalid": True}

    socket_bytes = _parse_ip_bytes(socket_ip)
    trusted = socket_bytes is not None and any(
        _cidr_matches(socket_bytes[1], network, bits) for network, bits in rules
    )
    if not trusted:
        return {"ip_key": socket_ip, "proxy_config_invalid": False}

    rightmost = x_forwarded_for.split(",")[-1].strip().lower() if x_forwarded_for else None
    if not rightmost:
        return {"ip_key": socket_ip, "proxy_config_invalid": False}
    return {"ip_key": f"{socket_ip}:{_canonical_ip(rightmost)}", "proxy_config_invalid": False}
