"""Instance identity — the physical name of THIS running replica.

Doctrine (arch-dynamic-port-fabric, R-series ratified): a brick booted
twice — by accident, by scaling, by parallel lanes — is ONE shape, and
the platform absorbs it by construction. Forcing deliverability to a
specific replica (test/debug/probe) requires every replica to carry a
stable, discoverable, NATS-token-safe identity:

  - inside a container the hostname IS the container id — unique per
    replica by docker construction, stable across restarts;
  - on a bare host several replicas share the machine hostname, so a
    per-boot random suffix disambiguates them (host execution is the
    transitional world — the fabric target is containers everywhere).

The identity is self-evident: the process reads it from the operating
system, never from configuration — nothing to seed, nothing to collide.
Consumers never guess it: they read `service_registry.instance_id`.

Byte-exact semantic mirror of the TS reference
(sdk/src/service/instance-identity.ts) — same sanitize grammar, same
container detection, same 8-hex per-boot suffix on host execution.
"""

from __future__ import annotations

import os
import re
import socket

_cached: str | None = None

_NON_TOKEN = re.compile(r"[^a-z0-9-]")
_DASH_RUNS = re.compile(r"-{2,}")


def _sanitize_token(raw: str) -> str:
    """NATS tokens: lowercase alphanumeric + dash — anything else collapses."""
    collapsed = _NON_TOKEN.sub("-", raw.lower())
    collapsed = _DASH_RUNS.sub("-", collapsed)
    return collapsed.strip("-")


def _is_containerized() -> bool:
    # docker always writes /.dockerenv; k8s injects KUBERNETES_SERVICE_HOST.
    # Platform detection, not a runtime setting — env policy untouched.
    return os.path.exists("/.dockerenv") or os.environ.get("KUBERNETES_SERVICE_HOST") is not None


def get_instance_id() -> str:
    global _cached
    if _cached:
        return _cached
    host = _sanitize_token(socket.gethostname()) or "host"
    # 4 random bytes as lowercase hex — 8 chars, exactly like the reference.
    _cached = host if _is_containerized() else f"{host}-{os.urandom(4).hex()}"
    return _cached


def pin_subject_for(subject: str, instance_id: str | None = None) -> str:
    """The instance-pinned shadow subject for a canonical subject. Pinned
    traffic is ephemeral core NATS by construction: stream captures are
    per-subject exact and no platform stream ever captures `pin.>`, so a
    pinned message can never persist into a durable it does not belong to."""
    return f"pin.{instance_id or get_instance_id()}.{subject}"


# The ONE canonical pin header name, shared by every plane: the HTTP
# proxy reads it off the request (`x-pb-instance-pin`), job trigger lanes
# carry it on the triggering event. Transport-level routing metadata —
# never sensitive identity, so it travels as a cleartext transport header
# by the codec's own classification (like user-agent). The value grammar
# is the instance-identity grammar itself: lowercase alphanumeric + dash.
INSTANCE_PIN_HEADER = "x-pb-instance-pin"

# Instance-pin values live in the same token grammar get_instance_id()
# produces — anything else can never match a live replica.
INSTANCE_PIN_RE = re.compile(r"^[a-z0-9-]+$")
