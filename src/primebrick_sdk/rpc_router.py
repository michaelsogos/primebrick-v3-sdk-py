"""make_rpc_router — python port of the governed RPC route dispatch contract.

The wire behavior IS the contract measured by golden/rpc-route-dispatch:
- method+path matching with :param segments; method mismatch on an existing
  path is 405 METHOD_NOT_ALLOWED, never a 404; no path match -> fallthrough
- success envelope: 200 + ext-json of the handler result (None -> literal
  null); _control redirect/response escape hatches
- validation: structural issues[] detection (validator-agnostic) normalized
  to {path, code, message} rows in extra.issues, detail joined "; "
- error taxonomy ordering: AuthError 401 passthrough, RbacDenied 403 exact,
  ValidationError 400 severity HIGH with extra — everything else rethrown
  to the http-server crash mapping
- construction-time fail-fast: a misdeclared route never exists

Scope honesty: the auth-chain behaviors (user/api_key verification, RBAC
enforce, MFA, SSE, traffic enforcement) are separate slices — this module
implements the mechanical dispatch contract measured on auth:"public"
routes plus the construction-time declaration validation.
"""

from __future__ import annotations

import re
from typing import Any, Awaitable, Callable, Literal, Mapping

try:
    from primebrick_core.ext_json import dumps as ext_json_dumps, loads as ext_json_loads
except ImportError:  # sibling-core resolution seam — same pattern as http_server
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[3] / "primebrick-v3-core-py" / "src"))
    from primebrick_core.ext_json import dumps as ext_json_dumps, loads as ext_json_loads

from .api_key import verify_api_key
from .logger import logger
from .auth_config import get_auth_config
from .auth_verify import AuthError, verify_auth_gateway_resolved
from .http_server import HttpRequest, HttpResponse, send_rfc_error
from .mfa_step_up import MfaConsumeUnavailableError, MfaStepUpRequiredError, assert_mfa_step_up, consume_mfa_action_authorization
from .rbac import RbacDeniedError, enforce_rbac


class Error(Exception):
    """The router's generic construction-failure error — the faithful port of
    the reference's plain `Error` throws: fail-fast declaration violations
    carry no taxonomy, only the exact message. The name IS contract surface
    (the golden measures error_name), so it mirrors the reference exactly."""


class ValidationError(Exception):
    """Stable machine code surfaced in the RFC 7807 body — FE error handling
    keys off internal_code, never off the message."""

    def __init__(self, message: str, internal_code: str = "VALIDATION_ERROR", extra: dict | None = None) -> None:
        super().__init__(message)
        self.name = "ValidationError"
        self.internal_code = internal_code
        self.extra = extra


class OAuthError(Exception):
    """RFC 6749/7591 business error — serialized as {error, error_description}."""

    def __init__(self, oauth_error: str, description: str, status: int = 400) -> None:
        super().__init__(description)
        self.name = "OAuthError"
        self.oauth_error = oauth_error
        self.status = status


# Closed wire vocabularies (W-TYPES.1) — static enforcement through Literal,
# runtime enforcement at construction (python constructors validate what TS
# can only promise at compile time).
RPC_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")
RPC_AUTH_KINDS = ("user", "api_key", "public")
RPC_RBAC_MODES = ("any", "all")
RPC_BODY_FORMATS = ("form", "binary")
RPC_STREAMING_KINDS = ("sse",)

RpcMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"]
RpcAuthKind = Literal["user", "api_key", "public"]
RpcRbacMode = Literal["any", "all"]
RpcBodyFormat = Literal["form", "binary"]


def to_validation_error(exc: BaseException) -> ValidationError:
    """Wrap a validator throw into a ValidationError. Schema validators dump
    their issue list structurally — when the throw carries an issues[] array
    (zod shape, detected structurally so the SDK stays validator-agnostic),
    issues become {path, code, message} rows in extra.issues and detail is
    the joined human summary."""
    if isinstance(exc, ValidationError):
        return exc
    issues = getattr(exc, "issues", None)
    if isinstance(issues, list) and len(issues) > 0:
        norm = []
        for iss in issues:
            path = iss.get("path") if isinstance(iss, dict) else None
            norm.append(
                {
                    "path": ".".join(str(p) for p in path) if isinstance(path, list) else "",
                    "code": iss.get("code") if isinstance(iss, dict) and isinstance(iss.get("code"), str) else "invalid",
                    "message": iss.get("message") if isinstance(iss, dict) and isinstance(iss.get("message"), str) else "invalid value",
                }
            )
        detail = "; ".join(f"{i['path']}: {i['message']}" if i["path"] else str(i["message"]) for i in norm)
        return ValidationError(detail, "VALIDATION_ERROR", {"issues": norm})
    return ValidationError(str(exc) if isinstance(exc, Exception) else str(exc))


def _send_router_rfc_error(
    res: HttpResponse,
    status: int,
    title: str,
    detail: str,
    *,
    internal_code: str | None = None,
    instance: str | None = None,
    severity: str | None = None,
    extra: dict | None = None,
) -> None:
    """The ROUTER's RFC-7807 shape — unlike the boot-level one it carries an
    `extra` key when present and defaults severity HIGH on 5xx / MEDIUM
    otherwise. Optional keys absent when unset."""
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
    body["severity"] = severity or ("HIGH" if status >= 500 else "MEDIUM")
    if extra is not None:
        body["extra"] = extra
    res.write_head(status, {"Content-Type": "application/json"})
    res.end(ext_json_dumps(body))


def compile_path(path: str) -> tuple[re.Pattern, list[str]]:
    """Compile `/api/v1/things/:uuid/probe` into a regex plus the ordered
    param names — positional extraction, exactly the reference semantics.
    Trailing wildcard `:name*` captures zero or more remaining segments
    (optional) and is only legal as the last segment — the reference throws
    byte-exact otherwise."""
    param_names: list[str] = []
    segs = path.split("/")
    suffix = ""
    wildcard_name: str | None = None
    last = segs[-1]
    if last.startswith(":") and last.endswith("*"):
        if any(segment.endswith("*") for segment in segs[:-1]):
            raise Error(f'compilePath: wildcard ":param*" is only allowed as the last segment ({path})')
        wildcard_name = last[1:-1]
        segs.pop()
        suffix = "(?:/(.*))?"
    parts = []
    for segment in segs:
        if segment.startswith(":"):
            param_names.append(segment[1:])
            parts.append("([^/]+)")
        else:
            parts.append(re.escape(segment))
    # The wildcard capture is the LAST group — its name goes after the
    # positional params so indices line up with the regex groups; when the
    # optional group does not participate the param is None (reference
    # undefined) — zero-segment capture.
    if wildcard_name:
        param_names.append(wildcard_name)
    return re.compile("^" + "/".join(parts) + suffix + "$"), param_names


class RpcRoute:
    def __init__(
        self,
        method: RpcMethod,
        path: str,
        handler: Callable[[dict], Awaitable[Any]],
        *,
        auth: RpcAuthKind = "user",
        permissions: list[str] | None = None,
        rbac_mode: RpcRbacMode = "any",
        body: Callable[[Any], Any] | None = None,
        raw_body: bool = False,
        traffic: dict | None = None,
        mfa: dict | None = None,
        streaming: str | None = None,
        body_format: RpcBodyFormat | None = None,
        entity_op: dict | None = None,
        openapi: dict | None = None,
    ) -> None:
        if method not in RPC_METHODS:
            raise Error(f'RpcRoute method "{method}" is not in the closed vocabulary: {"|".join(RPC_METHODS)}')
        if auth not in RPC_AUTH_KINDS:
            raise Error(f'RpcRoute auth "{auth}" is not in the closed vocabulary: {"|".join(RPC_AUTH_KINDS)}')
        if rbac_mode not in RPC_RBAC_MODES:
            raise Error(f'RpcRoute rbac_mode "{rbac_mode}" is not any|all')
        if streaming is not None and streaming not in RPC_STREAMING_KINDS:
            raise Error(f'RpcRoute streaming "{streaming}" is not sse')
        if body_format is not None and body_format not in RPC_BODY_FORMATS:
            raise Error(f'RpcRoute body_format "{body_format}" is not form|binary')
        self.method = method
        self.path = path
        self.handler = handler
        self.auth = auth
        self.permissions = permissions
        self.rbac_mode = rbac_mode
        self.body = body
        self.raw_body = raw_body
        self.traffic = traffic
        self.mfa = mfa
        self.streaming = streaming
        self.body_format = body_format
        self.entity_op = entity_op
        self.openapi = openapi


def _validate_traffic_declaration(route: RpcRoute) -> None:
    traffic = route.traffic or {}
    traffic_class = traffic.get("class") or ("auth-public" if route.auth == "public" else "internal" if route.auth == "api_key" else "authed")
    if traffic_class not in ("auth-public", "authed", "internal", "webhook", "exempt"):
        raise Error(f'makeRpcRouter: route {route.method} {route.path} declares unknown traffic class "{traffic_class}".')
    if traffic_class == "exempt":
        if not traffic.get("exempt_reason"):
            raise Error(f'makeRpcRouter: route {route.method} {route.path} declares traffic class "exempt" without exempt_reason.')
        if traffic.get("user_key") or traffic.get("ip_only"):
            raise Error(f"makeRpcRouter: route {route.method} {route.path} declares exempt traffic with user_key/ip_only — invalid combination.")
        return
    if traffic.get("exempt_reason"):
        raise Error(f'makeRpcRouter: route {route.method} {route.path} declares exempt_reason but traffic class is "{traffic_class}".')
    if traffic_class == "auth-public":
        body_capable = route.method in ("POST", "PUT", "PATCH", "DELETE")
        if not traffic.get("user_key") and traffic.get("ip_only") is not True and body_capable:
            raise Error(
                f"makeRpcRouter: route {route.method} {route.path} is auth-public and body-capable; it must declare "
                "traffic.user_key for credential keying or traffic.ip_only explicitly."
            )
        if traffic.get("user_key") and traffic.get("ip_only"):
            raise Error(f"makeRpcRouter: route {route.method} {route.path} declares both traffic.user_key and traffic.ip_only — invalid combination.")
        return
    if traffic.get("user_key") or traffic.get("ip_only"):
        raise Error(f"makeRpcRouter: route {route.method} {route.path} declares user_key/ip_only outside auth-public — invalid combination.")


def _derive_traffic_class(route: "RpcRoute") -> str:
    traffic = route.traffic or {}
    return traffic.get("class") or ("auth-public" if route.auth == "public" else "internal" if route.auth == "api_key" else "authed")


_extractor_errors_logged: set[str] = set()
_UNDEFINED = object()


def _parse_cookie_header(cookie: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not cookie:
        return out
    for part in cookie.split(";"):
        name, _, value = part.partition("=")
        if name.strip():
            out[name.strip()] = value.strip()
    return out


def make_rpc_router(routes: list[RpcRoute], deps: Mapping[str, Any] | None = None) -> Callable[[HttpRequest, HttpResponse], Awaitable[bool]]:
    """Build a route handler from governed route declarations. Returns True
    when a route handled the request, False when no path matched. Fails fast
    at construction time on invalid declarations — an endpoint without
    permissions that isn't explicitly auth:"public" never exists."""
    compiled = []
    for route in routes:
        if route.auth != "public" and (not route.permissions or len(route.permissions) == 0):
            raise Error(
                f"makeRpcRouter: route {route.method} {route.path} has no permissions. "
                "Every non-public endpoint MUST declare RBAC permissions — "
                'use auth: "public" only for genuinely unauthenticated routes.'
            )
        if route.auth == "api_key" and not (deps or {}).get("api_key_port"):
            raise Error(
                f'makeRpcRouter: route {route.method} {route.path} uses auth "api_key" '
                'but no apiKeyPort was provided in router deps.'
            )
        if route.mfa and route.auth != "user":
            raise Error(
                f"makeRpcRouter: route {route.method} {route.path} declares mfa "
                f'but auth is "{route.auth}". MFA step-up is bound to an authenticated '
                'user and is only legal on auth: "user" routes.'
            )
        _validate_traffic_declaration(route)
        regex, param_names = compile_path(route.path)
        compiled.append((route, regex, param_names))

    async def handler(req: HttpRequest, res: HttpResponse) -> bool:
        path = req.path
        match = next((c for c in compiled if c[1].match(path) and c[0].method == req.method), None)
        if match is None:
            if not any(c[1].match(path) for c in compiled):
                return False
            _send_router_rfc_error(
                res,
                405,
                "Method Not Allowed",
                f"{req.method} not allowed on {path}",
                internal_code="METHOD_NOT_ALLOWED",
                instance=path,
                severity="LOW",
            )
            return True

        route, regex, param_names = match
        try:
            # ── Traffic enforcement runs FIRST in the mandatory chain, before
            # auth — and only for the auth-public class; every other class is
            # deferred in the reference itself (logged once, never consumed).
            traffic_class = _derive_traffic_class(route)
            traffic_input: dict[str, Any] | None = None
            if traffic_class == "auth-public":
                try:
                    from .traffic import derive_traffic_ip_key, read_security_rate_limit_config
                    from .shared_config import get_shared_config

                    user_key = None
                    extractor = (route.traffic or {}).get("user_key")
                    if extractor:
                        raw_body = req.body.decode("utf-8") if req.body else ""
                        parsed_body: Any = _UNDEFINED
                        if raw_body:
                            try:
                                parsed_body = ext_json_loads(raw_body)
                            except Exception:
                                parsed_body = _UNDEFINED
                            # body_format:"form" keying visibility — the canonical
                            # OAuth shape is urlencoded, never JSON; mirrors the
                            # validation-stage condition byte-for-byte.
                            if (
                                parsed_body is _UNDEFINED
                                and route.body_format == "form"
                                and "json" not in (req.headers.get("content-type") or "")
                            ):
                                from urllib.parse import parse_qsl

                                parsed_body = dict(parse_qsl(raw_body, keep_blank_values=True))
                        if parsed_body is _UNDEFINED:
                            parsed_body = None
                        try:
                            m = regex.match(path)
                            groups = m.groups() if m else ()
                            extractor_params = {name: groups[i] for i, name in enumerate(param_names)}
                            query_for_extractor: dict[str, str] = {}
                            if req.query:
                                from urllib.parse import parse_qsl as _pqs

                                query_for_extractor = dict(_pqs(req.query, keep_blank_values=True))
                            user_key = (
                                extractor(
                                    {
                                        "body": parsed_body,
                                        "headers": req.headers,
                                        "cookies": _parse_cookie_header(req.headers.get("cookie")),
                                        "query": query_for_extractor,
                                        "params": extractor_params,
                                    }
                                )
                                or None
                            )
                        except Exception:
                            extractor_key = f"{route.method} {route.path}"
                            if extractor_key not in _extractor_errors_logged:
                                _extractor_errors_logged.add(extractor_key)
                                import sys

                                logger.warn("traffic user_key extractor failed; falling back to IP-only counting")
                            user_key = None
                    config = read_security_rate_limit_config(get_shared_config())
                    ip_key = derive_traffic_ip_key(req.remote_addr, req.headers.get("x-forwarded-for"), config)
                    traffic_input = {
                        "traffic_class": traffic_class,
                        "route_pattern": f"{route.method} {route.path}",
                        "ip_key": ip_key["ip_key"],
                        "user_key": user_key,
                    }
                    dep_port = (deps or {}).get("traffic_port")
                    port = dep_port() if callable(dep_port) else dep_port
                    if port is None:
                        raise RuntimeError("traffic port is not initialized")
                    verdict = await port.consume(traffic_input)
                    if not verdict.get("allowed"):
                        res.headers["Retry-After"] = str(verdict.get("retry_after_sec"))
                        _send_router_rfc_error(
                            res,
                            429,
                            "Too Many Requests",
                            "Rate limit exceeded",
                            internal_code="rate_limited",
                            instance=path,
                            severity="MEDIUM",
                        )
                        return True
                except Exception:
                    # Fail-open is contractual: a traffic-layer failure never
                    # denies a request — the denial path above is the only one.
                    import sys

                    logger.warn("traffic rate-limit check failed; request allowed fail-open")

            # ── Mandatory middleware chain: auth resolution THEN RBAC enforce,
            # before the body parse — inseparable by construction on user routes.
            user = None
            if route.auth == "user":
                user = await verify_auth_gateway_resolved(req.headers, get_auth_config())
            elif route.auth == "api_key":
                dep_port = (deps or {}).get("api_key_port")
                port = dep_port() if callable(dep_port) else dep_port
                if port is None:
                    _send_router_rfc_error(
                        res,
                        500,
                        "Auth Not Initialized",
                        "Auth dependencies not initialized",
                        internal_code="AUTH_NOT_INITIALIZED",
                        instance=path,
                    )
                    return True
                user = await verify_api_key(req.headers, port)

            if route.permissions:
                # construction invariant: permissions exist only on user/api_key
                # routes, where the middleware chain above has already resolved
                # the user — a public+permissions declaration is a nonsense
                # construction that the reference crashes on exactly the same way.
                assert user is not None
                enforce_rbac(user, list(route.permissions), route.rbac_mode)

            if route.mfa:
                consume = (deps or {}).get("mfa_consume") or consume_mfa_action_authorization
                try:
                    await assert_mfa_step_up(req.headers, route.mfa, user, consume)
                except MfaStepUpRequiredError as e:
                    _send_router_rfc_error(
                        res,
                        403,
                        "Forbidden",
                        "MFA step-up verification required",
                        internal_code=e.internal_code,
                        instance=path,
                        extra={"mfa_step_up_required": True, "action": e.action, "target_resource": e.target_resource},
                    )
                    return True
                except MfaConsumeUnavailableError as e:
                    _send_router_rfc_error(
                        res,
                        503,
                        "Service Unavailable",
                        str(e),
                        internal_code="MFA_CONSUME_UNAVAILABLE",
                        instance=path,
                    )
                    return True

            body: Any = None
            if route.body is not None or route.raw_body:
                try:
                    if route.raw_body:
                        raw: Any = req.body.decode("utf-8")
                    else:
                        raw = ext_json_loads(req.body.decode("utf-8")) if req.body else None
                    body = route.body(raw) if route.body is not None else raw
                except Exception as exc:
                    raise to_validation_error(exc)

            m = regex.match(path)
            groups = m.groups() if m else ()
            params = {name: groups[i] for i, name in enumerate(param_names)}
            query: dict[str, str] = {}
            if req.query:
                from urllib.parse import parse_qsl

                query = dict(parse_qsl(req.query, keep_blank_values=True))

            ctx = {"user": user, "params": params, "query": query, "body": body, "req": req, "res": res}
            if route.streaming == "sse":
                # Lazy writer — writeHead(200, SSE_HEADERS) fires on the FIRST
                # send/close, never at construction: the handler can still
                # write custom headers before the first event goes out.
                from .sse_writer import create_sse_writer

                inner: list = []

                def _writer():
                    if not inner:
                        inner.append(create_sse_writer(res))
                    return inner[0]

                class _LazySse:
                    def send(self, event):
                        _writer().send(event)

                    def comment(self, text):
                        _writer().comment(text)

                    def close(self):
                        _writer().close()

                    @property
                    def closed(self):
                        return inner[0].closed if inner else False

                ctx["sse"] = _LazySse()
            result = await route.handler(ctx)

            control = result if isinstance(result, dict) else None
            if res.status is None and control and control.get("_control") == "redirect" and isinstance(control.get("url"), str):
                res.write_head(control.get("status") or 302, {"Location": control["url"]})
                res.end(b"")
            elif res.status is None and control and control.get("_control") == "response":
                res.write_head(control.get("status") or 200, {"Content-Type": "application/json"})
                res.end(ext_json_dumps(control.get("body")))
            elif res.status is None:
                res.write_head(200, {"Content-Type": "application/json"})
                res.end(ext_json_dumps(result))
            # Success reward — the rate-limit user bucket resets on a 2xx with
            # an extracted user_key unless the declaration suppresses it
            # (designs answering 200 {"verified":false}). Reward failure is
            # fail-open, never a denial.
            if traffic_input is not None and traffic_input.get("user_key"):
                traffic_decl = route.traffic or {}
                if traffic_decl.get("success_reward") is not False and res.status is not None and 200 <= res.status < 300 and res.ended:
                    try:
                        dep_port = (deps or {}).get("traffic_port")
                        port = dep_port() if callable(dep_port) else dep_port
                        if port is not None:
                            await port.reward(traffic_input)
                    except Exception:
                        import sys

                        logger.warn("traffic rate-limit reward failed; continuing fail-open")
            return True
        except Exception as err:
            if isinstance(err, OAuthError):
                res.write_head(err.status, {"Content-Type": "application/json"})
                res.end(ext_json_dumps({"error": err.oauth_error, "error_description": str(err)}))
            elif isinstance(err, AuthError):
                _send_router_rfc_error(res, 401, "Unauthorized", str(err), internal_code=err.internal_code, instance=path)
            elif isinstance(err, RbacDeniedError):
                _send_router_rfc_error(res, 403, "Forbidden", "Insufficient permissions", internal_code="RBAC_PERMISSION_DENIED", instance=path)
            elif isinstance(err, ValidationError):
                _send_router_rfc_error(res, 400, "Validation Error", str(err), internal_code=err.internal_code, instance=path, severity="HIGH", extra=err.extra)
            else:
                raise
            return True

    setattr(handler, ROUTE_FACTORY_BRAND, True)
    return handler


async def _false_handler(req, res):
    return False


ROUTE_FACTORY_BRAND = "_primebrick_route_factory"

UNBRANDED_ROUTE_ERROR = (
    "composeRouteHandlers: every handler must be produced by an approved factory "
    "(makeRpcRouter / makeOpenApiHandler / composeRouteHandlers). "
    "Arbitrary route functions are rejected — migrate the route to an RpcRoute declaration."
)


def is_factory_route_handler(handler) -> bool:
    return bool(getattr(handler, ROUTE_FACTORY_BRAND, False))


def compose_route_handlers(*handlers):
    """Ordered composition — each factory handler gets the request until one
    answers True; composition itself is a route handler and preserves the
    entity→rpc→openapi ordering of make_service_routes. Every member MUST
    carry the factory brand: arbitrary route functions are rejected at
    construction time, never discovered on first traffic."""

    for handler in handlers:
        if not is_factory_route_handler(handler):
            raise Error(UNBRANDED_ROUTE_ERROR)

    async def composed(req, res):
        for handler in handlers:
            if await handler(req, res):
                return True
        return False

    setattr(composed, ROUTE_FACTORY_BRAND, True)
    return composed
