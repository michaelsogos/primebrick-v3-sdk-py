"""DX tests for the api_key port — pure edges the oracle does not measure:
hash exactness, header format matrix, expiry boundary semantics. The measured
truth lives in the fabric-spec oracle; these cover compositional edges."""

import asyncio
import unittest
from datetime import datetime, timedelta, timezone

from primebrick_sdk.api_key import hash_api_key, verify_api_key
from primebrick_sdk.auth_verify import AuthError


def run(coro):
    return asyncio.run(coro)


class Port:
    def __init__(self, record=None):
        self.record = record
        self.seen = []

    async def find_by_hash(self, hash):
        self.seen.append(hash)
        return self.record


def record(**over):
    base = {"uuid": "u1", "name": "n", "permissions": ["p.read"], "is_system": False, "is_active": True, "expires_at": None}
    base.update(over)
    return base


class TestHash(unittest.TestCase):
    def test_sha256_hex_exact(self):
        # SHA-256 of "pbk_test" — the well-known stdlib digest, pinned forever
        self.assertEqual(hash_api_key("pbk_test"), __import__("hashlib").sha256(b"pbk_test").hexdigest())
        self.assertEqual(len(hash_api_key("x")), 64)


class TestHeaderFormats(unittest.TestCase):
    def test_apikey_format(self):
        key = "pbk_abc"
        port = Port(record())
        run(verify_api_key({"authorization": f"ApiKey {key}"}, port))
        self.assertEqual(port.seen, [hash_api_key(key)])

    def test_bearer_pbk_accepted(self):
        port = Port(record())
        run(verify_api_key({"authorization": "Bearer pbk_abc"}, port))
        self.assertEqual(len(port.seen), 1)

    def test_bearer_non_pbk_rejected_as_missing(self):
        with self.assertRaises(AuthError) as cm:
            run(verify_api_key({"authorization": "Bearer some-jwt"}, Port()))
        self.assertEqual(cm.exception.internal_code, "AUTH_API_KEY_MISSING")

    def test_scheme_case_insensitive(self):
        port = Port(record())
        run(verify_api_key({"authorization": "apikey pbk_abc"}, port))
        self.assertEqual(len(port.seen), 1)

    def test_missing_header(self):
        with self.assertRaises(AuthError) as cm:
            run(verify_api_key({}, Port()))
        self.assertEqual(str(cm.exception), "Missing Authorization header")

    def test_empty_key(self):
        with self.assertRaises(AuthError) as cm:
            run(verify_api_key({"authorization": "ApiKey   "}, Port()))
        self.assertEqual(cm.exception.internal_code, "AUTH_API_KEY_MISSING")


class TestTaxonomy(unittest.TestCase):
    def test_invalid_inactive_expired_ordering(self):
        with self.assertRaises(AuthError) as cm:
            run(verify_api_key({"authorization": "ApiKey pbk_x"}, Port(None)))
        self.assertEqual(cm.exception.internal_code, "AUTH_API_KEY_INVALID")

        with self.assertRaises(AuthError) as cm:
            run(verify_api_key({"authorization": "ApiKey pbk_x"}, Port(record(is_active=False))))
        self.assertEqual(cm.exception.internal_code, "AUTH_API_KEY_INACTIVE")

        past = datetime.now(timezone.utc) - timedelta(seconds=1)
        with self.assertRaises(AuthError) as cm:
            run(verify_api_key({"authorization": "ApiKey pbk_x"}, Port(record(expires_at=past))))
        self.assertEqual(cm.exception.internal_code, "AUTH_API_KEY_EXPIRED")

    def test_future_expiry_passes(self):
        future = datetime.now(timezone.utc) + timedelta(hours=1)
        user = run(verify_api_key({"authorization": "ApiKey pbk_x"}, Port(record(expires_at=future))))
        self.assertEqual(user["id"], "machine:u1")

    def test_naive_expiry_treated_as_utc(self):
        future = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)
        user = run(verify_api_key({"authorization": "ApiKey pbk_x"}, Port(record(expires_at=future))))
        self.assertEqual(user["is_system"], False)


class TestUserShape(unittest.TestCase):
    def test_normal_user_shape(self):
        user = run(verify_api_key({"authorization": "ApiKey pbk_x"}, Port(record())))
        self.assertEqual(user, {
            "id": "machine:u1", "idp_code": "machine:u1", "email": None, "name": "n",
            "roles": [], "permissions": ["p.read"], "is_admin": False, "is_system": False,
            "idp_org": None, "idp_username": None,
        })

    def test_system_user_shape(self):
        user = run(verify_api_key({"authorization": "ApiKey pbk_x"}, Port(record(is_system=True))))
        self.assertEqual(user["id"], "machine:u1")
        self.assertEqual(user["permissions"], ["*"])
        self.assertEqual(user["is_system"], True)


if __name__ == "__main__":
    unittest.main()
