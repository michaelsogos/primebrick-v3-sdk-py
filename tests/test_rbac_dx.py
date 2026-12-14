"""DX tests for the rbac port — pure edges the oracle does not measure:

wildcard regex semantics, sentinel ordering, mode edge cases, the
enforce/throw contract shape. The measured truth lives in the fabric-spec
oracle; these cover the compositional edges a developer hits directly."""

import unittest

from primebrick_sdk.rbac import (
    PERMISSION_AUTHENTICATED_ADMIN,
    PERMISSION_AUTHENTICATED_USER,
    PERMISSION_PUBLIC,
    RbacDeniedError,
    check_rbac,
    enforce_rbac,
    is_permission_granted,
    matches_wildcard,
)


def user(perms=(), admin=False, system=False):
    return {"permissions": list(perms), "is_admin": admin, "is_system": system}


class TestWildcard(unittest.TestCase):
    def test_exact(self):
        self.assertTrue(matches_wildcard("customer.read", "customer.read"))
        self.assertFalse(matches_wildcard("customer.read", "customer.write"))

    def test_star_suffix(self):
        self.assertTrue(matches_wildcard("customer.*", "customer.read"))
        self.assertTrue(matches_wildcard("customer.*", "customer.read.deep.thing"))
        self.assertFalse(matches_wildcard("customer.*", "invoice.read"))

    def test_no_wildcard_never_expands(self):
        self.assertFalse(matches_wildcard("customer.read", "customer.read.x"))

    def test_full_star(self):
        self.assertTrue(matches_wildcard("*", "anything.at.all"))

    def test_is_permission_granted_exact_fast_path(self):
        self.assertTrue(is_permission_granted({"customer.read"}, "customer.read"))

    def test_is_permission_granted_wildcard_in_user_set(self):
        self.assertTrue(is_permission_granted({"crm.*"}, "crm.customer.read"))
        self.assertFalse(is_permission_granted({"crm.*"}, "ai.model.read"))

    def test_required_never_expands(self):
        # wildcards live in USER permissions — a required wildcard is inert
        self.assertFalse(is_permission_granted({"customer.read"}, "customer.*"))


class TestSentinels(unittest.TestCase):
    def test_public_always_allows(self):
        self.assertEqual(check_rbac(user(), [PERMISSION_PUBLIC]), {"allowed": True})

    def test_authenticated_user_allows(self):
        self.assertEqual(check_rbac(user(), [PERMISSION_AUTHENTICATED_USER]), {"allowed": True})

    def test_authenticated_admin_denies_plain_user(self):
        self.assertEqual(check_rbac(user(), [PERMISSION_AUTHENTICATED_ADMIN]), {"allowed": False})

    def test_admin_bypasses_admin_sentinel(self):
        self.assertEqual(check_rbac(user(admin=True), [PERMISSION_AUTHENTICATED_ADMIN]), {"allowed": True})

    def test_admin_bypasses_all_permission_checks(self):
        self.assertEqual(check_rbac(user(admin=True), ["x", "y", "z"], "all"), {"allowed": True})

    def test_system_bypasses_all_permission_checks(self):
        self.assertEqual(check_rbac(user(system=True), ["x", "y", "z"], "all"), {"allowed": True})

    def test_sentinels_filtered_from_real_perms(self):
        self.assertEqual(check_rbac(user(), [PERMISSION_AUTHENTICATED_ADMIN, "other.sentinel.none"]), {"allowed": False})


class TestModes(unittest.TestCase):
    def test_any_passes_on_single_grant(self):
        r = check_rbac(user(["customer.read"]), ["customer.read", "customer.write"])
        self.assertEqual(r, {"allowed": True})

    def test_any_missing_is_all_real_perms(self):
        r = check_rbac(user(), ["customer.read", "customer.write"])
        self.assertEqual(r, {"allowed": False, "missing": ["customer.read", "customer.write"]})

    def test_all_missing_is_only_ungranted(self):
        r = check_rbac(user(["customer.read"]), ["customer.read", "customer.write"], "all")
        self.assertEqual(r, {"allowed": False, "missing": ["customer.write"]})

    def test_all_passes_when_everything_granted(self):
        r = check_rbac(user(["customer.read", "customer.write"]), ["customer.read", "customer.write"], "all")
        self.assertEqual(r, {"allowed": True})

    def test_empty_real_perms_allows(self):
        self.assertEqual(check_rbac(user(), [], "all"), {"allowed": True})

    def test_wildcard_grant_satisfies(self):
        self.assertEqual(check_rbac(user(["customer.*"]), ["customer.read"])["allowed"], True)


class TestEnforce(unittest.TestCase):
    def test_enforce_throws_with_exact_shape(self):
        with self.assertRaises(RbacDeniedError) as cm:
            enforce_rbac(user(), ["customer.read", "customer.write"], "all")
        exc = cm.exception
        self.assertEqual(str(exc), "RBAC_PERMISSION_DENIED: missing customer.read, customer.write")
        self.assertEqual(exc.name, "RbacDeniedError")
        self.assertEqual(exc.missing, ["customer.read", "customer.write"])

    def test_enforce_passes_silently(self):
        self.assertIsNone(enforce_rbac(user(["customer.read"]), ["customer.read"]))


if __name__ == "__main__":
    unittest.main()
