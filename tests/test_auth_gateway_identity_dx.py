"""DX tests for the auth gateway-identity python units — in-process edges
only. The wire behavior is measured by the fabric harness; here we pin the
presence/absence rules, boolean encoding exactness, cache vocabulary and
verification taxonomy."""

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import primebrick_sdk.auth_config as auth_config  # noqa: E402
from primebrick_sdk.auth_user_serializer import (  # noqa: E402
    deserialize_auth_user_from_headers,
    serialize_auth_user_to_headers,
)
from primebrick_sdk.auth_verify import AuthError, verify_auth_gateway_resolved  # noqa: E402

CONFIG = {"mode": "GATEWAY", "gateway": {"headers": {}}}

FULL_USER = {
    "id": "b3f7c2a1-1111-4a2b-9c3d-000000000042",
    "idp_code": "casdoor-org/alice.rossi",
    "email": "alice.rossi@example.com",
    "name": "Alice Rossi",
    "roles": ["admin", "crm-manager"],
    "permissions": ["customer.read.all", "customer.update.single"],
    "is_admin": True,
    "is_system": False,
    "idp_org": "casdoor-org",
    "idp_username": "alice.rossi",
    "locale": "it-IT",
}


class TestSerializerDx(unittest.TestCase):
    def test_full_user_exact_headers(self):
        headers = serialize_auth_user_to_headers(FULL_USER, CONFIG)
        self.assertEqual(headers["x-user-id"], FULL_USER["id"])
        self.assertEqual(headers["x-user-roles"], "admin,crm-manager")
        self.assertEqual(headers["x-user-permissions"], "customer.read.all,customer.update.single")
        self.assertEqual(headers["x-user-is-admin"], "true")
        self.assertEqual(headers["x-user-is-system"], "false")
        self.assertEqual(headers["x-user-locale"], "it-IT")

    def test_absent_optional_fields_produce_no_header(self):
        user = {**FULL_USER, "email": None, "name": None, "idp_org": None, "idp_username": None}
        user.pop("locale")
        headers = serialize_auth_user_to_headers(user, CONFIG)
        for absent in ("x-user-email", "x-user-name", "x-user-idp-org", "x-user-idp-username", "x-user-locale"):
            self.assertNotIn(absent, headers)

    def test_empty_roles_permissions_emit_empty_string_header_not_absent(self):
        user = {**FULL_USER, "roles": [], "permissions": []}
        headers = serialize_auth_user_to_headers(user, CONFIG)
        self.assertIn("x-user-roles", headers)
        self.assertEqual(headers["x-user-roles"], "")
        self.assertEqual(headers["x-user-permissions"], "")

    def test_roundtrip_symmetry(self):
        headers = serialize_auth_user_to_headers(FULL_USER, CONFIG)
        user = deserialize_auth_user_from_headers(headers, CONFIG)
        self.assertEqual(user["id"], FULL_USER["id"])
        self.assertEqual(user["roles"], FULL_USER["roles"])
        self.assertEqual(user["permissions"], FULL_USER["permissions"])
        self.assertIs(user["is_admin"], True)
        self.assertIs(user["is_system"], False)
        self.assertEqual(user["locale"], "it-IT")

    def test_deserialize_missing_headers_empty_user_never_throws(self):
        user = deserialize_auth_user_from_headers({}, CONFIG)
        self.assertEqual(user["id"], "")
        self.assertEqual(user["roles"], [])
        self.assertEqual(user["permissions"], [])
        self.assertIs(user["is_admin"], False)
        self.assertIsNone(user["email"])
        self.assertNotIn("locale", user)

    def test_permissions_dedupe_preserves_insertion_order(self):
        headers = {"x-user-permissions": "b.perm,a.perm,b.perm"}
        user = deserialize_auth_user_from_headers(headers, CONFIG)
        self.assertEqual(user["permissions"], ["b.perm", "a.perm"])

    def test_boolean_decode_is_exact_string_true_only(self):
        for truthy_variant in ("true",):
            user = deserialize_auth_user_from_headers({"x-user-is-admin": truthy_variant}, CONFIG)
            self.assertIs(user["is_admin"], True)
        for other in ("True", "1", "TRUE", "yes"):
            user = deserialize_auth_user_from_headers({"x-user-is-admin": other}, CONFIG)
            self.assertIs(user["is_admin"], False)

    def test_org_team_scoped_roundtrip_exact(self):
        user = {**FULL_USER, "org_uuid": "org-1", "team_uuids": ["t1", "t2"]}
        headers = serialize_auth_user_to_headers(user, CONFIG)
        self.assertEqual(headers["x-user-org-uuid"], "org-1")
        self.assertEqual(headers["x-user-team-uuids"], "t1,t2")
        back = deserialize_auth_user_from_headers(headers, CONFIG)
        self.assertEqual(back["org_uuid"], "org-1")
        self.assertEqual(back["team_uuids"], ["t1", "t2"])

    def test_empty_team_uuids_emit_no_header_but_deserialize_always_present(self):
        user = {**FULL_USER, "team_uuids": []}
        headers = serialize_auth_user_to_headers(user, CONFIG)
        self.assertNotIn("x-user-team-uuids", headers)
        back = deserialize_auth_user_from_headers(headers, CONFIG)
        self.assertEqual(back["team_uuids"], [])
        self.assertIsNone(back["org_uuid"])

    def test_custom_header_name_overrides(self):
        config = {"mode": "GATEWAY", "gateway": {"headers": {"user_id": "x-custom-uid"}}}
        headers = serialize_auth_user_to_headers(FULL_USER, config)
        self.assertIn("x-custom-uid", headers)
        self.assertNotIn("x-user-id", headers)


class StaticPort:
    def __init__(self, config):
        self.config = config

    async def load(self):
        return self.config


class TestAuthConfigCacheDx(unittest.TestCase):
    def setUp(self):
        auth_config.invalidate_auth_config()
        auth_config.init_auth_config(StaticPort(dict(CONFIG)))

    def test_get_before_load_throws_exact_vocabulary(self):
        auth_config.invalidate_auth_config()
        with self.assertRaises(RuntimeError) as ctx:
            auth_config.get_auth_config()
        self.assertEqual(str(ctx.exception), "Auth configuration is not loaded. Call loadAuthConfig() at startup.")

    def test_load_then_get_returns_cached_snapshot(self):
        asyncio.run(auth_config.load_auth_config())
        self.assertEqual(auth_config.get_auth_config()["mode"], "GATEWAY")

    def test_invalidate_forces_reload(self):
        port = StaticPort({"mode": "GATEWAY", "gateway": {"headers": {}}, "marker": "v1"})
        auth_config.init_auth_config(port)
        asyncio.run(auth_config.load_auth_config())
        port.config = {"mode": "GATEWAY", "gateway": {"headers": {}}, "marker": "v2"}
        self.assertEqual(auth_config.get_auth_config()["marker"], "v1")
        auth_config.invalidate_auth_config()
        asyncio.run(auth_config.load_auth_config())
        self.assertEqual(auth_config.get_auth_config()["marker"], "v2")


class TestVerifyDx(unittest.TestCase):
    def test_missing_identity_throws_exact_taxonomy(self):
        with self.assertRaises(AuthError) as ctx:
            asyncio.run(verify_auth_gateway_resolved({}, CONFIG))
        self.assertEqual(ctx.exception.internal_code, "AUTH_USER_CONTEXT_MISSING")
        self.assertIn("user context is required", str(ctx.exception))

    def test_present_identity_passes_through(self):
        headers = serialize_auth_user_to_headers(FULL_USER, CONFIG)
        user = asyncio.run(verify_auth_gateway_resolved(headers, CONFIG))
        self.assertEqual(user["id"], FULL_USER["id"])


if __name__ == "__main__":
    unittest.main()
