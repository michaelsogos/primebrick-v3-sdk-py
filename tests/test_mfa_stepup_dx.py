"""DX tests for the mfa step-up port — pure edges the oracle does not measure:
error shapes, wrapping semantics, user-binding boundary. The measured truth
lives in the fabric-spec oracle."""

import asyncio
import unittest

from primebrick_sdk.mfa_step_up import (
    MfaConsumeUnavailableError,
    MfaStepUpRequiredError,
    assert_mfa_step_up,
)

SPEC = {"action": "delete", "target_resource": "ai_foo"}
USER = {"id": "u-1"}


def run(coro):
    return asyncio.run(coro)


def consume_result(result):
    async def consume(token, action, target):
        return result
    return consume


class TestMissingToken(unittest.TestCase):
    def test_missing_and_empty_both_required(self):
        for headers in ({}, {"x-mfa-action-authorization": ""}):
            with self.assertRaises(MfaStepUpRequiredError) as cm:
                run(assert_mfa_step_up(headers, SPEC, USER, consume_result({"ok": True, "user_uuid": "u-1"})))
            self.assertEqual(cm.exception.internal_code, "MFA_STEP_UP_REQUIRED")
            self.assertEqual(cm.exception.action, "delete")
            self.assertEqual(cm.exception.target_resource, "ai_foo")
            self.assertEqual(str(cm.exception), "MFA step-up required for delete on ai_foo")


class TestConsumeOutcomes(unittest.TestCase):
    def test_ok_self_passes(self):
        self.assertIsNone(run(assert_mfa_step_up({"x-mfa-action-authorization": "t"}, SPEC, USER, consume_result({"ok": True, "user_uuid": "u-1"}))))

    def test_reject_code_propagates(self):
        with self.assertRaises(MfaStepUpRequiredError) as cm:
            run(assert_mfa_step_up({"x-mfa-action-authorization": "t"}, SPEC, USER, consume_result({"ok": False, "code": "MFA_TOKEN_USED"})))
        self.assertEqual(cm.exception.internal_code, "MFA_TOKEN_USED")

    def test_user_mismatch(self):
        with self.assertRaises(MfaStepUpRequiredError) as cm:
            run(assert_mfa_step_up({"x-mfa-action-authorization": "t"}, SPEC, USER, consume_result({"ok": True, "user_uuid": "u-2"})))
        self.assertEqual(cm.exception.internal_code, "MFA_ACTION_TOKEN_MISMATCH")

    def test_consume_receives_exact_spec_args(self):
        seen = []

        async def consume(token, action, target):
            seen.append((token, action, target))
            return {"ok": True, "user_uuid": "u-1"}

        run(assert_mfa_step_up({"x-mfa-action-authorization": "tok-1"}, SPEC, USER, consume))
        self.assertEqual(seen, [("tok-1", "delete", "ai_foo")])


class TestUnavailableWrapping(unittest.TestCase):
    def test_generic_throw_wrapped(self):
        async def boom(token, action, target):
            raise ConnectionError("connection refused")

        with self.assertRaises(MfaConsumeUnavailableError) as cm:
            run(assert_mfa_step_up({"x-mfa-action-authorization": "t"}, SPEC, USER, boom))
        self.assertEqual(str(cm.exception), "auth.mfa.consume unavailable: connection refused")

    def test_mfa_errors_never_rewrapped(self):
        async def boom(token, action, target):
            raise MfaStepUpRequiredError(SPEC, "X")

        with self.assertRaises(MfaStepUpRequiredError):
            run(assert_mfa_step_up({"x-mfa-action-authorization": "t"}, SPEC, USER, boom))

    def test_default_consume_is_unavailable_not_denial(self):
        with self.assertRaises(MfaConsumeUnavailableError):
            run(assert_mfa_step_up({"x-mfa-action-authorization": "t"}, SPEC, USER))


if __name__ == "__main__":
    unittest.main()
