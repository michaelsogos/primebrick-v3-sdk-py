"""Service lifecycle registrar — python implementation of the fabric contract.

Contract measured by primebrick-v3-fabric-spec golden/service-lifecycle:
register is a sealed request/reply retried forever until the BE acks it,
heartbeat is immediate-first and fire-and-forget, unregister is fire-and-forget.
The crypto/envelope primitives are reused from nats_events.py and core-py —
never re-implemented here.
"""
# standards-exempt-file: no-print — logger port not yet implemented in sdk-py — defensive stderr diagnostics in exception handlers; tracked as conformance gap (logging surface unmeasured)

from __future__ import annotations

import asyncio
import sys
from contextlib import suppress
from typing import Any, Awaitable, Callable

from primebrick_core.ext_json import loads as ext_json_loads
from primebrick_core.fabric_crypto import open_envelope

from .nats_events import MessageKeyProvider, seal_message

SERVICE_SUBJECTS = {
    "REGISTER": "service.register",
    "HEARTBEAT": "service.heartbeat",
    "UNREGISTER": "service.unregister",
    "STALE": "service.stale",
    "GATEWAY_ONLINE": "service.gateway_online",
}

HealthCheckFn = Callable[[], Awaitable[dict[str, Any]] | dict[str, Any]]

REGISTER_REQUEST_TIMEOUT_MS = 3000
REGISTER_RETRY_BACKOFF_SECONDS = 5


def _current_key(key_provider: MessageKeyProvider) -> dict[str, Any]:
    current = key_provider.current_key()
    if current is None:
        raise RuntimeError("MESSAGE_KEY_PROVIDER_UNAVAILABLE: no current generation — cannot seal outbound message")
    return current


def encode_outbound_message(key_provider: MessageKeyProvider, payload: Any, headers: dict[str, str] | None = None) -> bytes:
    """Encode the fabric outbound frame: ext-json plaintext inside the sealed
    envelope, envelope itself ext-json encoded. Transport-header splitting is
    out of scope for the lifecycle surface — lifecycle carries no auth headers."""
    current = _current_key(key_provider)
    return seal_message(current["key"], current["generation"], payload, headers or {}).encode("utf-8")


def decode_inbound_message(key_provider: MessageKeyProvider, payload: bytes) -> Any:
    """Open a sealed inbound fabric frame and return its business payload.
    Plaintext or unauthenticated content is rejected by open_envelope/ext-json —
    there is no plaintext fallback."""
    envelope = ext_json_loads(payload.decode("utf-8"))
    opened = open_envelope(envelope, lambda generation: key_provider.key_for_generation(generation))
    return opened.payload


def _header_status(msg: Any) -> str | None:
    headers = getattr(msg, "header", None) or getattr(msg, "headers", None) or {}
    if not isinstance(headers, dict):
        return None
    for key, value in headers.items():
        if key.lower() in {"status", "code"}:
            return str(value)
    return None


async def call_nats(
    nc: Any,
    key_provider: MessageKeyProvider,
    subject: str,
    payload: Any,
    *,
    timeout_ms: int = 5000,
    headers: dict[str, str] | None = None,
) -> Any:
    """Caller side of the fabric correlation-reply pattern.

    Private inbox subscription first, sealed publish with reply subject, bounded
    wait. NATS no-responders is a fast failure (503 headers-only reply); timeout
    and reply-error envelopes reject honestly. The response payload is opened
    through the same envelope contract as every other fabric message.
    """
    inbox = nc.new_inbox()
    loop = asyncio.get_running_loop()
    reply_future: asyncio.Future[Any] = loop.create_future()

    async def on_reply(msg: Any) -> None:
        if not reply_future.done():
            reply_future.set_result(msg)

    sub = await nc.subscribe(inbox, cb=on_reply, max_msgs=1)
    await nc.flush()
    try:
        outbound = encode_outbound_message(key_provider, payload, headers)
        await nc.publish(subject, outbound, reply=inbox)  # standards-exempt: ephemeral-publish — request-reply correlation (reply=inbox), not fire-and-forget
        try:
            msg = await asyncio.wait_for(reply_future, timeout=timeout_ms / 1000)
        except asyncio.TimeoutError as exc:
            raise TimeoutError(f"callNats timeout after {timeout_ms}ms on {subject}") from exc

        if _header_status(msg) == "503":
            raise RuntimeError(f"no responders for {subject}")
        decoded = decode_inbound_message(key_provider, msg.data)
        if isinstance(decoded, dict) and isinstance(decoded.get("error"), dict):
            err = decoded["error"]
            code = err.get("code")
            message = err.get("message")
            raise RuntimeError(f"{code}: {message}")
        return decoded
    finally:
        with suppress(Exception):
            await sub.unsubscribe()


async def publish_ephemeral_lossy(
    nc: Any,
    key_provider: MessageKeyProvider,
    subject: str,
    payload: Any,
    headers: dict[str, str] | None = None,
) -> None:
    """Core-NATS fire-and-forget publish — the only legitimate primitive for
    lifecycle presence frames. No persistence, no redelivery, no ack."""
    await nc.publish(subject, encode_outbound_message(key_provider, payload, headers))  # standards-exempt: ephemeral-publish — lifecycle presence frames are ephemeral by contract: heartbeat TTL is the liveness truth (measured doctrine, mirrors the TS reference)


async def _maybe_await(value: Awaitable[dict[str, Any]] | dict[str, Any]) -> dict[str, Any]:
    if hasattr(value, "__await__"):
        return await value  # type: ignore[no-any-return]
    return value  # type: ignore[return-value]


class ServiceRegistrar:
    """Python mirror of the sdk ServiceRegistrar lifecycle boundary.

    Package identity is explicit in python: auto-deriving package.json is a
    TypeScript ergonomics detail, while the contractual surface is the payload
    shape. `config` uses the snake_case wire vocabulary of this package.
    """

    def __init__(
        self,
        nc: Any,
        key_provider: MessageKeyProvider,
        config: dict[str, Any],
        health_check: HealthCheckFn | None = None,
        *,
        pkg_name: str,
        capabilities: list[str] | None = None,
    ) -> None:
        self._nc = nc
        self._key_provider = key_provider
        self._health_check = health_check
        self._pkg_name = pkg_name
        self._capabilities = capabilities
        self.config = {
            "heartbeat_interval_ms": 30000,
            "is_behind_scaler": False,
            **config,
        }
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._gateway_watch_started = False
        self._gateway_watch_subscription: Any | None = None
        self._reregister_in_progress = False

    def _connected(self) -> bool:
        return bool(getattr(self._nc, "is_connected", False))

    async def _run_health_checks(self) -> dict[str, Any]:
        if self._health_check is not None:
            return await _maybe_await(self._health_check())
        return {"http_healthy": True, "checks": {}}

    def _base_payload(self, verdict: dict[str, Any]) -> dict[str, Any]:
        cfg = self.config
        payload: dict[str, Any] = {
            "code": cfg.get("service_code") or cfg.get("code"),
            "base_url": cfg.get("base_url"),
        }
        for key in (
            "service_version",
            "name",
            "description",
            "author",
            "github_repo_url",
            "is_behind_scaler",
            "icon",
            "icon_type",
        ):
            value = cfg.get(key)
            if value is not None:
                payload[key] = value
        payload["http_healthy"] = verdict["http_healthy"]
        payload["nats_connected"] = self._connected()
        payload["checks"] = verdict["checks"]
        payload["pkg_name"] = self._pkg_name
        return payload

    def _register_payload(self, verdict: dict[str, Any]) -> dict[str, Any]:
        cfg = self.config
        payload: dict[str, Any] = {
            "code": cfg.get("service_code") or cfg.get("code"),
            "base_url": cfg.get("base_url"),
            "endpoints": cfg.get("endpoints") or {},
            "part_of": cfg.get("part_of"),
        }
        for key in (
            "is_default",
            "label_key",
            "service_version",
            "name",
            "description",
            "author",
            "github_repo_url",
            "is_behind_scaler",
            "icon",
            "icon_type",
        ):
            value = cfg.get(key)
            if value is not None:
                payload[key] = value
        payload["http_healthy"] = verdict["http_healthy"]
        payload["nats_connected"] = self._connected()
        payload["checks"] = verdict["checks"]
        payload["pkg_name"] = self._pkg_name
        if self._capabilities is not None:
            payload["capabilities"] = self._capabilities
        payload["schemas"] = cfg.get("schemas") if cfg.get("schemas") is not None else []
        if cfg.get("code_source") is not None:
            payload["code_source"] = cfg.get("code_source")
        if cfg.get("licensing") is not None:
            payload["licensing"] = cfg.get("licensing")
        return payload

    async def _on_gateway_online(self, msg: Any) -> None:
        """Handle the BE restart beacon. The frame must open through the fabric
        envelope; malformed or unauthenticated traffic is a no-op, never a
        trigger. Re-registration is serialized: a second beacon while one is in
        flight does not start a parallel register loop."""
        try:
            decode_inbound_message(self._key_provider, msg.data)
        except Exception as exc:
            print(f"service.gateway_online frame rejected: {exc}", file=sys.stderr)
            return
        if self._reregister_in_progress:
            return
        self._reregister_in_progress = True
        try:
            print("API gateway announced restart — re-registering", file=sys.stderr)
            await self.register()
        except Exception as exc:
            print(f"gateway-online re-registration failed: {exc}", file=sys.stderr)
        finally:
            self._reregister_in_progress = False

    async def _watch_gateway_restarts(self) -> None:
        """Subscribe once to the platform restart broadcast. Lifecycle events are
        unqueued broadcast: every service instance must receive them."""
        if self._gateway_watch_started:
            return
        self._gateway_watch_started = True
        try:
            self._gateway_watch_subscription = await self._nc.subscribe(
                SERVICE_SUBJECTS["GATEWAY_ONLINE"], cb=self._on_gateway_online
            )
            await self._nc.flush()
        except Exception:
            self._gateway_watch_started = False
            raise

    async def register(self) -> None:
        """Register through service.register request/reply, retrying forever
        until the BE acknowledges. A service that never registers does not exist
        to the platform, so this coroutine intentionally never resolves on refusal."""
        verdict = await self._run_health_checks()
        payload = self._register_payload(verdict)
        attempt = 1
        while True:
            try:
                ack = await call_nats(
                    self._nc,
                    self._key_provider,
                    SERVICE_SUBJECTS["REGISTER"],
                    payload,
                    timeout_ms=REGISTER_REQUEST_TIMEOUT_MS,
                )
                if isinstance(ack, dict) and ack.get("registered"):
                    # Registration is not complete until the restart watcher is
                    # attached: a later gateway_online beacon must never race the
                    # still-unsubscribed service.
                    await self._watch_gateway_restarts()
                    return
                print(f"service.register rejected by BE — {ack.get('error') if isinstance(ack, dict) else 'no ack'} — retrying in 5s", file=sys.stderr)
            except Exception as exc:
                print(f"service.register attempt {attempt + 1} in 5s ({exc})", file=sys.stderr)
            attempt += 1
            await asyncio.sleep(REGISTER_RETRY_BACKOFF_SECONDS)

    async def send_heartbeat(self) -> None:
        try:
            verdict = await self._run_health_checks()
            await publish_ephemeral_lossy(
                self._nc,
                self._key_provider,
                SERVICE_SUBJECTS["HEARTBEAT"],
                self._base_payload(verdict),
            )
        except Exception as exc:
            print(f"Heartbeat error for {self.config.get('service_code') or self.config.get('code')}: {exc}", file=sys.stderr)

    async def _heartbeat_loop(self) -> None:
        await self.send_heartbeat()
        while True:
            await asyncio.sleep(self.config["heartbeat_interval_ms"] / 1000)
            await self.send_heartbeat()

    def start_heartbeat(self) -> asyncio.Task[None]:
        """Start heartbeat as a cancellable asyncio task. The first emission is
        immediate by construction — the register ack already proved the BE listens."""
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        return self._heartbeat_task

    async def stop_heartbeat(self) -> None:
        task = self._heartbeat_task
        self._heartbeat_task = None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def unregister(self) -> None:
        cfg = self.config
        payload = {
            "code": cfg.get("service_code") or cfg.get("code"),
            "base_url": cfg.get("base_url"),
            "is_behind_scaler": cfg.get("is_behind_scaler"),
            "pkg_name": self._pkg_name,
        }
        if cfg.get("service_version") is not None:
            payload["service_version"] = cfg.get("service_version")
        await publish_ephemeral_lossy(self._nc, self._key_provider, SERVICE_SUBJECTS["UNREGISTER"], payload)
