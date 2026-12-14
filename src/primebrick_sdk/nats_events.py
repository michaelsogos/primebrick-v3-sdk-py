"""Entity-events NATS port — python implementation of the fabric contract.

Contract sources (never re-invented here):
- subject shape `events.<service>.<entity>.<uuid>` — the action lives in the
  payload, never in the subject
- stream ENTITY_EVENTS: filter `events.>`, max age 72h, per-subject 100,
  discard old — ensure is idempotent at boot
- wire: envelope-only, AES-256-GCM sealed — plaintext on the wire is rejected
  by construction; the frame is ext-json `{p, h}`
- key derivation: `enc_key(gen) = HMAC-SHA256(partA, partB + ":" + gen)` —
  the split-key dual-control model; partA is the fleet compile-time constant,
  partB never transits on NATS

Measured against primebrick-v3-fabric-spec golden/events/vectors.json through
the python events testee — conformance is empirical, never asserted.
"""

from __future__ import annotations

import os
import sys

# Windows-first doctrine: stdio utf-8 before anything prints.
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")

from nats.js.api import StreamConfig  # noqa: E402
from nats.js.errors import NotFoundError  # noqa: E402

from primebrick_core.ext_json import dumps as ext_json_dumps  # noqa: E402
from primebrick_core.fabric_crypto import (  # noqa: E402
    derive_message_key,
    seal_envelope,
)

from .message_key_provider import MessageKeyProvider  # noqa: E402

# ─── constants — contract-verbatim ───────────────────────────────────────────

ENTITY_EVENTS_STREAM = "ENTITY_EVENTS"
ENTITY_EVENTS_FILTER = "events.>"
ENTITY_EVENTS_MAX_AGE_SECS = 72 * 3600
ENTITY_EVENTS_MAX_MSGS_PER_SUBJECT = 100

# partA — fleet-common derivation root, compile-time constant in EVERY fabric
# artifact (TS sdk, python sdk): the same value, never a per-language fork.
# Not a credential: useless alone without live access to partB in PG.
MESSAGE_KEY_PART_A = "pb-mkroot-v1:8f3c2a91e47b4d06f1a593c7d28b4e05a6c1f902d7b3485e96a0c3d51f2e7b89"

ENVELOPE_MARKER = 1
IV_BYTES = 12


def entity_event_subject(service_code: str, entity: str, uuid_value: str) -> str:
    return f"events.{service_code}.{entity}.{uuid_value}"


# ─── key provider — derivation + cache, never owns the connection ────────────

class MessageKeyProvider:
    """Python mirror of the sdk MessageKeyProvider: the reader is injected
    (direct DAL read in production, fixture-fake material in the spec
    harness); the provider owns derivation and the generation cache only."""

    def __init__(self, reader, part_a: str = MESSAGE_KEY_PART_A):
        self._reader = reader  # async callable -> {"generation": int, "generations": {str: str}} | None
        self._part_a = part_a
        self._keys: dict[int, bytes] = {}
        self._current_generation: int | None = None

    async def refresh(self) -> None:
        material = await self._reader() if callable(self._reader) else self._reader
        self._keys.clear()
        self._current_generation = None
        if not material:
            return
        for gen_str, part_b in (material.get("generations") or {}).items():
            try:
                g = int(gen_str)
            except (TypeError, ValueError):
                continue
            if part_b:
                self._keys[g] = derive_message_key(self._part_a, part_b, g)
        generation = material.get("generation")
        if generation in self._keys:
            self._current_generation = generation

    def ready(self) -> bool:
        return self._current_generation is not None

    def current_key(self):
        """Publishers seal ONLY with the current generation."""
        if self._current_generation is None:
            return None
        key = self._keys.get(self._current_generation)
        return {"key": key, "generation": self._current_generation} if key else None

    def key_for_generation(self, generation: int):
        return self._keys.get(generation)


# ─── sealing — the outbound wire shape ───────────────────────────────────────

def seal_message(key: bytes, generation: int, payload, headers: dict) -> str:
    """Frame payload+headers as ext-json `{p, h}`, seal AES-256-GCM, return
    the envelope as an ext-json string — the exact bytes that cross the wire.
    `iv` randomness is OS-level (contract: 12 random bytes per message)."""
    frame = ext_json_dumps({"p": payload if payload is not None else None, "h": headers or {}})
    envelope = seal_envelope(key, generation, frame.encode("utf-8"), os.urandom(IV_BYTES))
    return ext_json_dumps(envelope)


# ─── stream ensure — idempotent boot pattern ─────────────────────────────────

async def ensure_entity_events_stream(js) -> None:
    cfg = StreamConfig(
        name=ENTITY_EVENTS_STREAM,
        subjects=[ENTITY_EVENTS_FILTER],
        max_age=ENTITY_EVENTS_MAX_AGE_SECS,
        max_msgs_per_subject=ENTITY_EVENTS_MAX_MSGS_PER_SUBJECT,
        discard="old",
    )
    try:
        await js.stream_info(ENTITY_EVENTS_STREAM)
    except NotFoundError:
        await js.add_stream(config=cfg)


# ─── the emission port ───────────────────────────────────────────────────────

class NatsEntityEventPort:
    """The EntityEventPort the dal emits through — stamps `service`/`subject`
    onto the draft (the repo knows neither), publishes JetStream-durable,
    envelope-sealed. Fire-and-forget isolation is the CALLER's contract;
    this port raises its own failures honestly."""

    def __init__(self, js, key_provider: MessageKeyProvider, service_code: str):
        self._js = js
        self._provider = key_provider
        self._service_code = service_code

    async def emit(self, draft: dict) -> int:
        entity = draft["event"]["entity"]
        uuid_value = draft["event"]["uuid"]
        subject = entity_event_subject(self._service_code, entity, uuid_value)
        event = {
            **draft,
            "event": {**draft["event"], "service": self._service_code, "subject": subject},
        }
        current = self._provider.current_key()
        if current is None:
            raise RuntimeError("MESSAGE_KEY_PROVIDER_UNAVAILABLE: no current generation — cannot seal outbound message")
        sealed = seal_message(current["key"], current["generation"], event, {})
        ack = await self._js.publish(subject, sealed.encode("utf-8"))
        return ack.seq


def make_nats_entity_event_port(js, key_provider: MessageKeyProvider, service_code: str) -> NatsEntityEventPort:
    return NatsEntityEventPort(js, key_provider, service_code)
