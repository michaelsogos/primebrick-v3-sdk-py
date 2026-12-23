"""Minimal asyncio HTTP server for python microservices — python port of the
fabric http-server-boot contract.

The wire behavior IS the contract measured by golden/http-server-boot:
- GET /health is public BY CONSTRUCTION (before any gate), 200/503 by checks
- internal provenance gate (enforce / verify-if-present / off) rejects
  unsigned traffic and cleartext-identity injection with the exact RFC-7807
  problem shape
- unmatched routes answer the exact RFC-7807 404
- handler crashes map to typed RFC-7807 errors (internal_code passthrough)

Positive proof-of-possession verification landed in W4 (http_signing.py +
nonce_cache.py): signed traffic is verified against vault-derived keys with
the contractual ordering taxonomy, cleartext sensitive headers are stripped
as injection attempts, and the unsealed identity is merged back lowercase —
exactly the reference edge semantics. The transport buffers the request body
by construction, so the reference's buffer-once/re-arm dance is free here.

stdlib-first: asyncio streams, no framework, no dependencies.
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any, Awaitable, Callable, Mapping
from .logger import logger

try:
    from primebrick_core.ext_json import dumps as ext_json_dumps
except ImportError:  # sibling-core resolution seam — same pattern as nats_events
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[3] / "primebrick-v3-core-py" / "src"))
    from primebrick_core.ext_json import dumps as ext_json_dumps

from .http_signing import is_sensitive_internal_header, verify_internal_request
from .nonce_cache import is_nonce_replay
from .instance_identity import get_instance_id
from .errors.dal_error_mapper import map_dal_error

SIGNING_HEADER_SERVICE = "x-pb-service"
# Same constant as the reference http-signing chain — replay protection
# window for signature timestamps.
SIGNATURE_SKEW_MS = 30_000

# ─── health check ────────────────────────────────────────────────────────────


class HealthCheck:
    """DB-agnostic health aggregation — db ping port plus named custom checks.
    A throwing check is captured as data, never a crash."""

    def __init__(self, db_ping: Any, custom_checks: Mapping[str, Callable[[], Awaitable[dict]]] | None = None) -> None:
        self._db_ping = db_ping
        self._custom = dict(custom_checks or {})

    async def check_db(self) -> dict:
        try:
            ok = await self._db_ping.ping()
            return {"ok": bool(ok)}
        except Exception:
            return {"ok": False}

    async def run_all(self) -> dict[str, dict]:
        results: dict[str, dict] = {"db": await self.check_db()}
        for name, check in self._custom.items():
            try:
                results[name] = await check()
            except Exception as exc:
                results[name] = {"ok": False, "error": str(exc) or "Unknown error"}
        return results

    async def to_response(self, service: str, version: str, url: str | None) -> dict:
        checks = await self.run_all()
        ok = all(c.get("ok") for c in checks.values())
        out: dict[str, Any] = {"ok": ok, "service": service, "version": version}
        if url is not None:
            out["url"] = url
        out["checks"] = checks
        return out


def resolve_http_bind_host() -> str:
    """One bind-host policy for the whole stack: 0.0.0.0 in production
    (containers/LB need a reachable IPv4 socket), 127.0.0.1 otherwise —
    no opt-in, ever."""
    return "0.0.0.0" if os.environ.get("NODE_ENV") == "production" else "127.0.0.1"


# ─── request/response abstractions ───────────────────────────────────────────


class HttpRequest:
    def __init__(self, method: str, target: str, headers: dict[str, str], body: bytes, remote_addr: str | None = None) -> None:
        self.method = method
        self.target = target
        self.headers = headers  # lowercase keys, exact single values
        self.body = body
        self.remote_addr = remote_addr
        path, _, query = target.partition("?")
        self.path = path
        self.query = query


class HttpResponse:
    """Buffered response — route handlers write through write_head/end,
    mirroring the reference protocol so the route factory ports cleanly."""

    def __init__(self) -> None:
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.body: bytes = b""
        self.ended: bool = False

    def write(self, chunk: str | bytes) -> None:
        """Append streaming bytes — the SSE writer port writes incrementally
        here; the server flushes the buffered body as before."""
        if self.ended:
            return
        self.body += chunk.encode("utf-8") if isinstance(chunk, str) else chunk

    def write_head(self, status: int, headers: Mapping[str, str] | None = None) -> None:
        self.status = status
        if headers:
            self.headers.update(headers)

    def end(self, body: str | bytes = b"") -> None:
        if self.ended:
            return
        self.body += body.encode("utf-8") if isinstance(body, str) else body
        self.ended = True


RouteHandler = Callable[[HttpRequest, HttpResponse], Awaitable[bool]]


def send_rfc_error(
    res: HttpResponse,
    status: int,
    title: str,
    detail: str,
    *,
    internal_code: str | None = None,
    instance: str | None = None,
    severity: str | None = None,
) -> None:
    """RFC-7807 problem details — same structure as the reference: key order
    type/title/status/detail/instance/internal_code/severity, optional keys
    present only when set, ext-json encoded."""
    body: dict[str, Any] = {
        "type": f"https://primebrick.io/errors/{internal_code or 'error'}",
        "title": title,
        "status": status,
        "detail": detail,
    }
    if instance is not None:
        body["instance"] = instance
    if internal_code is not None:
        body["internal_code"] = internal_code
    if severity is not None:
        body["severity"] = severity
    res.write_head(status, {"Content-Type": "application/json"})
    res.end(ext_json_dumps(body))


# ─── server ──────────────────────────────────────────────────────────────────

_STATUS_REASONS = {
    200: "OK",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    500: "Internal Server Error",
    503: "Service Unavailable",
}


class MicroserviceHttpServer:
    def __init__(self, server: asyncio.AbstractServer, port: int) -> None:
        self._server = server
        sockets = getattr(server, "sockets", None) or []
        self.port = sockets[0].getsockname()[1] if sockets else port

    async def close(self) -> None:
        self._server.close()
        await self._server.wait_closed()


async def create_http_server(
    *,
    port: int,
    service_name: str = "microservice",
    service_version: str = "unknown",
    service_url: str | None = None,
    health_check: HealthCheck | None = None,
    route_handler: RouteHandler | None = None,
    identity_exempt_paths: list[str] | None = None,
    internal_provenance: str = "off",
) -> MicroserviceHttpServer:
    """Create the microservice HTTP server — wire behavior measured by the
    http-server-boot golden surface."""
    import re

    exempt_res = [re.compile(p) for p in (identity_exempt_paths or [])]

    async def handle(req: HttpRequest, res: HttpResponse) -> None:
        # Health endpoint — public BY CONSTRUCTION, before every gate.
        if req.path == "/health" and req.method == "GET":
            if health_check is not None:
                payload = await health_check.to_response(service_name, service_version, service_url)
                res.write_head(200 if payload["ok"] else 503, {"Content-Type": "application/json"})
                res.end(ext_json_dumps({**payload, "instance_id": get_instance_id()}))
            else:
                res.write_head(200, {"Content-Type": "application/json"})
                res.end(
                    ext_json_dumps(
                        {
                            "ok": True,
                            "service": service_name,
                            "version": service_version,
                            "url": service_url,
                            "instance_id": get_instance_id(),
                            "checks": {},
                        }
                    )
                )
            return

        # Internal provenance gate — negative paths only in W9 scope.
        if internal_provenance != "off" and not any(r.search(req.path) for r in exempt_res):
            has_signature = isinstance(req.headers.get(SIGNING_HEADER_SERVICE), str)
            has_cleartext_identity = any(h.startswith("x-user-") for h in req.headers)
            if not has_signature:
                if internal_provenance == "enforce" or has_cleartext_identity:
                    send_rfc_error(
                        res,
                        401,
                        "Unauthorized",
                        "Internal request missing proof-of-possession signature",
                        internal_code="AUTH_SIGNATURE_MISSING",
                        instance=req.path,
                        severity="HIGH",
                    )
                    return
            else:
                # Signed traffic — real proof-of-possession verification (W4:
                # the internal-trust seam landed; the ordering taxonomy is the
                # http-provenance contract). Failure codes pass through from
                # the verifier exactly like the reference gate.
                try:
                    verified = await verify_internal_request(
                        method=req.method,
                        path=req.target,
                        body=req.body if len(req.body) > 0 else None,
                        get_header=lambda n: req.headers.get(n),
                        is_nonce_replay=is_nonce_replay,
                    )
                except Exception as err:
                    send_rfc_error(
                        res,
                        401,
                        "Unauthorized",
                        "Internal request signature verification failed",
                        internal_code=getattr(err, "internal_code", None) or "AUTH_SIGNATURE_INVALID",
                        instance=req.path,
                        severity="HIGH",
                    )
                    return
                # Strip ANY cleartext sensitive headers — never legitimate on
                # internal hops (the publisher seals them), so their presence is
                # an injection attempt riding alongside a valid signature. Then
                # the unsealed identity re-enters the header surface, lowercase —
                # downstream sees identity exactly as if it had arrived cleartext.
                for name in list(req.headers.keys()):
                    if is_sensitive_internal_header(name):
                        del req.headers[name]
                for name, value in verified["sensitive_headers"].items():
                    req.headers[name.lower()] = value

        if route_handler is not None:
            handled = await route_handler(req, res)
            if handled:
                return

        send_rfc_error(
            res,
            404,
            "Not Found",
            f"No route matched {req.method} {req.path}",
            internal_code="ROUTE_NOT_FOUND",
            instance=req.path,
            severity="LOW",
        )

    async def dispatch(req: HttpRequest, res: HttpResponse) -> None:
        try:
            await handle(req, res)
        except Exception as err:
            # DAL errors (ERR01–ERR14, 57014, 23505, NOT_FOUND…) → typed RFC
            # 7807 via the shared mapper — mirror of the reference boundary
            # order: the mapper runs BEFORE the crash-mapping fallback, and
            # its null outcome (unmapped) is what falls through.
            mapped = map_dal_error(err, req.path)
            if mapped is not None:
                res.write_head(mapped["status"], {"Content-Type": "application/json"})
                res.end(ext_json_dumps(mapped["body"]))
                return
            internal_code = getattr(err, "internal_code", None)
            is_auth_error = internal_code is not None
            status = getattr(err, "status", None) or (401 if is_auth_error else 500)
            code = internal_code or "INTERNAL_ERROR"
            send_rfc_error(
                res,
                status,
                type(err).__name__,
                str(err) or "An unexpected error occurred",
                internal_code=code,
                instance=req.path,
                severity="HIGH" if status >= 500 else "MEDIUM",
            )

    async def connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                lines = head.decode("latin-1").split("\r\n")
                method, target, _version = lines[0].split(" ", 2)
                headers: dict[str, str] = {}
                for line in lines[1:]:
                    if not line:
                        continue
                    name, _, value = line.partition(":")
                    headers[name.strip().lower()] = value.strip()
                length = int(headers.get("content-length") or 0)
                body = await reader.readexactly(length) if length else b""
                peer = writer.get_extra_info("peername")
                remote_addr = peer[0] if isinstance(peer, tuple) and peer else None
                req = HttpRequest(method, target, headers, body, remote_addr)
                res = HttpResponse()
                await dispatch(req, res)
                status = res.status or 500
                reason = _STATUS_REASONS.get(status, "Unknown")
                payload = res.body
                head_out = f"HTTP/1.1 {status} {reason}\r\n"
                for key, value in res.headers.items():
                    head_out += f"{key}: {value}\r\n"
                # The handler that declares its own Connection header owns the
                # connection semantics — SSE streams are keep-alive BY CONTRACT;
                # emitting a second close header would corrupt the wire contract.
                handler_connection = next((v for k, v in res.headers.items() if k.lower() == "connection"), None)
                if handler_connection is not None:
                    head_out += f"content-length: {len(payload)}\r\n\r\n"
                    keep_open = "close" not in handler_connection.lower()
                else:
                    head_out += f"content-length: {len(payload)}\r\nconnection: close\r\n\r\n"
                    keep_open = False
                writer.write(head_out.encode("latin-1") + payload)
                await writer.drain()
                if not keep_open:
                    break  # connection: close — one request per connection in v1
        except (asyncio.IncompleteReadError, ConnectionResetError, asyncio.LimitOverrunError):
            pass
        except Exception as exc:  # malformed traffic — never crash the listener
            logger.error(f"http connection error: {exc}")
        finally:
            try:
                writer.close()
            except Exception:
                pass

    host = resolve_http_bind_host()
    server = await asyncio.start_server(connection, host, port)
    return MicroserviceHttpServer(server, port)
