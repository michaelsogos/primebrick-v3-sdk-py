"""MFA step-up for microservice endpoints — python port of the reference
contract measured by golden/route-mfa-stepup.

The action-authorization token is minted by the BE and sent in the
`x-mfa-action-authorization` header. Single-use enforcement lives in the BE
(auth.mfa.consume, service lane) — this module verifies the chain reaction
to consume outcomes, never the consume itself.

Scope honesty: `consume_mfa_action_authorization` is the structural port of
the reference default — the NATS correlation lane is a separate slice, so
the default currently surfaces as consume-unavailable (503 transient), never
as a denial. Governed routes inject the consume port via router deps.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Mapping

MFA_ACTION_AUTH_HEADER = "x-mfa-action-authorization"
AUTH_MFA_CONSUME_SUBJECT = "auth.mfa.consume"

MfaConsumeFn = Callable[[str, str, str], Awaitable[Mapping[str, Any]]]


class MfaStepUpRequiredError(Exception):
    """Token missing/invalid/expired/used/wrong-action/wrong-user — all map
    to the same response contract: 403 + mfa_step_up_required so the FE
    re-runs the step-up dialog."""

    def __init__(self, spec: Mapping[str, str], code: str = "MFA_STEP_UP_REQUIRED") -> None:
        super().__init__(f"MFA step-up required for {spec['action']} on {spec['target_resource']}")
        self.name = "MfaStepUpRequiredError"
        self.internal_code = code
        self.action = spec["action"]
        self.target_resource = spec["target_resource"]


class MfaConsumeUnavailableError(Exception):
    """The BE consume route could not be reached — transient, NOT a denial."""

    def __init__(self, cause: Any) -> None:
        msg = str(cause) if not isinstance(cause, Exception) else str(cause)
        super().__init__(f"auth.mfa.consume unavailable: {msg}")
        self.name = "MfaConsumeUnavailableError"


async def consume_mfa_action_authorization(token: str, action: str, target_resource: str) -> Mapping[str, Any]:
    """Default consume — the governed correlation call to the BE. The NATS
    service lane is a separate slice in the python port; until it lands the
    default is honestly unavailable (transient 503), never a silent denial."""
    raise MfaConsumeUnavailableError("nats correlation lane not yet ported")


async def assert_mfa_step_up(
    headers: Mapping[str, str],
    spec: Mapping[str, str],
    user: Mapping[str, Any] | None,
    consume: MfaConsumeFn = consume_mfa_action_authorization,
) -> None:
    """Assert the request carries a valid, consumable action authorization for
    `spec`, issued for `user`. Throws MfaStepUpRequiredError (deny → FE dialog)
    or MfaConsumeUnavailableError (transport failure → 503)."""
    token = headers.get(MFA_ACTION_AUTH_HEADER)
    if not token:
        raise MfaStepUpRequiredError(spec)
    try:
        result = await consume(token, spec["action"], spec["target_resource"])
    except (MfaStepUpRequiredError, MfaConsumeUnavailableError):
        raise
    except Exception as err:
        raise MfaConsumeUnavailableError(err)
    if not result.get("ok"):
        raise MfaStepUpRequiredError(spec, str(result.get("code")))
    # The token is bound to the user it was issued for — a valid token from
    # another session must not authorize this caller's action.
    if result.get("user_uuid") != (user or {}).get("id"):
        raise MfaStepUpRequiredError(spec, "MFA_ACTION_TOKEN_MISMATCH")
