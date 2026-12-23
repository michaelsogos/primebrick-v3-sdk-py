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


# ─── the wiring layer (W-EV.1) — sync fire-and-forget adaptation ─────────────
#
# Reference anatomy (sdk nats/entity-events.ts wireEntityEventEmission): the
# emission port is bound at initDal time as a PURE, I/O-free assignment; the
# NATS effects defer to onConnect — ensure the ENTITY_EVENTS stream, then the
# consumption subscription. The python mirror adapts one impedance honestly:
# the production write path is sync psycopg (dispatched through
# asyncio.to_thread), while the NATS publish is async — so the port the dal
# sees is SYNC fire-and-forget: emit() schedules the sealed publish onto the
# captured service loop and returns before any I/O completes, exactly the
# reference `void port.emit().catch()` semantics. Write outcomes never wait
# on, and never fail because of, the bus.

import asyncio  # noqa: E402
import sys as _sys  # noqa: E402


class SyncFireAndForgetEventPort:
    """The sync fire-and-forget adapter the dal layer consumes. Wraps the
    async NatsEntityEventPort: emit(draft) schedules the coroutine onto the
    loop captured at wiring time — from any thread (production writes run in
    asyncio.to_thread workers) — and returns immediately. Failures surface
    in the done-callback exactly like the reference `.catch(logger)` seam:
    loud on stderr, never in the write path."""

    def __init__(self, async_port, loop):
        self._port = async_port
        self._loop = loop

    def emit(self, draft) -> None:
        try:
            coro = self._port.emit(draft)
        except Exception as exc:  # noqa: BLE001 — sealing can fail synchronously
            print(f"[entity-events] emission failed before scheduling (isolated): {exc}", file=_sys.stderr)
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        except Exception as exc:  # noqa: BLE001 — loop closing at shutdown etc.
            coro.close()
            print(f"[entity-events] emission scheduling failed (isolated): {exc}", file=_sys.stderr)
            return

        def _report(f):
            try:
                exc = f.exception()
            except Exception:  # noqa: BLE001 — cancelled futures etc.
                return
            if exc is not None:
                print(f"[entity-events] emission failed (isolated, write unaffected): {exc}", file=_sys.stderr)

        fut.add_done_callback(_report)


# process-level singleton — mirror of the reference dal.eventPort assignment:
# ONE injection point every service composition reads, so the boot wiring and
# the in-process spec wiring converge on exactly the same seam.
_entity_event_port = None


def set_entity_event_port(port) -> None:
    global _entity_event_port
    _entity_event_port = port


def get_entity_event_port():
    """The composition-time read seam — services pass this into
    make_entity_service(event_port=...). None before wiring: writes are
    eventless by construction, exactly like the reference."""
    return _entity_event_port


async def wire_entity_events(nc, pool, *, service_code: str):
    """The boot wiring — mirror of wireEntityEventEmission + the onConnect
    effects, adapted to the already-connected python boot order (nats connect
    precedes this call by construction):

    1. ensure the ENTITY_EVENTS stream (idempotent — 72h / 100-per-subject /
       discard-old, the contract shape);
    2. construct the async emission port over the PROCESS key provider (the
       same singleton the fabric message sealing already uses — entity events
       are fabric-sealed traffic, never a second key chain);
    3. wrap it sync fire-and-forget on the RUNNING loop and install the
       singleton every service composition reads.

    Returns the installed port. Never raises for stream/provider absence —
    emission degrades to loud-isolated failures at first traffic, exactly
    the reference tolerance; the singleton is installed regardless so a late
    vault self-heal closes the gap without a re-wire."""
    global _entity_event_port

    js = nc.jetstream()
    try:
        await ensure_entity_events_stream(js)
    except Exception as exc:  # noqa: BLE001 — tolerant at boot, loud in log
        print(f"[entity-events] ENTITY_EVENTS stream ensure failed at boot — first traffic retries honestly: {exc}", file=_sys.stderr)

    from .message_key_provider import MessageKeyProvider as CanonicalProvider, get_message_key_provider, set_message_key_provider
    from .secret_vault import SecretVaultReader

    provider = get_message_key_provider()
    if provider is None:
        # reactive self-heal anatomy (mirror of wireFabricKeyProvider): the
        # production boot wires the singleton before this step, but a degraded
        # or minimal boot can reach here first — construct the canonical
        # vault-read provider on the spot and install it, so the gap closes
        # by construction instead of staying eventless until a restart.
        reader = SecretVaultReader(pool, "system")
        provider = CanonicalProvider(lambda: reader.read_generations("global", "service_message_key_material"))
        set_message_key_provider(provider)
    try:
        if not provider.ready():
            await provider.refresh()
    except Exception as exc:  # noqa: BLE001 — tolerant at boot by doctrine
        print(f"[entity-events] key provider refresh failed at wiring — reactive self-heal retries at first traffic: {exc}", file=_sys.stderr)

    async_port = NatsEntityEventPort(js, provider, service_code)
    port = SyncFireAndForgetEventPort(async_port, asyncio.get_running_loop())
    set_entity_event_port(port)

    # ── cross-instance RAM-index coherence consumption (W-EV.2) — mirror of
    #    the reference wireEntityEventEmission onConnect subscription: every
    #    replica aligns its volatile index from the entity events of its OWN
    #    service. Broadcast WITHOUT queue group — every instance must receive
    #    each event (lifecycle events / cache invalidation are exactly the
    #    sanctioned unqueued class). Ciphertext-clean events carry no
    #    plaintext: the handler refetches + re-opens inside this instance's
    #    own trust domain, version-stamped so out-of-order replays discard
    #    themselves. Local writes never wait on this — the write-through and
    #    the post-commit drain update the local index synchronously; the echo
    #    re-applies idempotently. ─────────────────────────────────────────────
    from .service_registrar import decode_inbound_message

    async def _on_entity_event(msg) -> None:
        try:
            payload = decode_inbound_message(provider, bytes(msg.data))
        except Exception:
            # malformed or unauthenticated traffic is a no-op, never a trigger
            return
        if not isinstance(payload, dict):
            return
        envelope = payload.get("event")
        if not isinstance(envelope, dict):
            return
        entity = envelope.get("entity")
        uuid_value = envelope.get("uuid")
        action = envelope.get("action")
        if not entity or not uuid_value or not action:
            return

        def _dispatch():
            # lazy import inside the consumer — mirror of the reference
            # dal.ts lazy import("../query/ram-index.js"): the dependency
            # direction stays composition-level, never a static module edge.
            from primebrick_dal.ram_index import ram_index_handle_entity_event_by_name

            ram_index_handle_entity_event_by_name(entity, {
                "uuid": uuid_value,
                "action": action,
                "version": envelope.get("version"),
            })

        try:
            # the handler's refetch is sync psycopg — never on the event loop:
            # a slow alignment must never stall the consumer or the service.
            await asyncio.to_thread(_dispatch)
        except Exception as exc:  # noqa: BLE001 — coherence is best-effort
            # across instances — a failed alignment never breaks the consumer
            # loop; the next event re-aligns, and cold indexes self-heal at
            # warm by construction.
            print(f"[entity-events] ram index alignment failed (isolated, consumer unaffected): {exc}", file=_sys.stderr)

    try:
        await nc.subscribe(f"events.{service_code}.>", cb=_on_entity_event)
    except Exception as exc:  # noqa: BLE001 — tolerant at boot like the rest
        print(f"[entity-events] consumption subscription failed at boot — cross-instance coherence degraded until restart: {exc}", file=_sys.stderr)

    return port
